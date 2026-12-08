"""Input/output capture per decorator and per process (SDK 0.8.0, P3).

`@trace_agent` / `@trace_tool` take `capture_input` / `capture_output`; `TRACE_CAPTURE_IO` sets the process default.
Precedence: the decorator's argument, then TRACE_CAPTURE_IO, then LangFuse's own variable, then on.

OpenTelemetry's global providers can be set only once per process, so each scenario runs in a fresh interpreter
(as test_logs.py does) and prints the spans it produced as JSON. No network: an in-memory span exporter.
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
STATUS = "langfuse.observation.status_message"

PRELUDE = textwrap.dedent("""
    import asyncio, json, os, warnings
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    import agentic_observability_sdk.tracer as tracer
    spans = InMemorySpanExporter()
    tracer._make_collector_exporter = lambda: spans
    from agentic_observability_sdk import get_tracer, trace_agent, trace_tool
    client = get_tracer()
    def dump():
        client.flush()
        print(json.dumps({s.name: {k: str(v) for k, v in dict(s.attributes or {}).items()}
                          for s in spans.get_finished_spans()}))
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


# One agent and one tool for every scenario; each scenario only changes the decorators' arguments and the env.
FUNCTIONS = """
    @trace_tool(name="tool"{tool_args})
    def tool(contact):
        return "Dear Dr. Saadeh"
    @trace_agent(name="agent"{agent_args})
    def agent(contact):
        return tool(contact)
    agent("Dr. Rami Saadeh")
    dump()
"""


def scenario(env: "dict | None" = None, agent_args: str = "", tool_args: str = "") -> dict:
    return run(FUNCTIONS.format(agent_args=agent_args, tool_args=tool_args), env)


def captured(span: dict) -> "tuple[bool, bool]":
    return INPUT in span, OUTPUT in span


def test_by_default_input_and_output_are_captured():
    out = scenario()
    assert captured(out["agent"]) == (True, True)
    assert captured(out["tool"]) == (True, True)
    assert "Rami Saadeh" in out["agent"][INPUT]


def test_the_decorator_turns_capture_off():
    out = scenario(agent_args=", capture_input=False, capture_output=False",
                   tool_args=", capture_input=False, capture_output=False")
    for span in out.values():
        assert captured(span) == (False, False)
        assert "Saadeh" not in json.dumps(span)


def test_input_and_output_are_separate():
    out = scenario(agent_args=", capture_input=False", tool_args=", capture_output=False")
    assert captured(out["agent"]) == (False, True)
    assert captured(out["tool"]) == (True, False)


def test_trace_capture_io_false_is_the_process_default():
    out = scenario({"TRACE_CAPTURE_IO": "false"})
    assert captured(out["agent"]) == (False, False)
    assert captured(out["tool"]) == (False, False)


def test_an_explicit_argument_beats_the_process_default():
    out = scenario({"TRACE_CAPTURE_IO": "false"}, tool_args=", capture_input=True")
    assert captured(out["tool"]) == (True, False)
    assert captured(out["agent"]) == (False, False)


def test_trace_capture_io_beats_langfuses_variable():
    out = scenario({"TRACE_CAPTURE_IO": "true", "LANGFUSE_OBSERVE_DECORATOR_IO_CAPTURE_ENABLED": "false"})
    assert captured(out["agent"]) == (True, True)


def test_langfuses_variable_is_still_honoured_when_trace_capture_io_is_unset():
    out = scenario({"LANGFUSE_OBSERVE_DECORATOR_IO_CAPTURE_ENABLED": "false"})
    assert captured(out["agent"]) == (False, False)


def test_an_unrecognised_value_turns_capture_off_with_a_warning():
    out = run("""
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            @trace_agent(name="agent")
            def agent(contact):
                return "Dear Dr. Saadeh"
        agent("Dr. Rami Saadeh")
        client.flush()
        span = {s.name: dict(s.attributes or {}) for s in spans.get_finished_spans()}["agent"]
        print(json.dumps({"input": "langfuse.observation.input" in span,
                          "output": "langfuse.observation.output" in span,
                          "warned": any("TRACE_CAPTURE_IO" in str(w.message) for w in caught)}))
    """, {"TRACE_CAPTURE_IO": "flase"})
    assert out == {"input": False, "output": False, "warned": True}


def test_the_setting_is_read_when_the_function_is_decorated():
    out = run("""
        @trace_agent(name="agent")
        def agent(contact):
            return "Dear Dr. Saadeh"
        os.environ["TRACE_CAPTURE_IO"] = "false"     # too late for agent, which is already decorated
        agent("Dr. Rami Saadeh")
        dump()
    """)
    assert captured(out["agent"]) == (True, True)


def test_async_functions_follow_the_same_rules():
    out = run("""
        @trace_tool(name="tool", capture_input=False, capture_output=False)
        async def tool(contact):
            return "Dear Dr. Saadeh"
        @trace_agent(name="agent", capture_input=False, capture_output=False)
        async def agent(contact):
            return await tool(contact)
        asyncio.run(agent("Dr. Rami Saadeh"))
        dump()
    """)
    for span in out.values():
        assert captured(span) == (False, False)


def test_an_exception_message_is_recorded_even_with_capture_off():
    """Why trace redaction (P5) is needed whatever capture says: LangFuse records str(exception) on the step."""
    out = run("""
        @trace_agent(name="agent", capture_input=False, capture_output=False)
        def agent(contact):
            raise RuntimeError(f"could not write to {contact}")
        try:
            agent("Dr. Rami Saadeh")
        except RuntimeError:
            pass
        dump()
    """)
    assert "Rami Saadeh" in out["agent"].get(STATUS, "")
    assert captured(out["agent"]) == (False, False)
