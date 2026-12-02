"""Test helpers for apps: prove your events keep the no-text rule (docs/PLAN_request_logs_and_debug.md §2b.5).

    from agentic_observability_sdk.testing import capture_logs, assert_no_text

    def test_the_vote_line_has_no_comment_text(client):
        with capture_logs() as records:
            client.post("/feedback", json={..., "comment": "private words"})
        assert_no_text(records, "private words")                 # nothing at INFO and above carries it

Records are captured **after** the platform's redaction and trace id filters, as a real handler sees them.
"""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager

from .logfiles import TraceIdFilter
from .redaction import RedactionFilter

__all__ = ["assert_no_text", "capture_logs", "rendered"]

_RECORD_ATTRS = frozenset(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {"message", "asctime"}


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@contextmanager
def capture_logs(level: int = logging.DEBUG, logger: "str | None" = None):
    """Collect every record reaching *logger* (default: root) at *level* or above, filtered as the
    platform's handlers filter them. Yields the live list."""
    target = logging.getLogger(logger)
    handler = _ListHandler()
    handler.addFilter(TraceIdFilter())
    handler.addFilter(RedactionFilter())
    previous = target.level
    target.addHandler(handler)
    if previous == logging.NOTSET or previous > level:
        target.setLevel(level)
    try:
        yield handler.records
    finally:
        target.removeHandler(handler)
        target.setLevel(previous)


def rendered(record: logging.LogRecord) -> str:
    """Everything a handler could write for *record*: message, exception text and every extra field."""
    extras = {k: v for k, v in vars(record).items() if k not in _RECORD_ATTRS}
    return "\n".join([record.getMessage(), record.exc_text or "", json.dumps(extras, default=str)])


def assert_no_text(records, *texts: str, min_level: int = logging.INFO) -> None:
    """Fail if any record at *min_level* or above carries any of *texts* anywhere."""
    for record in records:
        if record.levelno < min_level:
            continue
        line = rendered(record)
        for text in texts:
            assert text not in line, (f"{record.levelname} {record.name} {record.getMessage()!r} carries "
                                      f"{text!r}: user text must stay out of INFO-and-above logs")
