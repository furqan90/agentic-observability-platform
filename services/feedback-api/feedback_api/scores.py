"""Bring LangFuse's scores in line with the stored feedback, in the background, until LangFuse confirms.

One score for the kind and one categorical score per reason, with fixed ids (the SDK's score_id_for), so a resend
or a changed vote replaces them. LangFuse being down never reaches the caller: the row waits and is tried again,
from 5 seconds up to an hour apart.

**An id that was deleted is never used again.** LangFuse accepts a delete at once and carries it out minutes later,
removing whatever then has that id: a score created again in between was shown, then lost (seen 2026-12-02, LangFuse
3.178, after 263 s). So the row counts each id's deletions (``deleted_ids``), and a reason chosen again gets a new one.
LangFuse runs one delete request every two minutes, so an accepted one is never sent again.

**A score sent again is merged into the old one, not replaced** (seen 2026-12-03): a field left out keeps its old value,
and lists are merged entry by entry. So the comment is always sent (null clears it), and metadata holds no lists.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import urllib.error
import urllib.request

from agentic_observability_sdk.propagation import trace_context
from agentic_observability_sdk.scores import score_id_for

log = logging.getLogger("feedback_api.scores")
MAX_DELAY = 3600


def _who(row: dict) -> str:
    # A human judge is the id alone: the ids an app's own earlier votes already have in LangFuse (SDK 0.5 scores).
    return row["judge_id"] if row["judge_kind"] == "human" else row["judge_kind"] + ":" + row["judge_id"]


def _target(row: dict) -> tuple:
    if row["session_id"]:
        return ("session", row["session_id"])
    return (row["trace_id"],) + ((row["observation_id"],) if row["observation_id"] else ())


def _id(row: dict, *parts) -> "tuple[str, str]":
    """(the fixed id, the id to use now: another one for each time this one was deleted)."""
    base = score_id_for(*parts)
    times = (row.get("deleted_ids") or {}).get(base, 0)
    return base, (score_id_for(base, times) if times else base)


def wanted(project, row: dict) -> list:
    """Every score this feedback should have in LangFuse (none once withdrawn)."""
    k = project.schema["kinds"].get(row["kind"])
    if k is None or row.get("withdrawn"):
        return []
    base = {"environment": row.get("environment") or os.environ.get("DEPLOY_ENV", "local")}
    if row["session_id"]:
        base["sessionId"] = row["session_id"]
    else:
        base["traceId"] = row["trace_id"]
        if row["observation_id"]:
            base["observationId"] = row["observation_id"]
    value = row["value"]
    main = {**base, "id": _id(row, *_target(row), _who(row), row["kind"])[1], "name": row["kind"],
            "dataType": k["type"].upper(), "value": int(value) if isinstance(value, bool) else value,
            "comment": row.get("comment") or None,
            "metadata": {**(row["context"] or {}), "judge": row["judge_kind"], "reasons": ", ".join(row["reasons"])}}
    return [main] + [{**base, "id": _id(row, *_target(row), _who(row), k["reason_score"], r)[1],
                      "name": k["reason_score"], "dataType": "CATEGORICAL", "value": r} for r in row["reasons"]]


def score_ids(project):
    """*row* → {fixed id: the id in use}, for every score the row has (none once withdrawn)."""
    def ids(row: dict) -> dict:
        k = project.schema["kinds"].get(row["kind"])
        if k is None or row.get("withdrawn"):
            return {}
        who = (*_target(row), _who(row))
        return dict([_id(row, *who, row["kind"])] + [_id(row, *who, k["reason_score"], r) for r in row["reasons"]])
    return ids


def _call(project, method: str, path: str, body=None, timeout: float = 8.0) -> None:
    req = urllib.request.Request(project.langfuse_url + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": "Basic " + project.langfuse_auth,
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout):
        pass


def send(project, row: dict) -> None:
    """Raises when LangFuse didn't accept everything. Safe to repeat."""
    if not project.langfuse_auth:
        raise RuntimeError("no LangFuse credentials for the project")
    for sid in row["stale_scores"]:
        try:
            _call(project, "DELETE", f"/api/public/scores/{sid}")
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
    for s in wanted(project, row):
        _call(project, "POST", "/api/public/scores", s)


def traceparent(row: dict) -> dict:
    """Headers that put a log line under the judged trace ({} for a session)."""
    if not row["trace_id"]:
        return {}
    obs = row["observation_id"]
    span = obs if len(obs) == 16 and set(obs) <= set("0123456789abcdef") and set(obs) != {"0"} else "f" * 16
    return {"traceparent": f"00-{row['trace_id']}-{span}-01"}


class Sender:
    """One background thread per process; rows are claimed, so several processes can share the work."""

    def __init__(self, store, projects, interval: float = 5.0):
        self.store, self.projects, self.interval = store, projects, interval
        self._wake, self._stop = threading.Event(), threading.Event()
        self.thread = threading.Thread(target=self._run, name="feedback-scores", daemon=True)

    def start(self) -> "Sender":
        self.thread.start()
        return self

    def wake(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        self.thread.join(10)

    def _run(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            try:
                while not self._stop.is_set() and self.once():
                    pass
            except Exception:
                log.exception("feedback.sender_failed")        # the database is down: next round
            self._wake.wait(self.interval)

    def once(self) -> int:
        rows = self.store.claim_due()
        for row in rows:
            project = self.projects.get(row["project"])
            try:
                if project is None:
                    raise RuntimeError("project no longer takes feedback")
                send(project, row)
                self.store.sent(row)
            except Exception as e:
                delay = min(MAX_DELAY, 5 * 2 ** min(row["attempts"] - 1, 12))
                self.store.failed(row, delay)
                with trace_context(traceparent(row)):
                    log.warning("feedback.score_failed", extra={
                        "project": row["project"], "kind": row["kind"], "attempts": row["attempts"],
                        "retry_s": delay, "error_type": type(e).__name__, "http_status": getattr(e, "code", 0)})
        return len(rows)
