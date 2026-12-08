# How `setup()` works: logging, the Collector, and the request middleware

*SDK 0.6.0. This explains what happens inside a service that calls `setup()`. For how to call it, see the
[README](README.md) ("Logging: one call") and [AGENT-ONBOARDING.md](AGENT-ONBOARDING.md) step 4a+. The
contract is [CONTRACT.md §8.2b](../CONTRACT.md).*

```python
from agentic_observability_sdk import setup

app = FastAPI()
setup("my-agent", app=app, log_dir="/app/logs", trust_incoming_traceparent=False)
```

`setup()` does two jobs: it **takes over the process's logging**, and it **wraps the web app in a request
logger** (the middleware). Call it once, at import time, right after the app object is created, so it runs
before the server handles any request.

## 1. What the call does, step by step

1. **Names the service.** The name (`my-agent`) is the log file's name and Loki's `service_name` label. If
   `OTEL_SERVICE_NAME` isn't set, it's set to this name, so files, Loki and traces all agree.
2. **Sets the baseline level** from `level=` or `LOG_LEVEL` (default INFO). The root logger is set to it, so
   a DEBUG call is dropped immediately unless a DEBUG window is open.
3. **Removes any logging already set up** and installs three outputs on the root logger:

   | Output | Where | Format | Lets through |
   |---|---|---|---|
   | Console | stdout (`docker logs`) | `time LEVEL logger [trace_id] message` | the baseline only |
   | File | `<log_dir>/<service>.log` | one JSON object per line | everything the loggers produce |
   | OTLP | the Collector, then Loki | an OpenTelemetry log record | INFO and above |

   Two filters sit on every output: one **stamps the trace id**, and one **redacts secrets** with the
   platform's shared rules. Both run before anything is written.

   With `replace_handlers=False` (SDK 0.8.0), the handlers already there **stay**, untouched: no filter is added
   to them, so they write what they always wrote, unredacted. The three outputs are added beside them (usually
   only OTLP, with `console=False` and no `log_dir`). For a service whose own files feed something that reads
   their format.
4. **Quiets noisy libraries:** `urllib3`, `httpcore`, `httpx`, `httpx2`, `openai`, `kombu`, `celery` … are set
   to WARNING. `httpx` alone would print every URL it calls at INFO, query strings included, and a query
   string can hold a user's question.
5. **Rewires uvicorn:** its server log (start-up, start-up failure, shutdown) flows into the three outputs, and
   its access log is switched off, because it prints query strings. The middleware's `http.request` line
   replaces it.
6. **Catches crashes:** an unhandled exception in any thread is logged at CRITICAL (`unhandled.exception`)
   before Python's default handling.
7. **Starts the level watcher:** a background thread that reads `<log_dir>/log-level.json` every 5 seconds.
   This is the DEBUG switch; see section 4.
8. **Tests the redaction:** it logs a fake key through the filter, and writes `log.redaction_failed` at
   WARNING if the key comes out unredacted.
9. **Wraps the app in the request middleware** (`app=`); see section 3. With `celery_app=` instead, it stops
   Celery from taking over the root logger, and Celery's task loggers flow through the same outputs.

It **never raises**. If the log folder isn't writable or there's no Collector address, that part is skipped and
the service runs with the rest. Calling it again changes nothing, except attaching another app.

## 2. How a log line reaches the OpenTelemetry Collector

Take one call, `logger.info("turn.done", extra={"ms": 412})`:

```
your code
  │ logger.info("turn.done", extra={"ms": 412})
  ▼
logger level check (INFO ≥ baseline?) ─ no → dropped
  │ yes, passed up to the root logger
  ▼
root logger → each of the three outputs, in turn:
  ├─ filters: trace id stamped (from the current span), secrets redacted
  ├─ console  → stdout
  ├─ file     → one JSON line in <log_dir>/<service>.log
  └─ OTLP output
        │ converted to an OpenTelemetry LogRecord: body "turn.done", severity, trace_id/span_id,
        │ attributes {ms: 412, code.*}, resource {service.name, deployment.environment, host.name, tl.project}
        ▼
      in-memory queue (2,048 records) ── full? dropped and counted, never blocks the caller
        │ a background thread sends a batch every second
        ▼
      HTTP POST  {OTEL_EXPORTER_OTLP_ENDPOINT}/v1/logs
        e.g. http://otel-collector:4318 on the Collector's Docker network,
             or http://host.docker.internal:4318 from a container to a Collector on its host
        ▼
OpenTelemetry Collector (port 4318, the OTLP receiver), logs pipeline:
   limit memory → set the project → redact again (the same rules, generated) → drop below INFO and health
   checks → add deployment.platform → batch → send to Loki (queue kept on disk, retried for up to 30 min)
        ▼
Loki: labels service_name, deployment_environment, host_name, tl_project;
      trace_id and the extra fields as per-line metadata
        ▼
Grafana: find every line of a request or turn by its trace_id
```

Worth knowing:
- **The trace id is taken at the moment the line is written:** whichever span is current then. Inside a
  `@trace_agent` function, that's the run's trace.
- **Logs and traces travel separately.** `setup()` only handles logs. Traces come from `get_tracer()`: spans go
  to the same Collector on `/v1/traces` and on to LangFuse. They meet only through the shared trace id.
- **If the Collector is down,** batches fail in the background thread and are counted as dropped
  (`agent_log_records_dropped_total`); requests are never slowed. The exporter's own error lines are kept out
  of the OTLP output, otherwise a broken pipeline would feed on its own failures. They appear only in the
  console and the file.
