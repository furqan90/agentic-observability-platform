"""In-process log redaction: one rule set for every log handler (docs/PLAN_request_logs_and_debug.md §2.2).

The rules live in ``redaction_rules.json`` next to this module. The Collector's ``transform/log_redaction``
statements are generated from the same file (``scripts/gen-collector-config.py``), so a secret is scrubbed
twice: here, before any handler writes a line (files, console, OTLP), and in the Collector, as a backstop for
anything that reaches it without this SDK.

    from agentic_observability_sdk.redaction import install_redaction
    install_redaction()      # after your handlers exist; init_logging() adds it to its own handler itself

What a :class:`RedactionFilter` covers, on each record, before formatting:
  * the message **after** %-formatting (a secret passed in ``args`` is caught), then ``args`` is cleared;
  * an exception: its traceback is formatted once, redacted, and kept as ``exc_text`` plus the OpenTelemetry
    ``exception.type`` / ``exception.message`` / ``exception.stacktrace`` fields; ``exc_info`` is cleared, so no
    handler formats the raw traceback again;
  * ``stack_info``;
  * every ``extra={...}`` field: strings by pattern, nested dicts and lists recursively, and any field whose
    *name* is sensitive (``password``, ``authorization``, ``api_key`` ...) replaced whole.

It is a handler filter, not a logger filter: a logger's filters don't run for records passed up from child
loggers, a handler's do. It never drops a record and never raises: if redaction itself fails, the message is
withheld rather than written unredacted.

Redaction catches secrets, which have a recognisable shape. It can't recognise a user's question or comment:
those stay out of shipped logs by level and place, not by these rules.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import traceback
import weakref
from functools import lru_cache
from importlib import resources
from typing import Any

__all__ = ["RedactionFilter", "install_redaction", "redact_text", "redact_value", "rules", "self_test"]

_RULES_FILE = "redaction_rules.json"
_WITHHELD = "<message withheld: redaction failed>"

# A LogRecord's own attributes: everything else on a record is an extra={...} field.
_RECORD_ATTRS = frozenset(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {"message", "asctime"}
# Fields this filter writes itself (already redacted).
_EXC_FIELDS = ("exception.type", "exception.message", "exception.stacktrace")


@lru_cache(maxsize=1)
def rules() -> dict:
    """The parsed rule file (cached)."""
    text = resources.files(__package__).joinpath(_RULES_FILE).read_text(encoding="utf-8")
    return json.loads(text)


def _python_replacement(replacement: str) -> str:
    # The rule file uses RE2/OTTL's "$1" or "${1}"; Python's re wants "\g<1>". A literal backslash must not be
    # read as an escape by re.sub. ("${1}" is needed before a letter, digit or _: RE2 reads "$1sk" as a group
    # named "1sk".)
    return re.sub(r"\$(?:\{(\d+)\}|(\d+))", lambda m: "\\g<" + (m.group(1) or m.group(2)) + ">",
                  replacement.replace("\\", "\\\\"))


@lru_cache(maxsize=1)
def _compiled() -> tuple[list[tuple[re.Pattern, str]], re.Pattern, str]:
    data = rules()
    patterns = [(re.compile(p["regex"]), _python_replacement(p["replacement"])) for p in data["patterns"]]
    keys = data["sensitive_keys"]
    return patterns, re.compile(keys["regex"]), keys["replacement"]


def redact_text(text: str) -> str:
    """*text* with every pattern applied, top to bottom."""
    if not text:
        return text
    patterns, _, _ = _compiled()
    for pattern, replacement in patterns:
        text = pattern.sub(replacement, text)
    return text


def redact_value(value: Any, _depth: int = 0) -> Any:
    """A structured value with its strings redacted, recursively; sensitive keys' values replaced whole.
    Numbers, booleans and None pass through unchanged. Containers deeper than 8 levels are stringified."""
    _, key_re, key_replacement = _compiled()
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    if _depth >= 8:
        return redact_text(str(value))
    if isinstance(value, dict):
        return {k: (key_replacement if isinstance(k, str) and key_re.match(k) else redact_value(v, _depth + 1))
                for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):     # tuples and sets come back as lists
        return [redact_value(v, _depth + 1) for v in value]
    return redact_text(str(value))


class RedactionFilter(logging.Filter):
    """Redacts a record in place, once; later handlers' copies of this filter see it done and skip it."""

    _done: "weakref.WeakSet[logging.LogRecord]" = weakref.WeakSet()
    _lock = threading.Lock()

    def filter(self, record: logging.LogRecord) -> bool:
        with self._lock:
            if record in self._done:
                return True
            self._done.add(record)
        try:
            _redact_record(record)
        except Exception:  # never let redaction drop a record or crash the caller; never leak either
            record.msg, record.args = _WITHHELD, None
            record.exc_info = record.exc_text = record.stack_info = None
        return True


