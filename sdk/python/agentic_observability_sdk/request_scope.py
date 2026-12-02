"""The trace an HTTP request ran in (docs/PLAN_request_logs_and_debug.md §2b.2). No langfuse import.

The request middleware (``http.py``) opens a scope per request. Whatever happens inside it that *chooses* a
trace records it here:

* ``@trace_agent`` (a new trace: an agent's turn) via ``note_current()``;
* ``trace_context(headers)`` (a restored trace: a caller's, or a voted turn's) via ``note(traceparent)``.

When the handler returns, the middleware reads the scope, sets the ``traceparent`` response header and writes
its request line inside that trace. No route code is needed.

The scope is a mutable box held in a context variable: FastAPI's ``run_in_threadpool`` copies the context, so
a sync handler in a worker thread writes into the same box the middleware reads. The first trace noted wins:
a request that runs a turn and then restores another trace reports the turn.
"""

from __future__ import annotations

import contextvars
import re

_TRACEPARENT = re.compile(r"^[0-9a-f]{2}-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}$")

_scope: "contextvars.ContextVar[dict | None]" = contextvars.ContextVar("aos_request_scope", default=None)


def begin() -> "tuple[dict, contextvars.Token]":
    """Open a scope for one request; returns (box, token). Pass the token to :func:`end`."""
    box: dict = {"traceparent": None}
    return box, _scope.set(box)


def end(token: contextvars.Token) -> None:
    try:
        _scope.reset(token)
    except (ValueError, RuntimeError):     # reset from another context: the box is discarded anyway
        pass


def note(traceparent: "str | None") -> None:
    """Record *traceparent* as the request's trace, if a scope is open and none is recorded yet."""
    box = _scope.get()
    if box is None or box.get("traceparent") or not traceparent:
        return
    if _TRACEPARENT.match(traceparent.strip().lower()):
        box["traceparent"] = traceparent.strip().lower()


def note_current() -> None:
    """Record the current span's trace (inside ``@trace_agent``). Never raises."""
    if _scope.get() is None:
        return
    try:
        from .propagation import get_propagation_headers

        note(get_propagation_headers().get("traceparent"))
    except Exception:
        pass


def current() -> "str | None":
    """The recorded traceparent, or None (no scope, or nothing chose a trace)."""
    box = _scope.get()
    return box.get("traceparent") if box else None


def trace_id_of(traceparent: "str | None") -> "str | None":
    m = _TRACEPARENT.match((traceparent or "").strip().lower())
    return m.group(1) if m and m.group(1) != "0" * 32 else None