- **Turning shipping off:** with no `OTEL_EXPORTER_OTLP_ENDPOINT`, or with `OTEL_LOGS_EXPORTER=none` (a
  service that sends traces but keeps its logs local), the OTLP output isn't created, and logs stay in the
  console and the file.
- **Secrets are redacted twice:** in the process (every output) and again in the Collector, from one rule file
  (`redaction_rules.json`). Redaction catches things with a shape (keys, tokens, passwords, emails). It can't
  recognise a user's question: keep that out of INFO-and-above lines.

## 3. What middleware is, and what the SDK's does

**Middleware** is code that wraps a whole web app, so every request passes through it on the way in and every
response on the way out. The routes never call it; it sits around them like a layer of an onion.

FastAPI (built on Starlette) already stacks a few of these:

```
uvicorn
  └─ RequestLogMiddleware   ← the SDK's, outermost
       └─ ServerErrorMiddleware   (turns an unhandled crash into a 500)
            └─ any middleware the app adds
                 └─ ExceptionMiddleware   (HTTPException → its status)
                      └─ router → your route, e.g. POST /chat
```

The SDK's middleware ([http.py](agentic_observability_sdk/http.py)) is **outermost on purpose**, so it sees
everything, including crashes and errors from other middleware. It gets there by wrapping the function
Starlette uses to build its stack on the first request; an `add_middleware` call made later would otherwise
wrap around it.

**What it does for each request:**
1. **On the way in:** skips health checks (`/health`, `/healthz`, `/ready`, `/metrics`), opens a small
   per-request record of "the trace this request ran in" ([request_scope.py](agentic_observability_sdk/request_scope.py)),
   and wraps the request and response streams so it can count bytes.
2. **Trace from the caller:** only with `trust_incoming_traceparent=True`. It restores the caller's
   `traceparent` header, so every line of the request joins the caller's trace. Use it for a service behind
   another of yours (an API an agent calls); leave it off for anything facing browsers, which must never choose
   the trace.
3. **While the route runs:** when `@trace_agent` starts a new trace, or `trace_context()` restores one (for
   example a feedback route joining the judged answer's trace), they record that trace in the per-request
   record. The first one recorded wins.
4. **When the response starts:** it adds a `traceparent` response header with that trace, so a client can find
   its request in LangFuse and Grafana. No route code is needed.
5. **After the response:** it writes one `http.request` line, inside that trace: method, **route pattern**
   (`/items/{item_id}`, never the path or its query string), status, milliseconds, request and response bytes,
   and the caller's type (`browser`, `httpx`, `curl` …). INFO below 500, ERROR from 500.
6. **If the route crashed:** the line is written at ERROR with the redacted traceback, in the trace. When the
   app's error middleware has already answered 500, the error isn't passed on again: uvicorn would only log it a
   second time, after the trace has closed.
7. **Request and response bodies:** only during a DEBUG window that names `agentic_observability_sdk.http`.
   JSON only, capped at 8 KB each, redacted. The request stream is copied as it passes, never consumed.

**The calls a service makes** get the same treatment from `instrument_httpx(client)`: each call carries the
current `traceparent` header and writes an `http.client` line (method, path without the query, status, ms) in
the current trace.

### One request, end to end

An agent behind a browser, calling a retrieval API that trusts it:

```
browser ─POST /chat──► agent middleware (scope opened; incoming traceparent ignored)
                          └► /chat route → run (@trace_agent: new trace T, recorded in the scope)
                                 ├ turn.start, retrieval.done, turn.done   … all carry T
                                 └ instrumented client ─GET /search + traceparent T─► API
                                       API middleware (trusted): restores T → its lines carry T,
                                       its http.request line carries T
◄─200 + header traceparent: T─ agent middleware writes "http.request POST /chat 200 …" under T
```

In Grafana, searching for `trace_id = T` then shows, in order: the agent's `turn.start`, its `http.client GET
/search`, the API's `http.request GET /search` and its own events, the agent's `turn.done`, and the agent's
`http.request POST /chat`.

## 4. The DEBUG switch

Write `<log_dir>/log-level.json`; every process watching that folder applies it within 5 seconds, with no
restart:

```json
{"level": "DEBUG", "loggers": ["my_agent", "agentic_observability_sdk.http"],
 "until": "2026-12-01T12:15:00Z", "set_by": "who and why"}
```

- The named loggers (or the root logger, with no `loggers`) go to `level` until `until`, capped at 2 hours; a
  file without `until` gets 15 minutes. After that, or when the file is deleted, they go back.
- **DEBUG reaches the file only.** The console stays at the baseline and the OTLP output at INFO.
- Every change writes `log.level_changed` at INFO (so Loki shows who opened a window and when it closed).
- A file that doesn't parse is ignored, with one `log.level_file_invalid` warning.

## 5. Where things live

| Module | What |
|---|---|
| [observability.py](agentic_observability_sdk/observability.py) | `setup()`, `annotate()`, `flush()` |
| [logfiles.py](agentic_observability_sdk/logfiles.py) | the trace id filter, JSON lines, daily + size rotation |
| [redaction.py](agentic_observability_sdk/redaction.py), [redaction_rules.json](agentic_observability_sdk/redaction_rules.json) | in-process redaction and the shared rules |
| [levels.py](agentic_observability_sdk/levels.py) | the DEBUG switch |
| [http.py](agentic_observability_sdk/http.py), [request_scope.py](agentic_observability_sdk/request_scope.py) | the request middleware, the request's trace, `instrument_httpx()` |
| [logs.py](agentic_observability_sdk/logs.py) | the OTLP output (queue, batching, export) |
| [testing.py](agentic_observability_sdk/testing.py) | `capture_logs()`, `assert_no_text()` for your tests |
