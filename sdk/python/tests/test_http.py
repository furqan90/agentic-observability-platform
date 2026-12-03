"""Request lines, the request's trace, the response header, crashes, bodies; httpx calls out (PLAN §3.2, §3.3).

In-process with Starlette's TestClient; records captured as a real handler sees them (after redaction and the
trace id filter). Run from sdk/python:  pytest tests
"""

import asyncio
import logging

import pytest

fastapi = pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agentic_observability_sdk import request_scope  # noqa: E402
from agentic_observability_sdk.http import install_middleware, instrument_httpx  # noqa: E402
from agentic_observability_sdk.propagation import trace_context  # noqa: E402
from agentic_observability_sdk.testing import assert_no_text, capture_logs  # noqa: E402

TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"
TP = f"00-{TRACE}-00f067aa0ba902b7-01"
OTHER = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
OTHER_TP = f"00-{OTHER}-bbbbbbbbbbbbbbbb-01"
QUESTION = "who approves the inspection note for my company"


@pytest.fixture(autouse=True)
def levels_as_setup_leaves_them():
    """As observability.setup() leaves them: httpx's own INFO line holds the full URL, query and all, so it's
    held at WARNING; the SDK's loggers at INFO (bodies only in a DEBUG window)."""
    saved = {n: logging.getLogger(n).level for n in ("httpx", "httpx2", "agentic_observability_sdk")}
    for n in ("httpx", "httpx2"):
        logging.getLogger(n).setLevel(logging.WARNING)
    logging.getLogger("agentic_observability_sdk").setLevel(logging.INFO)
    yield
    for n, lvl in saved.items():
        logging.getLogger(n).setLevel(lvl)


def make_app(trust: bool) -> FastAPI:
    app = FastAPI()
    install_middleware(app, trust_incoming_traceparent=trust)
    handler_log = logging.getLogger("app.handler")

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.get("/items/{item_id}")
    def item(item_id: int, q: str = ""):
        handler_log.info("item.read", extra={"item": item_id})
        return {"item": item_id}

    @app.post("/vote")
    def vote(body: dict):
        with trace_context({"traceparent": OTHER_TP}):          # like /feedback: the voted turn's trace
            handler_log.info("feedback.vote")
        return {"stored": True}

    @app.post("/echo")
    async def echo(request: Request):
        return await request.json()

    @app.get("/boom")
    def boom():
        raise RuntimeError(f"failed with token=secret-value-123 for {QUESTION}")

    return app


def request_lines(records):
    return [r for r in records if r.getMessage() == "http.request"]


def test_a_request_line_with_the_route_template_never_the_path_or_query():
    client = TestClient(make_app(trust=False))
    with capture_logs() as records:
        r = client.get("/items/42", params={"q": QUESTION}, headers={"user-agent": "Mozilla/5.0"})
    assert r.status_code == 200
    [line] = request_lines(records)
    assert (line.method, line.route, line.status, line.caller) == ("GET", "/items/{item_id}", 200, "browser")
    assert line.levelno == logging.INFO and line.resp_bytes > 0 and line.ms >= 0
    assert_no_text(records, QUESTION, "42?q")


def test_health_checks_are_not_logged():
    client = TestClient(make_app(trust=False))
    with capture_logs() as records:
        client.get("/health")
    assert request_lines(records) == []


def test_an_untrusted_incoming_traceparent_is_ignored():
    client = TestClient(make_app(trust=False))
    with capture_logs() as records:
        r = client.get("/items/1", headers={"traceparent": TP})
    assert "traceparent" not in r.headers
    [line] = request_lines(records)
    assert line.trace_id == "-"
    assert [x.trace_id for x in records if x.getMessage() == "item.read"] == ["-"]


