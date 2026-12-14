# Observability SDK

Instrumentation facade for all agent projects.
**Agents import this — never `langfuse` directly.**

> **New to this?** Start with **[AGENT-ONBOARDING.md](AGENT-ONBOARDING.md)** —
> it covers everything from install to verifying your first trace in LangFuse and Grafana.

---

## Quick reference

### Install

```bash
# From the platform repo (local / monorepo)
pip install -e ./sdk/python

# From GitHub (agent projects outside the monorepo)
pip install "agentic-observability-sdk @ git+https://github.com/furqan90/agentic-observability-platform.git#subdirectory=sdk/python"
```

### Env vars (set on every agent host)

```env
LANGFUSE_PUBLIC_KEY=pk-lf-local     # keys of the project below
LANGFUSE_SECRET_KEY=sk-lf-local
LANGFUSE_PROJECT=agents             # optional, SDK 0.3.0+: project slug (otel/projects.yaml); unset -> default project
LANGFUSE_HOST=http://<platform-host>:3000
OTEL_EXPORTER_OTLP_ENDPOINT=http://<platform-host>:4318
DEPLOY_ENV=local
```

### Minimum viable trace

```python
import atexit
from agentic_observability_sdk import get_tracer, trace_agent, trace_tool, record_usage, shutdown

get_tracer()               # once at startup
atexit.register(shutdown)  # flush on exit

@trace_agent(name="my-agent", tags=["demo"])
def run(user_input: str) -> str:
    result = search(user_input)
    record_usage("my-agent", "gpt-4o", 800, 200, 0.012)
    return result

@trace_tool(name="search")
def search(q: str) -> str:
    ...
```

### Logging: one call (SDK 0.6.0)

```python
from agentic_observability_sdk import setup, instrument_httpx, trace_attributes

setup("my-agent", app=app, log_dir="/app/logs")     # FastAPI app; an API behind an agent adds
                                                    # trust_incoming_traceparent=True; Celery: celery_app=
kb = instrument_httpx(httpx.Client(base_url=KB))    # calls carry the trace; an http.client line each

log = logging.getLogger(__name__)
log.info("turn.done", extra={"ms": 412, "sources": 6})   # an event name + fields, never the user's text

with trace_attributes(user_id=browser_id, session_id=thread_id):   # opaque ids only
    run(question)                                                 # a @trace_agent function
```

`setup()` replaces the process's logging and never raises:

| Where | What | Level |
|---|---|---|
| console (`docker logs`) | plain text with `[trace_id]` | the baseline: `LOG_LEVEL` (default INFO) |
| `<log_dir>/<service>.log` | JSON lines (traceback included), daily + 50 MB rotation, gzipped, 7 days | everything the loggers produce |
| OTLP → Collector → Loki | when `OTEL_EXPORTER_OTLP_ENDPOINT` is set, unless `OTEL_LOGS_EXPORTER=none` | INFO and above |

- **Every handler** redacts (see "Redaction") and stamps the trace id; noisy libraries (`urllib3`, `httpx`,
  `httpx2`, `openai`, `kombu` ...) are held at WARNING; uncaught exceptions in any thread are logged CRITICAL.
- **DEBUG without a restart:** write `<log_dir>/log-level.json`, e.g.
  `{"level": "DEBUG", "loggers": ["my_agent"], "until": "2026-12-01T12:15:00Z", "set_by": "me"}`. Re-read every
  5 s; capped at 2 hours; DEBUG reaches the file only. Name `agentic_observability_sdk.http` to also log request
  and response bodies (JSON, 8 KB, redacted).
- **Requests** (`app=`): one `http.request` line each (route template, never the path or query; status; ms;
  sizes), in the request's trace; a crash logged with its traceback, in the trace. The trace the handler chose
  (`@trace_agent`, `trace_context`) comes back as the `traceparent` response header, with no route code.
- **Callers you don't trust** (the default): their `traceparent`, `tracestate` and `baggage` are removed from
  the request, and the app runs with no parent span, so a browser can't choose or join a trace (SDK 0.7.0).
- **FastAPI 0.165+** traces, measures and logs requests itself, starting each request's span from the incoming
  `traceparent`; `setup(app=)` switches that off (SDK 0.7.0). Older SDKs on newer FastAPI let a browser choose
  the turn's trace.
- **Uvicorn:** its server log (start-up, failures) goes through the handlers; its access log is off (it prints
  query strings).
- `annotate(**metadata)` adds metadata to the current trace step, best-effort. `record_io(input=, output=)` writes
  its input/output, for steps with capture off (SDK 0.8.0).
- Tests: `agentic_observability_sdk.testing.capture_logs()` + `assert_no_text(records, "user text")`.

How it works inside (the three outputs, the path to the Collector, the middleware): [HOW-LOGGING-WORKS.md](HOW-LOGGING-WORKS.md).

0.6.0 removed `init_logging()` / `flush_logging()` / `shutdown_logging()` from the public names: `setup()`
(and `flush()`) replace them. See [CONTRACT.md §8](../CONTRACT.md).

### Scores (SDK 0.5.0)

```python
from agentic_observability_sdk import score_trace, delete_score, score_id_for

sid = score_id_for(trace_id, voter, "user_feedback")          # same inputs → same id → a resend replaces it
ok = score_trace(trace_id, "user_feedback", 0, data_type="BOOLEAN", score_id=sid, comment="…")
# ok is True only when LangFuse accepted it; it never raises. Call it off the request path (it's blocking).
```

### Making LLM calls visible (prompts + responses)

`@trace_agent` records function args/return — not internal LLM calls. (Where args or results hold personal data,
pass `capture_input=False, capture_output=False`, or set `TRACE_CAPTURE_IO=false` for the process: SDK 0.8.0.) Use the
framework-specific helper so prompts and responses become LangFuse observations:

```python
# LangChain / LangGraph
from agentic_observability_sdk import get_langchain_handler
handler = get_langchain_handler()
result = llm.invoke(messages, config={"callbacks": [handler]})

# OpenAI SDK (drop-in replacement for openai.OpenAI())
from agentic_observability_sdk import get_openai_client
client = get_openai_client()
client.chat.completions.create(model="gpt-4o", messages=messages)

# Anthropic SDK — via OpenInference auto-instrumentation (full native SDK)
from agentic_observability_sdk import get_anthropic_client
client = get_anthropic_client()   # instruments anthropic at process level
client.messages.create(model="claude-sonnet-4-6", messages=messages, max_tokens=1024)

# -- OR -- via OpenAI-compatible endpoint (no extra install, limited surface)
client = get_openai_client(api_key=os.environ["ANTHROPIC_API_KEY"],
                           base_url="https://api.anthropic.com/v1")
client.chat.completions.create(model="claude-sonnet-4-6", messages=messages)
```

Install only what your agent uses:
```bash
pip install "agentic-observability-sdk[openai]"      # OpenAI
pip install "agentic-observability-sdk[anthropic]"   # Anthropic
pip install "agentic-observability-sdk[langchain]"   # LangChain/LangGraph
pip install "agentic-observability-sdk[all]"         # everything
```

### What goes where

| You want to see… | Go to |
|---|---|
| Trace tree, prompts, responses, cost, eval scores | LangFuse `:3000` |
| Agent rate / error / latency next to infra | Grafana `:3001` |
| Log lines, linked to their traces | Grafana `:3001` → Explore → Loki |
| To change the tracing backend | Edit `tracer.py` only |

---

Full details, troubleshooting, and the "one rule you must not break" →
**[AGENT-ONBOARDING.md](AGENT-ONBOARDING.md)**
