"""In-process log redaction (docs/PLAN_request_logs_and_debug.md §2.2, phase Q1).

The rule file's own examples are the shared test corpus: every ``must_change`` / ``must_keep`` runs here,
and through a real Collector in scripts/check_collector_redaction.py, so the two enforcement points can't drift.

Run from sdk/python:  pytest tests
"""

import io
import json
import logging
import re

import pytest

from agentic_observability_sdk import redaction
from agentic_observability_sdk.redaction import (
    RedactionFilter, add_to_handler, install_redaction, redact_text, redact_value, rules, self_test,
)

from test_logs import run

RULES = rules()
CHANGE = [(p["name"], before, after) for p in RULES["patterns"] for before, after in p["must_change"]]
KEEP = [(p["name"], text) for p in RULES["patterns"] for text in p["must_keep"]]


# ── The rule file ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("name,before,after", CHANGE, ids=[f"{n}:{b[:24]}" for n, b, _ in CHANGE])
def test_each_rule_changes_its_examples(name, before, after):
    assert redact_text(before) == after


@pytest.mark.parametrize("name,text", KEEP, ids=[f"{n}:{t[:24]}" for n, t in KEEP])
def test_each_rule_keeps_its_counter_examples(name, text):
    assert redact_text(text) == text


def test_sensitive_field_names():
    key_re = re.compile(RULES["sensitive_keys"]["regex"])
    for name in RULES["sensitive_keys"]["must_match"]:
        assert key_re.match(name), name
    for name in RULES["sensitive_keys"]["must_not_match"]:
        assert not key_re.match(name), name


def test_patterns_stay_within_what_re2_and_python_share():
    """The Collector runs these with RE2: no lookaround, no backreferences, no possessive or atomic groups."""
    for rule in RULES["patterns"] + [RULES["sensitive_keys"]]:
        rx = rule["regex"]
        for banned in ("(?=", "(?!", "(?<=", "(?<!", "(?>", "*+", "++", "?+"):
            assert banned not in rx, (rule.get("name"), banned)
        assert not re.search(r"\\[1-9]", rx), (rule.get("name"), "backreference")
        re.compile(rx)


def test_redacting_twice_changes_nothing():
    for _, before, _ in CHANGE:
        once = redact_text(before)
        assert redact_text(once) == once


# ── A record, part by part ───────────────────────────────────────────────────

KEY = "sk-" + "A" * 30
TOKEN = "eyJhbGciOi." + "B" * 30


def make(msg, args=None, exc=False, **extra):
    exc_info = None
    if exc:
        try:
            raise RuntimeError(f"upstream refused password=hunter2-{KEY[-4:]} key {KEY}")
        except RuntimeError:
            import sys
            exc_info = sys.exc_info()
    record = logging.LogRecord("app.module", logging.WARNING, __file__, 10, msg, args, exc_info)
    for k, v in extra.items():
        setattr(record, k, v)
    return record


def test_a_secret_in_args_is_caught_after_formatting():
    record = make("calling with %s", (KEY,))
    RedactionFilter().filter(record)
    assert record.args is None and KEY not in record.msg and "sk-<redacted>" in record.msg


def test_a_bad_format_string_never_raises_or_leaks():
    record = make("two %s %s", (KEY,))
    assert RedactionFilter().filter(record) is True
    assert KEY not in str(record.msg) and record.args is None


def test_an_exception_is_formatted_once_redacted_and_cleared():
    record = make("upstream failed", exc=True)
    RedactionFilter().filter(record)
    assert record.exc_info is None
    stack = getattr(record, "exception.stacktrace")
    assert "RuntimeError" in stack and "Traceback" in stack
    assert KEY not in stack and "hunter2" not in stack
    assert record.exc_text == stack
    assert getattr(record, "exception.type") == "RuntimeError"
    assert KEY not in getattr(record, "exception.message")


def test_extra_fields_strings_nested_and_sensitive_names():
    record = make("event", detail=f"Authorization: Bearer {TOKEN}", api_key=KEY, ms=412, cited=3,
                  body={"user": "a", "password": "hunter2", "nested": [{"note": f"key {KEY}"}]},
                  tokens=1200, input_tokens=300)
    RedactionFilter().filter(record)
    assert record.detail == "Authorization: Bearer <redacted>"
    assert record.api_key == "<redacted>"
    assert record.body == {"user": "a", "password": "<redacted>", "nested": [{"note": "key sk-<redacted>"}]}
    assert (record.ms, record.cited, record.tokens, record.input_tokens) == (412, 3, 1200, 300)


