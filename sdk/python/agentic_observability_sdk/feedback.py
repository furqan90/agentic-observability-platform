"""Send feedback on a trace to the platform's feedback-api (SDK 0.6.1; docs/PLAN_feedback_service.md §10b).

From your **server**, never a browser: the key is a secret, and your server is what knows which trace an answer
belongs to.

    from agentic_observability_sdk import FeedbackRefused, send_feedback

    result = send_feedback(target={"trace_id": answer.trace_id}, kind="user_feedback", value=False,
                           reasons=["Incomplete"], comment="…", judge={"kind": "human", "id": device_id},
                           context={"sources": 5})
    result.replaced        # True when this judge had already judged this trace

* Reads FEEDBACK_API_URL and FEEDBACK_KEY.
* The same target, kind and judge again **replaces** the earlier feedback.
* Raises :class:`FeedbackRefused` with ``status`` and ``message``: 401 (key), 422 (doesn't fit the project's
  schema), 503 (try again; also when the service can't be reached or isn't configured).
* LangFuse being down is not an error here: the service stores the feedback and keeps trying.
* Blocking (up to ``timeout`` seconds). Standard library only; no langfuse import. Sends the current trace's
  ``traceparent``, so the service's lines join the request that sent the vote.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass

from .propagation import get_propagation_headers

__all__ = ["FeedbackRefused", "FeedbackResult", "send_feedback", "withdraw_feedback"]


class FeedbackRefused(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"{status}: {message}")
        self.status, self.message = status, message


@dataclass(frozen=True)
class FeedbackResult:
    replaced: bool


def _call(method: str, body: dict, timeout: float) -> dict:
    url, key = os.environ.get("FEEDBACK_API_URL", "").rstrip("/"), os.environ.get("FEEDBACK_KEY", "")
    if not (url and key):
        raise FeedbackRefused(503, "FEEDBACK_API_URL and FEEDBACK_KEY aren't set.")
    req = urllib.request.Request(url + "/v1/feedback", method=method, data=json.dumps(body).encode(), headers={
        **get_propagation_headers(), "Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        try:
            message = str(json.load(e)["detail"])
        except Exception:
            message = e.reason or "refused"
        raise FeedbackRefused(e.code, message) from None
    except (OSError, ValueError) as e:
        raise FeedbackRefused(503, f"The feedback service can't be reached ({type(e).__name__}).") from None


def send_feedback(*, target: dict, kind: str, value, judge: dict, reasons=(), comment: "str | None" = None,
                  correction: "str | None" = None, expected_sources=(), context: "dict | None" = None,
                  environment: "str | None" = None, timeout: float = 5.0) -> FeedbackResult:
    """Store (or replace) one judgement. *target*: ``{"trace_id"}``, ``{"trace_id", "observation_id"}`` or
    ``{"session_id"}``. *judge*: ``{"kind": human|agent|evaluator|ci|outcome, "id": an opaque id}``. *context*: only
    the project's allow-listed keys; numbers, true/false or short codes. *environment*: the trace's own, default
    DEPLOY_ENV."""
    environment = environment or os.environ.get("DEPLOY_ENV") or None
    body = {"target": target, "kind": kind, "value": value, "judge": judge, "reasons": list(reasons), "comment": comment,
            "correction": correction, "expected_sources": list(expected_sources), "context": context or {},
            "environment": environment}
    return FeedbackResult(bool(_call("POST", body, timeout).get("replaced")))


def withdraw_feedback(*, target: dict, kind: str, judge: dict, timeout: float = 5.0) -> None:
    """Take a judgement back; its LangFuse scores are deleted. 404 when there is none."""
    _call("DELETE", {"target": target, "kind": kind, "judge": judge}, timeout)