def test_an_untrusted_caller_cant_reach_the_app_through_an_outer_layer():
    """An outer layer that restored the browser's trace (FastAPI 0.165+'s own telemetry does, before any
    middleware): the app still sees no trace headers and no parent span, so its spans start their own trace."""
    from opentelemetry import context, propagate, trace
    seen = {}
    app = FastAPI()
    install_middleware(app, trust_incoming_traceparent=False)

    @app.get("/look")
    def look(request: Request):
        seen["headers"] = {k for k in request.headers if k in ("traceparent", "tracestate", "baggage")}
        seen["parent_valid"] = trace.get_current_span().get_span_context().is_valid
        return {}

    async def outer(scope, receive, send):                       # what FastAPI's telemetry does first
        carrier = {k.decode(): v.decode() for k, v in scope.get("headers") or []}
        token = context.attach(propagate.extract(carrier))
        try:
            assert trace.get_current_span().get_span_context().is_valid
            await app(scope, receive, send)
        finally:
            context.detach(token)

    r = TestClient(outer).get("/look", headers={"traceparent": TP, "tracestate": "v=1", "baggage": "user=x"})
    assert r.status_code == 200 and "traceparent" not in r.headers
    assert seen == {"headers": set(), "parent_valid": False}


def test_fastapis_own_telemetry_is_switched_off():
    app = FastAPI()
    if not isinstance(getattr(app, "_telemetry", None), dict):
        pytest.skip("this FastAPI has no telemetry of its own (before 0.165)")
    install_middleware(app)
    assert {k: app._telemetry[k] for k in ("tracing", "operation_spans", "metrics", "logs")} == dict.fromkeys(
        ("tracing", "operation_spans", "metrics", "logs"), False)
    assert not app._native_telemetry.enabled()


def test_a_trusted_incoming_traceparent_is_restored_returned_and_carried():
    client = TestClient(make_app(trust=True))
    with capture_logs() as records:
        r = client.get("/items/1", headers={"traceparent": TP})
    assert r.headers["traceparent"] == TP
    [line] = request_lines(records)
    assert line.trace_id == TRACE
    assert [x.trace_id for x in records if x.getMessage() == "item.read"] == [TRACE]


def test_the_trace_a_handler_chooses_becomes_the_response_header_and_the_lines_trace():
    client = TestClient(make_app(trust=False))
    with capture_logs() as records:
        r = client.post("/vote", json={"vote": "down"})
    assert r.headers["traceparent"] == OTHER_TP
    [line] = request_lines(records)
    assert line.trace_id == OTHER and line.route == "/vote"


def test_a_crash_is_logged_in_the_trace_with_its_traceback_and_answered_once():
    client = TestClient(make_app(trust=True))
    with capture_logs() as records:
        r = client.get("/boom", headers={"traceparent": TP})
    assert r.status_code == 500
    [line] = request_lines(records)
    assert line.levelno == logging.ERROR and line.status == 500 and line.trace_id == TRACE
    stack = getattr(line, "exception.stacktrace")
    assert "RuntimeError" in stack and "token=<redacted>" in stack
    assert "secret-value-123" not in stack


def test_bodies_only_at_debug_and_the_handler_still_reads_its_body():
    client = TestClient(make_app(trust=False))
    http_log = logging.getLogger("agentic_observability_sdk.http")
    with capture_logs() as records:
        assert client.post("/echo", json={"a": 1, "password": "hunter2"}).json() == {"a": 1, "password": "hunter2"}
    assert [r for r in records if r.getMessage().endswith(".body")] == []
    previous = http_log.level
    http_log.setLevel(logging.DEBUG)
    try:
        with capture_logs() as records:
            body = {"a": 1, "password": "hunter2"}
            assert client.post("/echo", json=body).json() == body          # the stream was copied, not consumed
    finally:
        http_log.setLevel(previous)
    req = [r for r in records if r.getMessage() == "http.request.body"][0]
    resp = [r for r in records if r.getMessage() == "http.response.body"][0]
    assert req.body == {"a": 1, "password": "<redacted>"} and resp.body == {"a": 1, "password": "<redacted>"}
    assert req.levelno == logging.DEBUG


