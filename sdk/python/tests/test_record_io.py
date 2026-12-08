"""record_io(): the current step's input/output, written by the application (SDK 0.8.0, P1).

For steps whose automatic capture is off (P3): the application chooses what goes, and writes it through the SDK
instead of LangFuse's client. Each scenario runs in a fresh interpreter (OpenTelemetry's providers are global) and
prints the spans as JSON; spans go to an in-memory exporter, no network.
"""

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

SDK_ROOT = Path(__file__).resolve().parents[1]

INPUT = "langfuse.observation.input"
OUTPUT = "langfuse.observation.output"

PRELUDE = textwrap.dedent("""
    import asyncio, json
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    import agentic_observability_sdk.tracer as tracer
    spans = InMemorySpanExporter()
    tracer._make_collector_exporter = lambda: spans
    from agentic_observability_sdk import get_tracer, trace_agent, trace_tool, record_io
    client = get_tracer()
    results = {}
    def dump():
        client.flush()
        print(json.dumps({"results": results,
                          "spans": {s.name: {k: str(v) for k, v in dict(s.attributes or {}).items()}
                                    for s in spans.get_finished_spans()}}))
""")


def run(code: str, env_extra: "dict | None" = None) -> dict:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("OTEL_", "LANGFUSE_", "DEPLOY_ENV", "TRACE_CAPTURE_IO"))}
    env.update({"PYTHONPATH": str(SDK_ROOT), "LANGFUSE_PUBLIC_KEY": "pk-test", "LANGFUSE_SECRET_KEY": "sk-test",
                "LANGFUSE_HOST": "http://127.0.0.1:9", "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:9"})
    env.update(env_extra or {})
    proc = subprocess.run([sys.executable, "-c", PRELUDE + textwrap.dedent(code)], env=env, check=False,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr[-3000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_input_and_output_are_written_on_a_step_with_capture_off():
    out = run("""
        @trace_tool(name="write", capture_input=False, capture_output=False)
        def write(contact):
            results["ok"] = record_io(input={"contact_id": "c-42", "touch": 1}, output={"chars": 512})
            return "Dear Dr. Saadeh"
        write("Dr. Rami Saadeh")
        dump()
    """)
    span = out["spans"]["write"]
    assert out["results"]["ok"] is True
    assert json.loads(span[INPUT]) == {"contact_id": "c-42", "touch": 1}
    assert json.loads(span[OUTPUT]) == {"chars": 512}
    assert "Saadeh" not in json.dumps(span)


def test_input_only_and_output_only():
    out = run("""
        @trace_tool(name="in_only", capture_input=False, capture_output=False)
        def in_only():
            record_io(input="summary in")
        @trace_tool(name="out_only", capture_input=False, capture_output=False)
        def out_only():
            record_io(output="summary out")
        in_only(); out_only()
        dump()
    """)
    assert INPUT in out["spans"]["in_only"] and OUTPUT not in out["spans"]["in_only"]
    assert OUTPUT in out["spans"]["out_only"] and INPUT not in out["spans"]["out_only"]


def test_it_writes_the_innermost_open_step():
    out = run("""
        @trace_tool(name="tool", capture_input=False, capture_output=False)
        def tool():
            record_io(output="from the tool")
        @trace_agent(name="agent", capture_input=False, capture_output=False)
        def agent():
            tool()
            record_io(output="from the agent")
        agent()
        dump()
    """)
    assert "from the tool" in out["spans"]["tool"][OUTPUT]
    assert "from the agent" in out["spans"]["agent"][OUTPUT]


def test_outside_a_step_it_returns_false_and_writes_nothing():
    out = run("""
        results["outside"] = record_io(input="x", output="y")
        results["nothing"] = record_io()
        dump()
    """)
    assert out["results"] == {"outside": False, "nothing": False}
    assert out["spans"] == {}


def test_without_tracing_configured_it_never_raises():
    proc = subprocess.run(
        [sys.executable, "-c",
         ("import json\nfrom agentic_observability_sdk import record_io\n"
          "print(json.dumps(record_io(input='x')))")],
        env={k: v for k, v in os.environ.items() if not k.startswith(("OTEL_", "LANGFUSE_"))}
        | {"PYTHONPATH": str(SDK_ROOT)},
        capture_output=True, text=True, timeout=60, check=False)
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert json.loads(proc.stdout.strip().splitlines()[-1]) is False


def test_a_value_that_cant_be_serialised_doesnt_raise():
    out = run("""
        class Opaque:
            __slots__ = ()
            def __repr__(self): raise RuntimeError("no repr")
        @trace_tool(name="tool", capture_input=False, capture_output=False)
        def tool():
            results["ok"] = record_io(input=Opaque())
            results["after"] = record_io(output="still works")
        tool()
        dump()
    """)
    assert out["results"]["ok"] in (True, False)
    assert out["results"]["after"] is True
    assert "still works" in out["spans"]["tool"][OUTPUT]


def test_with_capture_output_on_the_return_value_replaces_an_earlier_output():
    """Pinned: observe() writes the return value as output when the function returns. If a LangFuse upgrade changes
    this, the documented rule (use output= on steps with capture off) needs revisiting."""
    out = run("""
        @trace_tool(name="tool", capture_input=False)            # capture_output stays on
        def tool():
            record_io(output="written by record_io")
            return "the return value"
        tool()
        dump()
    """)
    assert "the return value" in out["spans"]["tool"][OUTPUT]
    assert "written by record_io" not in out["spans"]["tool"][OUTPUT]


def test_async_steps():
    out = run("""
        @trace_tool(name="tool", capture_input=False, capture_output=False)
        async def tool():
            await asyncio.sleep(0)
            record_io(input="async in", output="async out")
        asyncio.run(tool())
        dump()
    """)
    assert "async in" in out["spans"]["tool"][INPUT]
    assert "async out" in out["spans"]["tool"][OUTPUT]
