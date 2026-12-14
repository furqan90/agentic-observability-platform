"""record_llm_call(): an LLM call the SDK doesn't wrap (a CLI, plain HTTP), recorded as a generation (SDK 0.8.0, P2).

Each scenario runs in a fresh interpreter (OpenTelemetry's providers are global) and prints the spans as JSON. Spans
go through LangFuse's own span processor to an in-memory exporter, so a span LangFuse's export filter would drop is
missing here too. Grafana's counters are captured by replacing ``record_usage``.
"""

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

SDK_ROOT = Path(__file__).resolve().parents[1]

PRELUDE = textwrap.dedent("""
    import json, time
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    import agentic_observability_sdk.tracer as tracer
    import agentic_observability_sdk.metrics as metrics
    spans = InMemorySpanExporter()
    tracer._make_collector_exporter = lambda: spans
    usage = []
    metrics.record_usage = lambda *a: usage.append(list(a))
    from agentic_observability_sdk import get_tracer, trace_agent, trace_tool, record_llm_call
    client = get_tracer()
    results = {}
    def dump():
        client.flush()
        out = {}
        for s in spans.get_finished_spans():
            out[s.name] = {"attrs": {k: v for k, v in dict(s.attributes or {}).items()},
                           "id": format(s.context.span_id, "016x"),
                           "parent": format(s.parent.span_id, "016x") if s.parent else None,
                           "ms": (s.end_time - s.start_time) / 1e6}
        print(json.dumps({"results": results, "usage": usage, "spans": out}, default=str))
""")


