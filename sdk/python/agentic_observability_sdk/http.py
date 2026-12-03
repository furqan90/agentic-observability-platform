"""HTTP in and out, on the trace (PLAN §3.2, §3.3, §2b.2). No langfuse import; httpx only for the client side.

**In** (``RequestLogMiddleware``, pure ASGI, installed outermost by ``observability.setup(app=...)``):

* one ``http.request`` line per request: ``method``, ``route`` (the **route template**, never the path or its
  query string: a query can hold a user's question), ``status``, ``ms``, ``req_bytes``, ``resp_bytes``,
  ``caller``. INFO below 500, ERROR from 500. Health checks aren't logged.
* the request's trace: an incoming ``traceparent`` is restored only when the service trusts its callers
  (``trust_incoming_traceparent``: an API behind an agent, yes; an agent facing browsers, never). Otherwise
  the trace is whatever the handler chose (``@trace_agent``, ``trace_context``), read from ``request_scope``.
  An untrusted caller's ``traceparent``, ``tracestate`` and ``baggage`` are taken out of the request, and the
  app runs with no parent span, so a layer outside this one that restored them can't pass them on either.
* FastAPI's own telemetry (FastAPI 0.165+) is switched off by ``install_middleware``: it starts every request's
  span from the incoming ``traceparent`` before any middleware runs, so a browser would choose the turn's
  trace; and it would add a trace per request and log and measure outside this SDK. The line above and the
  handler's own trace cover a request.
  That trace is set as the ``traceparent`` **response header** and the line is written inside it.
* a handler that raises: the line is written at ERROR **with the traceback, in the trace**. The error is
  passed on only if no response was sent yet; when the app's error middleware already answered 500, passing
  it on would just make uvicorn log it again, after the trace context has closed.
* at DEBUG on ``agentic_observability_sdk.http``: ``http.request.body`` / ``http.response.body`` lines, JSON
  bodies only, 8 KB each, redacted. Bodies aren't read at all otherwise; the request stream is copied as it
  passes, never consumed.

**Out** (``instrument_httpx(client)``): every call carries the current ``traceparent`` and writes an
``http.client`` line (method, path without the query, status, ms) in the current trace; bodies at DEBUG.
"""

from __future__ import annotations

import json
import logging
import time
from contextlib import contextmanager
from typing import Any, Iterable

from . import request_scope
from .propagation import get_propagation_headers, trace_context

__all__ = ["RequestLogMiddleware", "instrument_httpx", "install_middleware"]

log = logging.getLogger("agentic_observability_sdk.http")

BODY_LIMIT = 8 * 1024
DEFAULT_SKIP = ("/health", "/healthz", "/live", "/livez", "/ready", "/metrics")
# What a caller could set a trace or its baggage with (W3C trace context and baggage).
PROPAGATION_HEADERS = (b"traceparent", b"tracestate", b"baggage")


@contextmanager
def _no_parent():
    """Within the block, new spans start a new trace, whatever an outer layer attached; the context's other
    values stay."""
    from opentelemetry import context, trace
    token = context.attach(trace.set_span_in_context(trace.INVALID_SPAN))
    try:
        yield
    finally:
        context.detach(token)


def _switch_off_fastapi_telemetry(app) -> None:
    # FastAPI 0.165+: FastAPI(telemetry={...}) is read at each request from this dict, which its NativeTelemetry
    # shares. It takes no public setter after construction. Older FastAPI hasn't got it.
    config = getattr(app, "_telemetry", None)
    if isinstance(config, dict) and "tracing" in config:
        config.update(tracing=False, operation_spans=False, metrics=False, logs=False)


def _caller(user_agent: str) -> str:
    ua = user_agent.lower()
    if not ua:
        return "unknown"
    if "mozilla" in ua:
        return "browser"
    for name in ("python-httpx", "python-requests", "curl", "wget", "postman", "go-http-client", "okhttp", "node"):
        if name in ua:
            return name.split("-")[-1] if name.startswith("python-") else name
    return "other"