def _redact_record(record: logging.LogRecord) -> None:
    _, key_re, key_replacement = _compiled()

    # The message, after formatting: a secret in args is caught. A non-string msg with no args (a dict,
    # say) stays structured.
    if record.args or isinstance(record.msg, str):
        try:
            message = record.getMessage()
        except Exception:  # a bad format string: keep what can be shown, never the raw args
            message = str(record.msg)
        record.msg, record.args = redact_text(message), None
    else:
        record.msg = redact_value(record.msg)

    # An exception: formatted once, redacted, then exc_info cleared so no handler formats it raw.
    if record.exc_info and record.exc_info[0] is not None:
        exc_type, exc_value, exc_tb = record.exc_info
        stack = redact_text("".join(traceback.format_exception(exc_type, exc_value, exc_tb)).rstrip("\n"))
        record.exc_text = stack
        setattr(record, "exception.type", exc_type.__name__)
        if exc_value is not None and getattr(exc_value, "args", None):
            setattr(record, "exception.message", redact_text(str(exc_value.args[0])))
        setattr(record, "exception.stacktrace", stack)
        record.exc_info = None
    elif record.exc_text:
        record.exc_text = redact_text(record.exc_text)

    if record.stack_info:
        record.stack_info = redact_text(record.stack_info)

    # extra={...} fields.
    for name, value in list(vars(record).items()):
        if name in _RECORD_ATTRS or name in _EXC_FIELDS:
            continue
        if key_re.match(name):
            setattr(record, name, key_replacement)
        elif not isinstance(value, (bool, int, float)) and value is not None:
            setattr(record, name, redact_value(value))


# Shapes only, valid nowhere: what the self-test plants and must never find again.
_PLANTED = ("sk-" + "Q" * 24, "eyJselftest." + "W" * 24, "selftest-pw-" + "9" * 6)


def self_test() -> bool:
    """Run one planted record (a key in args, a token in an extra field, a password in an exception, a
    sensitive field name) through a RedactionFilter; True if nothing planted survives."""
    key, token, password = _PLANTED
    try:
        raise ValueError(f"login failed password={password}")
    except ValueError:
        import sys
        exc_info = sys.exc_info()
    record = logging.LogRecord("aos.redaction.selftest", logging.INFO, __file__, 0, "using %s", (key,), exc_info)
    record.detail = f"Authorization: Bearer {token}"
    record.api_key = key
    RedactionFilter().filter(record)
    handler_view = logging.Formatter("%(message)s").format(record) + json.dumps(
        {k: str(v) for k, v in vars(record).items() if k not in _RECORD_ATTRS}, ensure_ascii=False)
    return not any(secret in handler_view for secret in _PLANTED)


def install_redaction(logger: "logging.Logger | None" = None) -> bool:
    """Add a RedactionFilter to every handler of *logger* (default: the root logger) that lacks one, then
    run :func:`self_test`. Returns the self-test's result; on failure also logs ``log.redaction_failed`` at
    WARNING (through the filtered handlers, so the warning itself can't leak). Idempotent; never raises."""
    target = logger or logging.getLogger()
    try:
        for handler in list(target.handlers):
            add_to_handler(handler)
        ok = self_test()
    except Exception:
        ok = False
    if not ok:
        logging.getLogger(__name__).warning("log.redaction_failed")
    return ok


def add_to_handler(handler: logging.Handler) -> logging.Handler:
    """*handler* with a RedactionFilter (added once)."""
    if not any(isinstance(f, RedactionFilter) for f in handler.filters):
        handler.addFilter(RedactionFilter())
    return handler
