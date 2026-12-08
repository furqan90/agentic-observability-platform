"""
@trace_agent  -- wraps a function as a named LangFuse trace (root observation).
                 Works with both sync and async functions.
@trace_tool   -- wraps a tool call as a child span.
                 Works with both sync and async functions.

Usage:
    from agentic_observability_sdk import trace_agent, trace_tool

    @trace_agent(name="acme-query-agent", tags=["acme", "rag"])
    async def run_query(user_input: str) -> str: ...

    @trace_tool(name="vector-search")
    def search(query: str) -> list: ...

Note: langfuse is imported through tracer.py -- never directly -- so this module
stays clean of the langfuse dependency and the swap-point rule is preserved.
"""

import asyncio
from functools import wraps

from opentelemetry import trace as otel_trace

# Import via tracer.py -- the sole langfuse gateway -- not from langfuse directly.
from .tracer import _capture_flags, _observe, _propagate_attributes


def _observe_capture(capture_input: "bool | None", capture_output: "bool | None") -> dict:
    """observe()'s capture arguments: only the ones decided here, so None leaves LangFuse's own default."""
    ci, co = _capture_flags(capture_input, capture_output)
    return {k: v for k, v in (("capture_input", ci), ("capture_output", co)) if v is not None}


def _mark_agent_span(name: str) -> None:
    """Set `agent.name` on the agent's root span (Prometheus label: agent_name).

    Root span only, so RED panels count one call per agent run rather than
    also counting its tool and LLM child spans.
    """
    otel_trace.get_current_span().set_attribute("agent.name", name)
    # Inside an HTTP request served by the SDK's middleware, this trace becomes the request's
    # (traceparent response header, request line): no route code needed (request_scope.py).
    from . import request_scope

    request_scope.note_current()


def trace_agent(name: str, tags: list[str] | None = None, user_id: str | None = None, *,
                capture_input: bool | None = None, capture_output: bool | None = None):
    """Decorator that creates a root LangFuse trace for each call.

    Supports both sync and async functions.

    ``capture_input`` / ``capture_output`` (SDK 0.8.0): record the function's arguments / return value as the
    step's input / output. ``None`` (default) follows ``TRACE_CAPTURE_IO`` (``false`` turns both off for the
    process), else LangFuse's own default (on). Turn them off where arguments or results hold personal data,
    then write what may go explicitly. Resolved when the function is decorated. An exception's message is
    recorded on the step whatever they say.
    """
    def decorator(fn):
        # Read when fn is decorated, as LangFuse reads its own variable.
        observed = _observe(name=name, **_observe_capture(capture_input, capture_output))
        if asyncio.iscoroutinefunction(fn):
            @wraps(fn)
            @observed
            async def async_wrapper(*args, **kwargs):
                _mark_agent_span(name)
                with _propagate_attributes(
                    tags=tags or [],
                    user_id=user_id,
                    metadata={"agent": name, "source": "platform"},
                ):
                    return await fn(*args, **kwargs)
            return async_wrapper
        else:
            @wraps(fn)
            @observed
            def sync_wrapper(*args, **kwargs):
                _mark_agent_span(name)
                with _propagate_attributes(
                    tags=tags or [],
                    user_id=user_id,
                    metadata={"agent": name, "source": "platform"},
                ):
                    return fn(*args, **kwargs)
            return sync_wrapper
    return decorator


def trace_attributes(*, user_id: str | None = None, session_id: str | None = None):
    """Context manager: who is asking (user_id) and which conversation (session_id), per request.

    ``@trace_agent(user_id=...)`` is fixed when the function is defined; this sets them for one call.
    Wrap the call to your ``@trace_agent`` function, and every span of that trace carries them, so
    LangFuse's Users view counts users and its Sessions view groups a conversation's turns:

        with trace_attributes(user_id=client_id, session_id=thread_id):
            answer = chat_turn(question)        # a @trace_agent function

    An inner ``@trace_agent`` with no user_id keeps the outer value. None leaves an attribute unset.
    LangFuse drops values over 200 characters (with a warning), so pass an opaque id, never a name or
    an email: they would end up in every trace.
    """
    return _propagate_attributes(user_id=user_id, session_id=session_id)


def trace_tool(name: str, *, capture_input: bool | None = None, capture_output: bool | None = None):
    """Decorator that creates a child span inside the current trace.

    Supports both sync and async functions. ``capture_input`` / ``capture_output``: as for ``trace_agent``.
    """
    def decorator(fn):
        observed = _observe(name=name, as_type="span", **_observe_capture(capture_input, capture_output))
        if asyncio.iscoroutinefunction(fn):
            @wraps(fn)
            @observed
            async def async_wrapper(*args, **kwargs):
                return await fn(*args, **kwargs)
            return async_wrapper
        else:
            @wraps(fn)
            @observed
            def sync_wrapper(*args, **kwargs):
                return fn(*args, **kwargs)
            return sync_wrapper
    return decorator