def _json_body(chunks: Iterable[bytes], content_type: str) -> "Any | None":
    if "json" not in (content_type or "").lower():
        return None
    raw = b"".join(chunks)[:BODY_LIMIT]
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return raw.decode("utf-8", "replace") + ("…" if len(raw) >= BODY_LIMIT else "")


class RequestLogMiddleware:
    def __init__(self, app, *, trust_incoming_traceparent: bool = False, skip_paths: Iterable[str] = DEFAULT_SKIP):
        self.app = app
        self.trust = trust_incoming_traceparent
        self.skip = tuple(skip_paths)

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("path", "") in self.skip:
            await self.app(scope, receive, send)
            return

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or []}
        incoming = {"traceparent": headers["traceparent"]} if self.trust and "traceparent" in headers else {}
        if not self.trust:
            # In place: the router writes the matched route into this scope, which the line reads.
            scope["headers"] = [(k, v) for k, v in scope.get("headers") or [] if k.lower() not in PROPAGATION_HEADERS]
        want_bodies = log.isEnabledFor(logging.DEBUG)
        req_chunks: list[bytes] = []
        resp_chunks: list[bytes] = []
        state = {"status": 500, "resp_bytes": 0, "resp_type": "", "started": False}
        started = time.monotonic()
        box, token = request_scope.begin()

        async def receive_wrapper():
            message = await receive()
            if want_bodies and message.get("type") == "http.request":
                if sum(map(len, req_chunks)) < BODY_LIMIT:
                    req_chunks.append(message.get("body", b""))
            return message

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                state["status"] = message["status"]
                state["started"] = True
                hdrs = list(message.get("headers") or [])
                state["resp_type"] = next((v.decode("latin-1") for k, v in hdrs if k.lower() == b"content-type"), "")
                traceparent = request_scope.current()
                if traceparent and not any(k.lower() == b"traceparent" for k, _ in hdrs):
                    hdrs.append((b"traceparent", traceparent.encode("latin-1")))
                    message = {**message, "headers": hdrs}
            elif message["type"] == "http.response.body":
                body = message.get("body", b"")
                state["resp_bytes"] += len(body)
                if want_bodies and sum(map(len, resp_chunks)) < BODY_LIMIT:
                    resp_chunks.append(body)
            await send(message)

        error: "BaseException | None" = None
        try:
            with trace_context(incoming) if self.trust else _no_parent():
                await self.app(scope, receive_wrapper, send_wrapper)
        except BaseException as exc:          # noqa: BLE001  logged in the trace, then re-raised
            error = exc
        finally:
            traceparent = request_scope.current() or incoming.get("traceparent")
            request_scope.end(token)
            try:
                self._log(scope, headers, state, started, traceparent, error, want_bodies, req_chunks, resp_chunks)
            except Exception:
                pass
        # Passed on only when no response went out: the server must still answer. When the app's own error
        # middleware already sent its 500, re-raising would only make uvicorn log the crash a second time,
        # outside the trace; this request's line above already holds the traceback, in the trace.
        if error is not None and not state["started"]:
            raise error

    def _log(self, scope, headers, state, started, traceparent, error, want_bodies, req_chunks, resp_chunks):
        route = getattr(scope.get("route"), "path", None) or "<unmatched>"
        status = 500 if error is not None and not state["started"] else state["status"]
        fields = {
            "method": scope.get("method", ""), "route": route, "status": status,
            "ms": round((time.monotonic() - started) * 1000),
            "req_bytes": int(headers.get("content-length") or 0) if str(headers.get("content-length", "")).isdigit()
            else 0,
            "resp_bytes": state["resp_bytes"], "caller": _caller(headers.get("user-agent", "")),
        }
        with trace_context({"traceparent": traceparent} if traceparent else {}):
            if error is not None:
                log.error("http.request", extra=fields, exc_info=(type(error), error, error.__traceback__))
            else:
                log.log(logging.ERROR if status >= 500 else logging.INFO, "http.request", extra=fields)
            if want_bodies:
                req = _json_body(req_chunks, headers.get("content-type", ""))
                if req is not None:
                    log.debug("http.request.body", extra={"route": route, "body": req})
                resp = _json_body(resp_chunks, state["resp_type"])
                if resp is not None:
                    log.debug("http.response.body", extra={"route": route, "status": status, "body": resp})


