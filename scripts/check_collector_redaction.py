#!/usr/bin/env python3
"""The Collector's log redaction, checked against the SDK's on the shared test corpus (docs/PLAN_request_logs_and_debug.md §2.2).

Runs the real Collector image with only the generated ``transform/log_redaction`` processor (taken from
otel/otel-collector-config.yaml), sends every example in the rule file through it as a log body and as a string
attribute, reads what comes out (file exporter), and compares each with what the SDK's in-process redaction
gives for the same text. Also sends the SDK's output again, since a real line is redacted twice (in process,
then here), and checks attributes named like a secret are dropped.

    python scripts/check_collector_redaction.py          # needs Docker; exits 1 on any difference

With otel/redaction.extra.json (a deployment's own rules, after the platform's), the expected text is every rule
run in Python's re, and the extra rules' examples are sent too.

The two enforcement points share one rule file; this is what proves they also share one behaviour (Python's
re and the Collector's RE2 differ in places, and three layers of escaping sit between the file and RE2).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "sdk" / "python"))
from agentic_observability_sdk.redaction import redact_text, rules  # noqa: E402

import importlib.util  # noqa: E402

_spec = importlib.util.spec_from_file_location("gencfg", ROOT / "scripts" / "gen-collector-config.py")
gencfg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gencfg)
EXTRA = gencfg.EXTRA_REDACTION


def all_rules() -> dict:
    if EXTRA.exists():
        return gencfg.merge_redaction(rules(), json.loads(EXTRA.read_text(encoding="utf-8")))
    return rules()


def expected_text(text: str) -> str:
    return gencfg.redact(all_rules(), text) if EXTRA.exists() else redact_text(text)

IMAGE = "otel/opentelemetry-collector-contrib:0.153.0"     # as docker-compose/docker-compose.yml
PORT = int(os.environ.get("REDACTION_CHECK_PORT", "14318"))
NAME = "aos-redaction-check"


def collector_config() -> dict:
    generated = yaml.safe_load((ROOT / "otel" / "otel-collector-config.yaml").read_text(encoding="utf-8"))
    return {
        "receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}},
        "processors": {"transform/log_redaction": generated["processors"]["transform/log_redaction"],
                       "transform/trace_redaction": generated["processors"]["transform/trace_redaction"]},
        "exporters": {"file/logs": {"path": "/out/logs.json"}, "file/traces": {"path": "/out/traces.json"}},
        "service": {"pipelines": {
            "logs": {"receivers": ["otlp"], "processors": ["transform/log_redaction"], "exporters": ["file/logs"]},
            "traces": {"receivers": ["otlp"], "processors": ["transform/trace_redaction"],
                       "exporters": ["file/traces"]}}},
    }


# Traces (platform 1.3.0): every case as a span attribute, the span's status message and an exception event's
# message; and each case inside a JSON-encoded value after an escaped newline and an escaped quote, as LangFuse's
# input/output hold it. Expected: the same rules in Python's re, on the same (encoded) text.
JSON_PREFIXES = ("\n", '"')


def trace_cases(items: list[dict]) -> list[dict]:
    data = all_rules()
    out = [{"id": "t-" + c["id"], "text": c["text"], "expected": gencfg.redact(data, c["text"])} for c in items]
    for c in items:
        if c["id"].endswith("-again"):
            continue
        for n, prefix in enumerate(JSON_PREFIXES):
            encoded = json.dumps({"v": "x" + prefix + c["text"]})
            out.append({"id": f"j{n}-{c['id']}", "text": encoded, "expected": gencfg.redact(data, encoded)})
    return out


def otlp_traces(items: list[dict], keys: list[str]) -> dict:
    spans = []
    for i, c in enumerate(items, start=1):
        spans.append({
            "traceId": f"{i:032x}", "spanId": f"{i:016x}", "name": "case", "kind": 1,
            "startTimeUnixNano": "1700000000000000000", "endTimeUnixNano": "1700000001000000000",
            "attributes": [{"key": "case", "value": {"stringValue": c["id"]}},
                           {"key": "langfuse.observation.input", "value": {"stringValue": c["text"]}}],
            "status": {"code": 2, "message": c["text"]},
            "events": [{"name": "exception", "timeUnixNano": "1700000000500000000",
                        "attributes": [{"key": "exception.message", "value": {"stringValue": c["text"]}}]}],
        })
    spans.append({"traceId": f"{len(items) + 1:032x}", "spanId": f"{len(items) + 1:016x}", "name": "keys",
                  "kind": 1, "startTimeUnixNano": "1700000000000000000", "endTimeUnixNano": "1700000001000000000",
                  "attributes": [{"key": "case", "value": {"stringValue": "keys"}}]
                  + [{"key": k, "value": {"stringValue": "value-of-" + k}} for k in keys]})
    return {"resourceSpans": [{"resource": {"attributes": []}, "scopeSpans": [{"spans": spans}]}]}


def read_spans(path: Path) -> dict:
    got = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            for rs in json.loads(line).get("resourceSpans", []):
                for ss in rs.get("scopeSpans", []):
                    for sp in ss.get("spans", []):
                        attrs = {a["key"]: a["value"].get("stringValue") for a in sp.get("attributes", [])}
                        events = [{a["key"]: a["value"].get("stringValue") for a in e.get("attributes", [])}
                                  for e in sp.get("events", [])]
                        got[attrs.get("case", "?")] = {"attrs": attrs, "status": sp.get("status", {}).get("message"),
                                                       "event": events[0] if events else {}}
    return got


def cases() -> list[dict]:
    data = all_rules()
    texts = []
    for rule in data["patterns"]:
        texts += [before for before, _ in rule["must_change"]] + list(rule["must_keep"])
    out = []
    for i, text in enumerate(dict.fromkeys(texts)):
        expected = expected_text(text)
        out.append({"id": f"c{i}", "text": text, "expected": expected})
        out.append({"id": f"c{i}-again", "text": expected, "expected": expected_text(expected)})
    return out


def otlp_body(items: list[dict], keys: list[str]) -> dict:
    records = []
    for c in items:
        records.append({
            "body": {"stringValue": c["text"]},
            "attributes": [{"key": "case", "value": {"stringValue": c["id"]}},
                           {"key": "detail", "value": {"stringValue": c["text"]}}],
        })
    records.append({
        "body": {"stringValue": "keys"},
        "attributes": [{"key": "case", "value": {"stringValue": "keys"}}]
                      + [{"key": k, "value": {"stringValue": "value-of-" + k}} for k in keys],
    })
    return {"resourceLogs": [{"resource": {"attributes": []}, "scopeLogs": [{"logRecords": records}]}]}


def docker(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check)


def main() -> int:
    data = all_rules()
    keys = list(data["sensitive_keys"]["must_match"]) + list(data["sensitive_keys"]["must_not_match"])
    items = cases()
    spans_in = trace_cases(items)
    work = Path(tempfile.mkdtemp(prefix="aos-redaction-"))
    (work / "cfg").mkdir()
    (work / "out").mkdir()
    os.chmod(work / "out", 0o777)
    (work / "cfg" / "config.yaml").write_text(yaml.safe_dump(collector_config(), sort_keys=False), encoding="utf-8")
    docker("rm", "-f", NAME, check=False)
    try:
        docker("run", "-d", "--name", NAME, "--user", "0", "-p", f"127.0.0.1:{PORT}:4318",
               "-v", f"{work / 'cfg'}:/cfg:ro", "-v", f"{work / 'out'}:/out", IMAGE, "--config", "/cfg/config.yaml")
        body = json.dumps(otlp_body(items, keys)).encode()
        for attempt in range(60):
            try:
                req = urllib.request.Request(f"http://127.0.0.1:{PORT}/v1/logs", data=body,
                                             headers={"Content-Type": "application/json"}, method="POST")
                urllib.request.urlopen(req, timeout=5).read()
                break
            except OSError:
                time.sleep(1)
        else:
            print("FAIL: the Collector never accepted the records")
            print(docker("logs", NAME, check=False).stderr[-2000:])
            return 1
        req = urllib.request.Request(f"http://127.0.0.1:{PORT}/v1/traces",
                                     data=json.dumps(otlp_traces(spans_in, keys)).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=10).read()
        out_file = work / "out" / "logs.json"
        got: dict[str, dict] = {}
        for _ in range(30):
            if out_file.exists() and out_file.stat().st_size:
                for line in out_file.read_text(encoding="utf-8").splitlines():
                    for rl in json.loads(line).get("resourceLogs", []):
                        for sl in rl.get("scopeLogs", []):
                            for r in sl.get("logRecords", []):
                                attrs = {a["key"]: a["value"].get("stringValue") for a in r.get("attributes", [])}
                                got[attrs.get("case", "?")] = {"body": r["body"].get("stringValue"), "attrs": attrs}
                spans_out = read_spans(work / "out" / "traces.json")
                if len(got) == len(items) + 1 and len(spans_out) == len(spans_in) + 1:
                    break
            time.sleep(1)
    finally:
        logs = docker("logs", NAME, check=False)
        docker("rm", "-f", NAME, check=False)
        shutil.rmtree(work, ignore_errors=True)

    failures = []
    for c in items:
        rec = got.get(c["id"])
        if rec is None:
            failures.append(f"{c['id']}: no record came out")
            continue
        for where, value in (("body", rec["body"]), ("attribute", rec["attrs"].get("detail"))):
            if value != c["expected"]:
                failures.append(f"{c['id']} {where}: {c['text']!r}\n      SDK:       {c['expected']!r}\n"
                                f"      Collector: {value!r}")
    for c in spans_in:
        sp = spans_out.get(c["id"])
        if sp is None:
            failures.append(f"{c['id']}: no span came out")
            continue
        for where, value in (("span attribute", sp["attrs"].get("langfuse.observation.input")),
                             ("status message", sp["status"]), ("event attribute", sp["event"].get("exception.message"))):
            if value != c["expected"]:
                failures.append(f"{c['id']} {where}: {c['text']!r}\n      Python:    {c['expected']!r}\n"
                                f"      Collector: {value!r}")
        if c["id"].startswith("j") and sp["attrs"].get("langfuse.observation.input") is not None:
            try:
                json.loads(sp["attrs"]["langfuse.observation.input"])
            except ValueError:
                failures.append(f"{c['id']}: the Collector broke the JSON value")
    span_keys = spans_out.get("keys", {"attrs": {}})["attrs"]
    for k in data["sensitive_keys"]["must_match"]:
        if k in span_keys:
            failures.append(f"span attribute {k!r} named like a secret wasn't dropped")
    for k in data["sensitive_keys"]["must_not_match"]:
        if k not in span_keys:
            failures.append(f"span attribute {k!r} was dropped but isn't a secret name")
    key_rec = got.get("keys", {"attrs": {}})["attrs"]
    for k in data["sensitive_keys"]["must_match"]:
        if k in key_rec:
            failures.append(f"attribute {k!r} named like a secret wasn't dropped")
    for k in data["sensitive_keys"]["must_not_match"]:
        if k not in key_rec:
            failures.append(f"attribute {k!r} was dropped but isn't a secret name")

    checked = len(items)
    if failures:
        print(f"FAIL: {len(failures)} difference(s) between the Collector and the SDK ({checked} cases)")
        for f in failures:
            print("  - " + f)
        tail = (logs.stdout + logs.stderr)[-1500:]
        if "error" in tail.lower():
            print("Collector log tail:\n" + tail)
        return 1
    extra = " (with otel/redaction.extra.json)" if EXTRA.exists() else ""
    print(f"OK: the Collector and the SDK agree on all {checked} log cases{extra} (body and attribute each), "
          f"on {len(spans_in)} trace cases (span attribute, status message and event each; "
          f"{sum(c['id'].startswith('j') for c in spans_in)} JSON-encoded), and on {len(keys)} attribute names")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
