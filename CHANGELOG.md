# Changelog

Each release is a tag `vX.Y.Z` of this repository; its feedback-api image is `ghcr.io/furqan90/feedback-api:X.Y.Z`.
The Python SDK has its own version, given with each release.

## 1.3.1 — 2026-12-15

Agent Ops' cost panel counts every call. SDK 0.8.0, unchanged; feedback-api unchanged, published as
`ghcr.io/furqan90/feedback-api:1.3.1`. A deploy restarts Prometheus.

### Fixed

- **Agent Ops' cost panel showed about $0 for an application with few LLM calls.** Prometheus began each new counter
  series at its first value, which `increase()` and `rate()` never count, and since SDK 0.8.0 every forked worker
  is a new series. tlx-outreach's last 6 hours showed $0 while its counters held $0.744. Prometheus now stores a 0
  at each counter's start time (`--enable-feature=created-timestamp-zero-ingestion`), and scrapes the Collector in
  protobuf, the only format in which the Collector sends that start time (same metric names and labels; the text
  formats stay as fallbacks). Every panel built on `increase()` or `rate()` of the Collector's counters (tokens,
  cost, spans) gains the first value of each new series. Series that started before the deploy keep their gap; a
  deploy restarts Prometheus.

## 1.3.0 — 2026-12-15

Trace redaction in the Collector; the SDK can keep personal data out of traces and record an LLM call no wrapper
covers. SDK 0.8.0; feedback-api unchanged, published as `ghcr.io/furqan90/feedback-api:1.3.0`.

**Before taking it:**
- **A stack:** replay its last 30 days of traces with `scripts/replay_trace_redaction.py` (0 JSON values broken, no
  false positives). From this release LangFuse stores new trace content masked (`<email>`, `<redacted>`), and that
  can't be undone for the traces masked.
- **An application moving to SDK 0.8.0:** raise OpenTelemetry to 1.44 or later (`opentelemetry-instrumentation-logging`
  0.65b0 or later). An application can stay on SDK 0.7.0: the stack accepts it, and nothing below changes for it
  except the trace redaction.

### Added

- SDK: `@trace_agent` and `@trace_tool` take `capture_input` / `capture_output`, so a function whose arguments or
  result hold personal data isn't recorded as the step's input or output. `TRACE_CAPTURE_IO=false` turns capture off
  for the whole process; a decorator's own argument still wins. An application no longer needs LangFuse's
  `LANGFUSE_OBSERVE_DECORATOR_IO_CAPTURE_ENABLED`, which is still honoured when `TRACE_CAPTURE_IO` is unset. A value
  that is neither true nor false turns capture off, with a warning. Exception messages are still recorded on the
  step whatever capture says.
- SDK: `record_io(input=, output=)` writes the current step's input and/or output, for steps with capture off whose
  input or output may still be recorded once the application has chosen what goes. It replaces calling LangFuse's
  `update_current_span()` from application code. Best-effort: returns False, never raises, when no step is open.
  `None` leaves that one as it is.
- SDK: `record_llm_call(model, input_tokens, output_tokens, *, cost_usd=, cache_read_tokens=, cache_write_tokens=,
  agent=, provider=, duration_s=, name=)` records an LLM call no wrapper covers (a CLI such as `claude -p`, plain
  HTTP): a child span of the current step with OpenTelemetry's `gen_ai.*` attributes, which LangFuse shows as a
  generation with model, tokens and cost, plus Grafana's counters. A child span because LangFuse ignores `gen_ai.*`
  on a span its decorator opened. Token counts don't overlap (Anthropic's form); the span carries their sum as
  OpenTelemetry defines it. A given cost goes in LangFuse's own cost field (OpenTelemetry has none); without one
  LangFuse prices the call itself. Never raises. `input=` / `output=` put the call's prompt and response on the
  generation itself, where LangFuse's generation view, playground and evaluators read them (a string as it is,
  anything else as JSON; one that can't be encoded is left out and the call still recorded). Without them a CLI
  call's generation showed tokens and cost but no text, even when the step above it had both. The application
  decides what may be kept; the Collector's trace redaction applies to both.
- SDK: `record_usage(..., cost_usd=None)` records tokens only, instead of failing to add a cost.
- `scripts/check_llm_call_in_langfuse.py`: sends a `record_llm_call()` trace straight to a LangFuse project, checks it
  shows as exactly one generation per call with the right model, tokens, cost, input and output, and deletes it. Run it whenever the
  SDK's `langfuse` pin moves or LangFuse is upgraded.