def install_middleware(app, *, trust_incoming_traceparent: bool = False,
                       skip_paths: Iterable[str] = DEFAULT_SKIP) -> None:
    """Make :class:`RequestLogMiddleware` the **outermost** layer of a Starlette / FastAPI *app*, outside its
    error middleware, whatever is added later: Starlette builds its middleware stack on the first request, so
    the builder is wrapped instead of calling ``add_middleware`` (which a later ``add_middleware`` would wrap)."""
    if getattr(app, "_aos_request_log", False):
        return
    _switch_off_fastapi_telemetry(app)
    build = app.build_middleware_stack

    def build_with_request_log():
        return RequestLogMiddleware(build(), trust_incoming_traceparent=trust_incoming_traceparent,
                                    skip_paths=skip_paths)

    app.build_middleware_stack = build_with_request_log
    app._aos_request_log = True


# ── Out: httpx ────────────────────────────────────────────────────────────────

client_log = logging.getLogger("agentic_observability_sdk.http.client")


def _on_request(request) -> None:
    for key, value in get_propagation_headers().items():
        request.headers.setdefault(key, value)
    request.extensions["aos_started"] = time.monotonic()
    if client_log.isEnabledFor(logging.DEBUG):
        body = _json_body([request.content or b""], request.headers.get("content-type", ""))
        if body is not None:
            client_log.debug("http.client.request.body", extra={"method": request.method,
                                                                 "route": request.url.path, "body": body})


def _on_response(response) -> None:
    request = response.request
    started = request.extensions.get("aos_started")
    fields = {"method": request.method, "route": request.url.path, "host": request.url.host,
              "status": response.status_code,
              "ms": round((time.monotonic() - started) * 1000) if started else None}
    client_log.log(logging.WARNING if response.status_code >= 500 else logging.INFO, "http.client", extra=fields)
    if client_log.isEnabledFor(logging.DEBUG):
        try:
            response.read()
            body = _json_body([response.content], response.headers.get("content-type", ""))
        except Exception:
            body = None
        if body is not None:
            client_log.debug("http.client.response.body", extra={**fields, "body": body})


async def _on_request_async(request) -> None:
    _on_request(request)


async def _on_response_async(response) -> None:
    request = response.request
    if client_log.isEnabledFor(logging.DEBUG):
        try:
            await response.aread()
        except Exception:
            pass
    started = request.extensions.get("aos_started")
    fields = {"method": request.method, "route": request.url.path, "host": request.url.host,
              "status": response.status_code,
              "ms": round((time.monotonic() - started) * 1000) if started else None}
    client_log.log(logging.WARNING if response.status_code >= 500 else logging.INFO, "http.client", extra=fields)
    if client_log.isEnabledFor(logging.DEBUG):
        body = _json_body([response.content], response.headers.get("content-type", ""))
        if body is not None:
            client_log.debug("http.client.response.body", extra={**fields, "body": body})


def instrument_httpx(client):
    """Add the SDK's hooks to an ``httpx.Client`` or ``httpx.AsyncClient`` (once) and return it.

    Every call then carries the current ``traceparent`` (so the callee's lines join the caller's trace) and
    writes an ``http.client`` line in the current trace. The ``route`` is the URL path without its query
    string. A call that fails before any response (connection refused, timeout) raises to the caller as
    before; logging that is the caller's business, since only it knows what the call was for."""
    if getattr(client, "_aos_instrumented", False):
        return client
    is_async = type(client).__name__ == "AsyncClient"
    hooks = client.event_hooks
    hooks["request"] = [*hooks.get("request", []), _on_request_async if is_async else _on_request]
    hooks["response"] = [*hooks.get("response", []), _on_response_async if is_async else _on_response]
    client.event_hooks = hooks
    client._aos_instrumented = True
    return client