def test_the_middleware_stays_outermost_when_more_are_added_later():
    app = make_app(trust=True)

    @app.middleware("http")
    async def failing_late(request, call_next):
        if request.url.path == "/items/7":
            raise ValueError("from a later middleware")
        return await call_next(request)

    client = TestClient(app)
    with capture_logs() as records:
        assert client.get("/items/7", headers={"traceparent": TP}).status_code == 500
    [line] = request_lines(records)
    assert line.levelno == logging.ERROR and line.trace_id == TRACE
    assert "from a later middleware" in getattr(line, "exception.stacktrace")


def test_install_middleware_is_idempotent():
    app = make_app(trust=False)
    install_middleware(app)
    client = TestClient(app)
    with capture_logs() as records:
        client.get("/items/1")
    assert len(request_lines(records)) == 1


def test_no_scope_outside_a_request():
    request_scope.note(TP)
    assert request_scope.current() is None


# ── httpx, out ───────────────────────────────────────────────────────────────


def _echo_transport(seen):
    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"ok": True, "token": "abc"}, headers={"content-type": "application/json"})
    return httpx.MockTransport(handler)


def test_httpx_calls_carry_the_trace_and_log_a_line_without_the_query():
    seen = []
    client = instrument_httpx(httpx.Client(transport=_echo_transport(seen), base_url="http://kb"))
    instrument_httpx(client)                                            # once only
    with capture_logs() as records:
        with trace_context({"traceparent": TP}):
            client.get("/retrieve/ranked", params={"query": QUESTION})
    assert seen[0].headers["traceparent"].split("-")[1] == TRACE
    [line] = [r for r in records if r.getMessage() == "http.client"]
    assert (line.method, line.route, line.status, line.trace_id) == ("GET", "/retrieve/ranked", 200, TRACE)
    assert_no_text(records, QUESTION)


def test_httpx_without_a_trace_sends_no_header():
    seen = []
    client = instrument_httpx(httpx.Client(transport=_echo_transport(seen), base_url="http://kb"))
    client.get("/x")
    assert "traceparent" not in seen[0].headers


def test_httpx_bodies_at_debug_are_redacted():
    seen = []
    client = instrument_httpx(httpx.Client(transport=_echo_transport(seen), base_url="http://kb"))
    cl = logging.getLogger("agentic_observability_sdk.http.client")
    previous = cl.level
    cl.setLevel(logging.DEBUG)
    try:
        with capture_logs() as records:
            assert client.post("/token", json={"password": "pw-123456"}).json()["ok"] is True
    finally:
        cl.setLevel(previous)
    req = [r for r in records if r.getMessage() == "http.client.request.body"][0]
    resp = [r for r in records if r.getMessage() == "http.client.response.body"][0]
    assert req.body == {"password": "<redacted>"} and resp.body == {"ok": True, "token": "<redacted>"}


def test_async_httpx_is_instrumented_too():
    seen = []

    async def go():
        async with instrument_httpx(httpx.AsyncClient(transport=_echo_transport(seen), base_url="http://kb")) as c:
            with trace_context({"traceparent": TP}):
                await c.get("/units")

    with capture_logs() as records:
        asyncio.run(go())
    assert seen[0].headers["traceparent"].split("-")[1] == TRACE
    assert [(r.route, r.trace_id) for r in records if r.getMessage() == "http.client"] == [("/units", TRACE)]


def test_assert_no_text_catches_user_text_at_info_but_allows_debug():
    with capture_logs() as records:
        logging.getLogger("app.check").debug("detail", extra={"question": QUESTION})
    assert_no_text(records, QUESTION)                                    # DEBUG is allowed to carry it
    with capture_logs() as records:
        logging.getLogger("app.check").info("turn.done", extra={"question": QUESTION})
    with pytest.raises(AssertionError, match="user text must stay out"):
        assert_no_text(records, QUESTION)
