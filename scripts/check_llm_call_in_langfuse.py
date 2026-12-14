"""Does LangFuse still show record_llm_call() as exactly one generation with the right model, tokens, cost, input and output?

The LangFuse-change guard for SDK 0.8.0's record_llm_call() (P2). Run it whenever the SDK's ``langfuse`` pin moves or
LangFuse is upgraded. It catches LangFuse starting to read a field twice (usage or cost doubled, two generations) and
LangFuse no longer reading one (no generation, usage or cost gone).

Sends one trace through the SDK straight to LangFuse (no Collector), reads it back through LangFuse's public API, and
deletes it. Use a throwaway or test project's keys, never a production project's:

    LANGFUSE_PUBLIC_KEY=... LANGFUSE_SECRET_KEY=... LANGFUSE_HOST=http://localhost:3000 \\
        python scripts/check_llm_call_in_langfuse.py [--keep]

Exit 0 when every check passes, 1 when one fails, 2 when the trace never arrived.
"""

import argparse
import base64
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sdk" / "python"))

MODEL = "claude-3-5-sonnet-20241022"      # in LangFuse's price table, so the no-cost call is priced by LangFuse
UNKNOWN = "check-model-unpriced"          # not in it: the cost given must be the cost shown
PROMPT = "Write one line about observability."                       # P7: a string input, shown as it is
RESPONSE = {"text": "Traces show what happened.", "stop": "end_turn"}  # and an output that isn't a string


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--keep", action="store_true", help="leave the trace in LangFuse (default: delete it)")
    ap.add_argument("--wait", type=int, default=90, help="seconds to wait for LangFuse to ingest (default 90)")
    args = ap.parse_args()

    os.environ.pop("OTEL_EXPORTER_OTLP_ENDPOINT", None)      # straight to LangFuse: this checks LangFuse, not routing
    os.environ.pop("LANGFUSE_PROJECT", None)
    host = os.environ.get("LANGFUSE_HOST", "http://localhost:3000").rstrip("/")
    auth = "Basic " + base64.b64encode(
        f"{os.environ['LANGFUSE_PUBLIC_KEY']}:{os.environ['LANGFUSE_SECRET_KEY']}".encode()).decode()

    from agentic_observability_sdk import get_tracer, record_llm_call, trace_agent, trace_tool

    client = get_tracer()
    ids = {}

    @trace_tool(name="with-cost")
    def with_cost():
        ids["with-cost"] = record_llm_call(UNKNOWN, 120, 480, cost_usd=0.0213, cache_read_tokens=9000,
                                           cache_write_tokens=1500, provider="anthropic", duration_s=1.5,
                                           name="call-with-cost", input=PROMPT, output=RESPONSE)

    @trace_tool(name="priced-by-langfuse")
    def priced():
        ids["priced"] = record_llm_call(MODEL, 1000, 200, cache_read_tokens=300, cache_write_tokens=40,
                                        provider="anthropic", name="call-priced-by-langfuse")

    @trace_agent(name="check-llm-call", tags=["sdk-check"])
    def root():
        with_cost()
        priced()
        return client.get_current_trace_id()

    trace_id = root()
    client.flush()
    if not all(ids.values()):
        print("FAIL: record_llm_call() returned False inside a traced step:", ids)
        return 1

    def get(path):
        req = urllib.request.Request(host + path, headers={"Authorization": auth})
        return json.loads(urllib.request.urlopen(req, timeout=15).read())

    observations, deadline = [], time.time() + args.wait
    while time.time() < deadline:
        observations = get(f"/api/public/observations?traceId={trace_id}&limit=100")["data"]
        names = {o["name"] for o in observations}
        if {"call-with-cost", "call-priced-by-langfuse", "with-cost", "priced-by-langfuse"} <= names:
            time.sleep(3)                                        # let a late duplicate show up too
            observations = get(f"/api/public/observations?traceId={trace_id}&limit=100")["data"]
            break
        time.sleep(2)
    else:
        print(f"FAIL: trace {trace_id} did not arrive in {args.wait}s")
        return 2

    failures = []

    def check(label, ok):
        print(("ok   " if ok else "FAIL ") + label)
        if not ok:
            failures.append(label)

    gens = [o for o in observations if o.get("type") == "GENERATION"]
    check(f"exactly two generations in the trace (found {len(gens)}: {sorted(o['name'] for o in gens)})",
          sorted(o["name"] for o in gens) == ["call-priced-by-langfuse", "call-with-cost"])
    for step in ("with-cost", "priced-by-langfuse"):
        o = next(o for o in observations if o["name"] == step)
        check(f"the step '{step}' stays a span", o.get("type") == "SPAN")

    def usage(o):
        return {k: int(v) for k, v in (o.get("usageDetails") or {}).items()}

    by_name = {o["name"]: o for o in gens}
    o = by_name.get("call-with-cost")
    if o:
        check(f"with cost: model {o.get('model')!r}", o.get("model") == UNKNOWN)
        check(f"with cost: usage {usage(o)}", usage(o) == {"input": 120, "output": 480, "input_cached_tokens": 9000,
                                                           "input_cache_creation": 1500, "total": 11100})
        check(f"with cost: cost {o.get('costDetails')}", (o.get("costDetails") or {}) == {"total": 0.0213})
        check(f"with cost: input on the generation {o.get('input')!r}", o.get("input") == PROMPT)
        check(f"with cost: output on the generation {o.get('output')!r}", o.get("output") == RESPONSE)
    o = by_name.get("call-priced-by-langfuse")
    if o:
        check(f"no input/output given: none shown ({o.get('input')!r}, {o.get('output')!r})",
              o.get("input") is None and o.get("output") is None)
    if o:
        check(f"no cost: model {o.get('model')!r}", o.get("model") == MODEL)
        check(f"no cost: usage {usage(o)}", usage(o) == {"input": 1000, "output": 200, "input_cached_tokens": 300,
                                                         "input_cache_creation": 40, "total": 1540})
        total = (o.get("costDetails") or {}).get("total") or 0
        check(f"no cost: LangFuse priced it ({total})", total > 0)

    if not args.keep:
        req = urllib.request.Request(f"{host}/api/public/traces/{trace_id}", method="DELETE",
                                     headers={"Authorization": auth})
        urllib.request.urlopen(req, timeout=15).read()
        print(f"deleted trace {trace_id}")
    else:
        print(f"kept trace {trace_id}")
    print("PASS" if not failures else f"{len(failures)} check(s) failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
