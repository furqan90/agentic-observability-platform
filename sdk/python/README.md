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

### Logs and users (SDK 0.4.0)

```python
import logging
from agentic_observability_sdk import init_logging, trace_attributes

logging.basicConfig(level=logging.INFO)   # your own setup first: loggers filter before handlers
init_logging()                            # INFO+ over OTLP -> Collector -> Loki; no-op without an endpoint

log = logging.getLogger(__name__)
log.info("turn.done", extra={"ms": 412, "sources": 6})   # an event name + fields, never the user's text

with trace_attributes(user_id=browser_id, session_id=thread_id):   # opaque ids only
    run(question)                                                 # a @trace_agent function
```

A line written inside a `@trace_agent` span carries its trace id, so Grafana links it to the trace in LangFuse.
`from agentic_observability_sdk.logs import init_logging` works without `langfuse` installed. See
[CONTRACT.md §8](../CONTRACT.md).

### Redaction (SDK 0.6.0)

```python
from agentic_observability_sdk import install_redaction, redact_text

logging.basicConfig(level=logging.INFO)   # your handlers first
install_redaction()                       # every root handler: console, files (init_logging's has it already)
```

One rule set, `agentic_observability_sdk/redaction_rules.json`, scrubs keys, tokens, `Authorization` values,
`password=`-style assignments, secret-named fields and emails from every log line **before any handler writes
it**: the formatted message (secrets passed as `args` too), the exception's traceback, and each `extra={...}`
field. The Collector's `transform/log_redaction` is generated from the same file (`scripts/gen-collector-config.py`)
and redacts again; `scripts/check_collector_redaction.py` proves both give the same result on the file's examples.
Redaction catches secrets, which have a shape. It can't recognise a user's question: keep that out of logs.

### Scores (SDK 0.5.0)

```python
from agentic_observability_sdk import score_trace, delete_score, score_id_for

sid = score_id_for(trace_id, voter, "user_feedback")          # same inputs → same id → a resend replaces it
ok = score_trace(trace_id, "user_feedback", 0, data_type="BOOLEAN", score_id=sid, comment="…")
# ok is True only when LangFuse accepted it; it never raises. Call it off the request path (it's blocking).
```

### Making LLM calls visible (prompts + responses)

`@trace_agent` records function args/return — not internal LLM calls. Use the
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