def run(code: str, env_extra: "dict | None" = None) -> dict:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("OTEL_", "LANGFUSE_", "DEPLOY_ENV", "TRACE_CAPTURE_IO"))}
    env.update({"PYTHONPATH": str(SDK_ROOT), "LANGFUSE_PUBLIC_KEY": "pk-test", "LANGFUSE_SECRET_KEY": "sk-test",
                "LANGFUSE_HOST": "http://127.0.0.1:9", "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:9",
                "OTEL_SERVICE_NAME": "outreach-worker"})
    env.update(env_extra or {})
    proc = subprocess.run([sys.executable, "-c", PRELUDE + textwrap.dedent(code)], env=env, check=False,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr[-3000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_the_call_is_a_child_span_of_the_step_with_gen_ai_attributes():
    out = run("""
        @trace_tool(name="generate")
        def generate():
            results["ok"] = record_llm_call("claude-sonnet-4-5", 12, 480, cost_usd=0.0213, cache_read_tokens=9000,
                                            cache_write_tokens=1500, provider="anthropic", duration_s=2.5)
        generate()
        dump()
    """)
    assert out["results"]["ok"] is True
    call, step = out["spans"]["chat claude-sonnet-4-5"], out["spans"]["generate"]
    # A child: LangFuse ignores gen_ai.* on a span its observe() opened.
    assert call["parent"] == step["id"]
    a = call["attrs"]
    assert a["gen_ai.operation.name"] == "chat"
    assert a["gen_ai.request.model"] == a["gen_ai.response.model"] == "claude-sonnet-4-5"
    assert a["gen_ai.provider.name"] == a["gen_ai.system"] == "anthropic"
    # OpenTelemetry's input count includes the cache (LangFuse subtracts the cache counts from it).
    assert a["gen_ai.usage.input_tokens"] == 12 + 9000 + 1500
    assert a["gen_ai.usage.output_tokens"] == 480
    assert a["gen_ai.usage.cache_read.input_tokens"] == 9000
    assert a["gen_ai.usage.cache_creation.input_tokens"] == 1500
    assert json.loads(a["langfuse.observation.cost_details"]) == {"total": 0.0213}
    assert 2400 < call["ms"] < 2700                      # backdated by duration_s
    # The step itself is left alone: it stays a span, not a second generation.
    assert not any(k.startswith("gen_ai.") for k in step["attrs"])


def test_prompt_and_response_go_on_the_generation_not_the_step():
    """P7: LangFuse's generation view, playground and evaluators read the generation's own input and output."""
    out = run("""
        @trace_tool(name="generate", capture_input=False, capture_output=False)
        def generate():
            results["ok"] = record_llm_call("claude-sonnet-4-5", 12, 480, provider="anthropic",
                                            input="Write to the CIO", output={"linkedin_dm": "Dear Dr. Lee"})
        generate()
        dump()
    """)
    assert out["results"]["ok"] is True
    call, step = out["spans"]["chat claude-sonnet-4-5"]["attrs"], out["spans"]["generate"]["attrs"]
    assert call["langfuse.observation.input"] == "Write to the CIO"           # a string as it is
    assert json.loads(call["langfuse.observation.output"]) == {"linkedin_dm": "Dear Dr. Lee"}
    assert "langfuse.observation.input" not in step and "langfuse.observation.output" not in step


def test_without_input_or_output_the_generation_has_none():
    out = run("""
        @trace_tool(name="generate")
        def generate():
            record_llm_call("claude-sonnet-4-5", 12, 480, output="only the reply")
        generate()
        dump()
    """)
    a = out["spans"]["chat claude-sonnet-4-5"]["attrs"]
    assert "langfuse.observation.input" not in a
    assert a["langfuse.observation.output"] == "only the reply"


def test_an_input_that_cannot_be_written_is_left_out_and_the_call_still_recorded():
    out = run("""
        loop = {}
        loop["self"] = loop          # json.dumps refuses a circular reference
        @trace_tool(name="generate")
        def generate():
            results["ok"] = record_llm_call("claude-sonnet-4-5", 12, 480, input=loop, output="reply")
        generate()
        dump()
    """)
    assert out["results"]["ok"] is True
    a = out["spans"]["chat claude-sonnet-4-5"]["attrs"]
    assert "langfuse.observation.input" not in a and a["langfuse.observation.output"] == "reply"
    assert a["gen_ai.usage.output_tokens"] == 480


def test_grafana_counters_count_cache_tokens_as_input():
    out = run("""
        @trace_tool(name="generate")
        def generate():
            record_llm_call("claude-sonnet-4-5", 12, 480, cost_usd=0.0213, cache_read_tokens=9000,
                            cache_write_tokens=1500, agent="outreach-generator")
        generate()
        dump()
    """)
    assert out["usage"] == [["outreach-generator", "claude-sonnet-4-5", 10512, 480, 0.0213]]


def test_without_a_cost_langfuse_prices_it_and_grafana_gets_no_zero_cost():
    out = run("""
        @trace_tool(name="generate")
        def generate():
            record_llm_call("claude-sonnet-4-5", 100, 50)
        generate()
        dump()
    """)
    a = out["spans"]["chat claude-sonnet-4-5"]["attrs"]
    assert "langfuse.observation.cost_details" not in a
    assert "gen_ai.system" not in a and "gen_ai.usage.cache_read.input_tokens" not in a
    assert out["usage"] == [["outreach-worker", "claude-sonnet-4-5", 100, 50, None]]   # agent: the service name


def test_outside_a_step_only_the_counters_are_recorded():
    out = run("""
        results["ok"] = record_llm_call("claude-sonnet-4-5", 100, 50, cost_usd=0.001)
        dump()
    """)
    assert out["results"]["ok"] is False
    assert out["spans"] == {}
    assert out["usage"] == [["outreach-worker", "claude-sonnet-4-5", 100, 50, 0.001]]


def test_a_bad_value_records_nothing_and_does_not_raise():
    out = run("""
        @trace_tool(name="generate")
        def generate():
            results["text"] = record_llm_call("m", "many", 50)
            results["negative"] = record_llm_call("m", 10, -1)
            results["cost"] = record_llm_call("m", 10, 5, cost_usd="free")
            results["none"] = record_llm_call("m", None, 5)
        generate()
        dump()
    """)
    assert out["results"] == {"text": False, "negative": False, "cost": False, "none": False}
    assert set(out["spans"]) == {"generate"}
    assert out["usage"] == []


def test_numbers_as_strings_are_accepted_and_the_name_can_be_set():
    out = run("""
        @trace_agent(name="outreach")
        def outreach():
            results["ok"] = record_llm_call("claude-sonnet-4-5", "12", "480", cost_usd="0.02", name="claude -p")
        outreach()
        dump()
    """)
    assert out["results"]["ok"] is True
    a = out["spans"]["claude -p"]["attrs"]
    assert a["gen_ai.usage.input_tokens"] == 12 and a["gen_ai.usage.output_tokens"] == 480


def test_a_failure_inside_the_sdk_does_not_reach_the_caller():
    out = run("""
        def boom(**kw):
            raise RuntimeError("exporter gone")
        tracer._record_llm_span = boom
        @trace_tool(name="generate")
        def generate():
            results["ok"] = record_llm_call("m", 1, 1)
        generate()
        dump()
    """)
    assert out["results"]["ok"] is False
    assert out["usage"] == [["outreach-worker", "m", 1, 1, None]]


def test_record_usage_without_a_cost_adds_tokens_only():
    import agentic_observability_sdk.metrics as metrics

    added = {"tokens": [], "cost": []}

    class Counter:
        def __init__(self, kind):
            self.kind = kind

        def add(self, value, attrs):
            added[self.kind].append(value)

    original = metrics._get_counters
    metrics._get_counters = lambda: (Counter("tokens"), Counter("cost"))
    try:
        metrics.record_usage("a", "m", 10, 5, None)
        metrics.record_usage("a", "m", 1, 1, 0.5)
    finally:
        metrics._get_counters = original
    assert added == {"tokens": [10, 5, 1, 1], "cost": [0.5]}