- SDK: `setup(replace_handlers=False)` keeps the root logger's existing handlers and only adds the SDK's, for a
  service with its own log files. Kept handlers get none of the SDK's filters (their output is unchanged, not
  redacted), and Celery's start-up keeps them too. The default still replaces them.

- Collector: **trace redaction.** The shared rule set (and a deployment's `redaction.extra.json`) now also runs on
  traces, in `transform/trace_redaction`: every string attribute of a span (so LangFuse's input, output, metadata
  and status message), the span's status message, and its events' attributes (an exception's message and stack
  trace); attributes named like a secret are deleted. Every project, no opt-out. Until now traces had only three
  attributes deleted, and an exception's message reached LangFuse whatever an application's capture settings were.
  **What LangFuse stores changes:** emails become `<email>`, keys and tokens `<redacted>`, in trace content too, and
  evaluations and datasets built from new traces see the masked text.
- `scripts/replay_trace_redaction.py`: runs a stack's stored trace content (a read-only ClickHouse export) through
  the rules offline and reports hits per project and rule, samples, and JSON values that would break. Run it on a
  stack before it takes this release.

### Changed

- Redaction rules: rewritten to be safe on JSON-encoded text, which trace values often are. A replay of the PC's
  last 30 days of traces (10,031 observations) found three rules damaging them: `openai_style_key` matched inside
  words and base64 data (`risk-based-…` lost all but `ri`; encoded model data lost up to 2.5 KB a value),
  `secret_header_line` ran to the end of a JSON value and broke it, and `email` took the `n` of an escaped newline
  as an address's first letter (14 values broken). A rule now starts at the start, a JSON escape, or a character
  that can't continue a word (never `\b`, which also missed a key right after an escaped newline), and value
  classes stop at `\` and `"`. The replay of the new rules: 0 JSON values broken, no false positives left in the
  pilot's traces. In logs the change is the same: a secret or address right after an escaped newline (`\n`) is now
  masked, a quoted value with an escaped quote is masked whole, and hyphenated words such as `risk-based-…` and
  base64 text containing `sk-` are no longer cut. Everything else is masked as before.
- `scripts/gen-collector-config.py` refuses a rule (the platform's or a deployment's) that breaks a JSON-encoded
  value, and a replacement the Collector reads differently from Python (`$1sk` is a group named `1sk` in RE2:
  write `${1}sk`). It warns about a deployment rule that misses a match right after an escaped newline (one
  starting with `\b`).
- `scripts/check_collector_redaction.py` checks traces too: each case in a span attribute, the status message and an
  exception event, plain and inside JSON, against Python.

### Fixed

- SDK: **token and cost counters from a forked worker were under-counted** (Celery prefork, `uvicorn --workers`).
  Every child reported under its parent's `service.instance.id`, so their cumulative counters overwrote each other
  in Prometheus: four children recording 1,000 to 4,000 tokens showed 4,000, not 10,000. OpenTelemetry 1.44 gives
  each forked process its own id, so **the SDK now requires `opentelemetry-sdk` and `opentelemetry-exporter-otlp`
  1.44 or later, and `opentelemetry-instrumentation-logging` 0.65b0 or later.** An application that pins
  OpenTelemetry 1.40 to 1.43 must raise its pins to take this release. In a forked child, `service.instance.id`
  (Prometheus `exported_instance`) is now a UUID per process; the Agent Ops cost panel already sums over it.

- SDK: log shipping shuts down cleanly on OpenTelemetry 1.4x. Its log processor and exporter took no arguments in
  `shutdown()`, and OpenTelemetry 1.46 passes `timeout_millis`, so every process that shipped logs raised a `TypeError`
  at exit and could lose its last lines. Both now hand on whatever they are given (tested on 1.40 and 1.46).
- SDK: **log files lost lines when several processes shared one** (Celery's prefork workers, `setup(log_dir=)`). A
  writer checked whether the file had been rotated, then wrote; if another process renamed and gzipped the file in
  between, the line went into a file about to be deleted. In a stress test the two-process case lost 1 to 3 lines
  in 12 of 48 runs. Writers now hold a shared lock on `<file>.lock` from the check to the end of the write, rotation
  holds it exclusively, and each process opens its own lock descriptor after a fork. Gzip runs after the lock is
  released, so no process's logging waits for compression. 0 of 48 after the fix; a four-writer test now catches
  the race without outside load. Only the local files were affected; what goes to Loki was never touched by this.

## 1.2.1 — 2026-12-08

A deploy no longer breaks single-file mounts on Docker Desktop. SDK 0.7.0, unchanged; feedback-api unchanged,
published as `ghcr.io/furqan90/feedback-api:1.2.1`.

### Fixed

- `ci/deploy.sh` no longer replaces the deployed files: a file that changed is written into the existing one, and one
  that didn't is left alone. A container that mounts a single file (the Collector's, Prometheus's, Loki's, ClickHouse's,
  feedback-api's configuration) lost it on Docker Desktop after a deploy, and read it as missing at its next reload;
  ClickHouse then dropped its metrics port and *ClickHouse can't store traces* fired. Deploys print how many files
  they wrote.

## 1.2.0 — 2026-12-07

The old single-VM deploy goes; a subnet change is applied. SDK 0.7.0, unchanged; feedback-api unchanged, published
as `ghcr.io/furqan90/feedback-api:1.2.0`.

### Removed

- `ci/vm-deploy.sh` and `ci/Jenkinsfile.vm`: a single VM deploys with `ci/deploy.sh` and `OBS_LAYOUT=vm` (1.1.0). A VM
  still on them moves as 1.1.0 describes.

### Fixed

- `ci/deploy.sh` applies a changed subnet (a folder's `compose.override.yml` pinning the stack's network). Compose
  skipped it while the stopped one-shot `*-init` containers held the network, and its own rebuild drops the
  containers' service names, so they can't find each other. The deploy now stops the stack and starts it again
  (volumes kept) when the pinned subnet differs from the network's. Any other network change stops the deploy
  instead of being skipped.

## 1.1.0 — 2026-12-07

The single-VM layout in `ci/deploy.sh`. SDK 0.7.0, unchanged; feedback-api unchanged, published as
`ghcr.io/furqan90/feedback-api:1.1.0`.

### Added

- **The single-VM layout in `ci/deploy.sh`:** `OBS_LAYOUT=vm` adds `docker-compose.vm.yml` (memory caps, only LangFuse
  and Grafana published, the Collector, LangFuse and feedback-api on a network shared with the applications). New
  settings: `OBS_LAYOUT`, `LANGFUSE_PORT`, `GRAFANA_PORT`, `TELEMETRY_NETWORK`, and `GRAFANA_PUBLIC_URL` (any layout).
  With `vm`, `LANGFUSE_PUBLIC_URL` and `GRAFANA_PUBLIC_URL` are required. The deploy makes the shared network if it's
  missing, and checks that LangFuse, the Collector and feedback-api answer on it.
- A stack first deployed by `ci/vm-deploy.sh` is taken over with its volumes: the deploy says so, and keeps them.

### Changed

- `scripts/gen-vm-env.sh` writes only the `.env`, and prints the lines for the folder's `settings.env`.
- `docker-compose.vm.yml` no longer fixes feedback-api's `DEPLOY_ENV`: it's the setting, as in any layout.

### Moving a VM from `ci/vm-deploy.sh`

- Make its folder: `settings.env` with `OBS_DIR` and `OBS_PROJECT` as the VM has them (`/opt/observability`, `obs`
  by default), `OBS_LAYOUT=vm`, `OBS_PROFILE=linux`, and these lines **moved out of the `.env`:** `LANGFUSE_PUBLIC_URL`,
  `GRAFANA_PUBLIC_URL`, `LANGFUSE_PORT`, `GRAFANA_PORT`, `TELEMETRY_NETWORK`.
- **Remove from the `.env`:** `DATABASE_URL`, `CLICKHOUSE_URL`, `CLICKHOUSE_MIGRATION_URL`, `REDIS_HOST`, `REDIS_PORT`,
  `LANGFUSE_S3_EVENT_UPLOAD_ENDPOINT`.
- Run it with `CHECK_ONLY=1` first: it names any line still in the wrong place, and changes nothing.

## 1.0.0 — 2026-12-04

The first release, under the MIT licence. SDK 0.7.0.

### The stack

- **LangFuse 3.178** with Postgres, ClickHouse, Redis and S3 (MinIO); **Prometheus**, **Loki** and **Grafana 13**;
  the **OpenTelemetry Collector 0.153** in front of them. Every image has a version.
- **Projects:** the Collector routes each trace to a LangFuse project by its `tl.project` attribute
  (`otel/projects.yaml`); unknown projects land in the default one.
- **Logs:** applications' logs go through the Collector into Loki, kept 30 days by default.
- **Redaction:** one rule set (keys, tokens, JSON Web Tokens, passwords, emails), applied in the SDK and again in the
  Collector. A deployment can add rules in `redaction.extra.json`; it can't remove or rename one, and each rule's
  examples are checked when the configuration is generated.
- **Traces survive a LangFuse outage:** the Collector queues them on disk and sends them when LangFuse is back.
- **Dashboards:** *Agent Ops* (rate, errors, latency and cost per project, beside host, container and database
  metrics, and the logs' errors). A deployment adds its own in `dashboards/`.
- **Alarms** in Grafana: traces or logs dropped, and ClickHouse unable to store traces. A contact point (email,
  Teams) is the deployment's to add.

### feedback-api

- Judgements on any trace: checked against the project's own schema, stored in Postgres, sent to LangFuse as scores,
  and retried while LangFuse is away. Sending one again replaces it; a withdrawn one is deleted.
- Every judgement writes a `feedback.received` log line under the judged trace, with sizes and codes, never texts.
- One key per project (`FEEDBACK_KEY_<SLUG>`), two at once while rotating.
- Published as `ghcr.io/furqan90/feedback-api:1.0.0`.

### Deploying

- `ci/deploy.sh` deploys a **folder** of settings (`settings.env`, `projects.yaml`, optional overrides, dashboards
  and redaction rules) with a checkout of a release. Secrets stay in the `.env` and the projects env file.
- `ci/settings.schema` lists every setting. The deploy refuses an unknown, missing or malformed setting, a secret in
  `settings.env`, a wrong Grafana password, and a project name that would start an empty stack, all before changing
  anything. `CHECK_ONLY=1` runs only the checks.
- Each deploy backs up Postgres first (`BACKUP_DIR`, the last `BACKUP_KEEP`), restarts the services whose
  configuration files changed, and waits until every service is healthy.
- Settings: retention (`LOKI_RETENTION_DAYS`, `PROMETHEUS_RETENTION_DAYS`), feedback-api's address
  (`FEEDBACK_BIND`), and outside Postgres, ClickHouse, Redis and S3 (`POSTGRES_HOST`, `CLICKHOUSE_HOST`,
  `REDIS_HOST`, `S3_ENDPOINT` and their ports). The bundled services are the default.
- `docker-compose.vm.yml` and `ci/vm-deploy.sh`: the stack on a single VM, applications joining it over a
  `telemetry` network.

### SDK 0.7.0

- `get_tracer()`, `@trace_agent`, `@trace_tool`, `record_usage()`: traces and cost metrics through the Collector.
- `setup(name, app=...)`: the service's logging (console, JSON-lines files, the Collector), redacted, with the trace
  id on every line; with a FastAPI app, one `http.request` line per request and the turn's `traceparent` as a
  response header. DEBUG can be switched on for a while without a restart.
- `score_trace()`, `delete_score()`, `send_feedback()`: scores and feedback on a trace.
- `trace_context()`, `trace_attributes()`: carry a trace across services and set per-request users.
- **A caller that isn't trusted can't choose the trace.** Its `traceparent`, `tracestate` and `baggage` are dropped,
  also with FastAPI 0.165 or later, whose own telemetry `setup(app=...)` switches off.
- Python 3.10 or later. Optional extras `openai`, `anthropic` and `langchain` trace those clients.

### Upgrading a stack deployed before 1.0.0

- Remove from the `.env`: `DATABASE_URL`, `CLICKHOUSE_URL`, `CLICKHOUSE_MIGRATION_URL`, `REDIS_HOST`, `REDIS_PORT`,
  `LANGFUSE_S3_EVENT_UPLOAD_ENDPOINT`. The compose file builds them from the address settings; the deploy refuses
  them in the `.env`.
- Move every `FEEDBACK_KEY_<SLUG>` from the `.env` to the projects env file.
- Keep `OBS_PROJECT` at the stack's current Compose project name: a new name means new, empty volumes, and the
  deploy refuses it while the old stack runs.
- feedback-api is pulled, no longer built. To run a checkout's own code, build it in the folder's
  `compose.override.yml` (`services/feedback-api/README.md`).