def test_a_structured_message_stays_structured():
    record = make({"event": "x", "authorization": "Bearer abc"})
    RedactionFilter().filter(record)
    assert record.msg == {"event": "x", "authorization": "<redacted>"}


def test_stack_info_is_redacted():
    record = make("here")
    record.stack_info = f"Stack (most recent call last):\n  token={TOKEN}"
    RedactionFilter().filter(record)
    assert TOKEN not in record.stack_info


def test_a_failure_inside_redaction_withholds_the_message(monkeypatch):
    monkeypatch.setattr(redaction, "_redact_record", lambda r: (_ for _ in ()).throw(RuntimeError("boom")))
    record = make("secret %s", (KEY,), exc=True)
    assert RedactionFilter().filter(record) is True
    assert record.msg == redaction._WITHHELD and record.args is None and record.exc_info is None


def test_a_record_is_redacted_once_across_handlers():
    record = make("using %s", (KEY,))
    calls = []
    original = redaction._redact_record
    try:
        redaction._redact_record = lambda r: (calls.append(1), original(r))
        RedactionFilter().filter(record)
        RedactionFilter().filter(record)
    finally:
        redaction._redact_record = original
    assert calls == [1]


# ── Handlers ─────────────────────────────────────────────────────────────────


def test_a_file_or_console_handler_writes_no_secret_and_keeps_the_traceback():
    stream = io.StringIO()
    handler = add_to_handler(logging.StreamHandler(stream))
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    log = logging.getLogger("redaction.test.handler")
    log.propagate = False
    log.addHandler(handler)
    try:
        try:
            raise ValueError(f"bad key {KEY}")
        except ValueError:
            log.exception("call failed with Authorization: Bearer %s", TOKEN)
    finally:
        log.removeHandler(handler)
    out = stream.getvalue()
    assert KEY not in out and TOKEN not in out
    assert "Traceback" in out and "ValueError: bad key sk-<redacted>" in out
    assert "Authorization: Bearer <redacted>" in out


def test_install_redaction_covers_every_root_handler_once():
    root = logging.getLogger()
    a, b = logging.StreamHandler(io.StringIO()), logging.StreamHandler(io.StringIO())
    root.addHandler(a)
    root.addHandler(b)
    try:
        assert install_redaction() is True
        assert install_redaction() is True
        for h in (a, b):
            assert sum(isinstance(f, RedactionFilter) for f in h.filters) == 1
    finally:
        root.removeHandler(a)
        root.removeHandler(b)


def test_the_self_test_passes_and_detects_a_broken_rule_set(monkeypatch):
    assert self_test() is True
    monkeypatch.setattr(redaction, "_redact_record", lambda r: None)       # redaction that does nothing
    redaction.RedactionFilter._done = __import__("weakref").WeakSet()
    assert self_test() is False


def test_redact_value_handles_odd_types():
    assert redact_value(None) is None and redact_value(3.5) == 3.5 and redact_value(True) is True
    assert redact_value((f"key {KEY}",)) == ["key sk-<redacted>"]
    deep = {"a": {"b": {"c": {"d": {"e": {"f": {"g": {"h": {"i": f"key {KEY}"}}}}}}}}}
    assert KEY not in str(redact_value(deep))


# ── The OTLP path (what reaches the Collector) ───────────────────────────────


def test_otlp_records_carry_no_secret_in_body_attributes_or_exception():
    out = run(f"""
        from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter
        from agentic_observability_sdk.logs import init_logging, flush_logging
        mem = InMemoryLogRecordExporter()
        assert init_logging(exporter=mem) is True
        log = logging.getLogger("agent_app.kb_client")
        log.warning("refused with Authorization: Bearer %s", "{TOKEN}",
                    extra={{"api_key": "{KEY}", "detail": "key {KEY}", "ms": 12}})
        try:
            raise RuntimeError("token={TOKEN}")
        except RuntimeError:
            log.exception("call failed")
        flush_logging()
        print(json.dumps({{"recs": recs(mem)}}))
    """, {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:9"})
    text = json.dumps(out)
    assert KEY not in text and TOKEN not in text
    refused, failed = out["recs"]
    assert refused["body"] == "refused with Authorization: Bearer <redacted>"
    assert refused["attributes"]["api_key"] == "<redacted>" and refused["attributes"]["ms"] == 12
    assert failed["attributes"]["exception.type"] == "RuntimeError"
    assert "token=<redacted>" in failed["attributes"]["exception.stacktrace"]

