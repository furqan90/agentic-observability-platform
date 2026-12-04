# Changelog

Each release is a tag `vX.Y.Z` of this repository; its feedback-api image is `ghcr.io/furqan90/feedback-api:X.Y.Z`.
The Python SDK has its own version, given with each release.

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
