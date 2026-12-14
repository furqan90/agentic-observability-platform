# Agentic Observability Platform

Observability for agentic AI applications, wherever they run. Applications send OpenTelemetry to one stack:

- **LangFuse** for traces, LLM cost and tokens, evaluations and scores;
- **Grafana** for metrics (Prometheus), logs (Loki) and alarms, beside the infrastructure the agents run on;
- **feedback-api** for judgements on any trace (a person's vote, an evaluator, a business outcome), kept in
  Postgres and sent to LangFuse as scores.

It runs on Docker Compose, deployed from a folder of settings (`ci/deploy.sh`). Releases are listed in
[`CHANGELOG.md`](CHANGELOG.md). A visual overview is in [`observability-architecture.html`](observability-architecture.html).

## How it fits together

```
Applications ──OTLP──► OTel Collector ─┬─ traces  ─► LangFuse v3 ─► Postgres / ClickHouse / Redis / S3 (MinIO)
 (SDK, or any       (redaction,        ├─ metrics ─► Prometheus ─┐
  OTel client)       routing by        └─ logs    ─► Loki ───────┴─► Grafana (dashboards, alarms)
                     project)
Applications ──HTTP──► feedback-api ─► Postgres, and LangFuse scores (retried while LangFuse is away)
```

- **Projects:** traces go to a LangFuse project by their `tl.project` attribute (`otel/projects.yaml`,
  [`docs/MULTI-PROJECT.md`](docs/MULTI-PROJECT.md)).
- **Redaction:** keys, tokens, passwords and emails are removed from logs in the application (SDK) and again in the
  Collector, with one shared rule set. Since 1.3.0 the Collector applies the same rules to every project's traces
  (input, output, metadata, error messages), with no opt-out. A deployment can add rules (`redaction.extra.json`),
  never remove one. Rules recognise shapes: a name is never caught.
- **No telemetry lost to a short outage:** the Collector keeps traces on disk while LangFuse is away.

| Service | Address (default) | |
|---|---|---|
| LangFuse | http://localhost:3000 | traces, cost, scores |
| Grafana | http://localhost:3001 | the *Agent Ops* dashboard, a deployment's own dashboards; alarms |
| OTLP intake | localhost:4317 (gRPC), 4318 (HTTP) | where applications send telemetry |
| feedback-api | 127.0.0.1:8030 | [`services/feedback-api/README.md`](services/feedback-api/README.md) |
| Prometheus | 127.0.0.1:9090 | |

## Try it on one machine

```bash
./scripts/gen-secrets.sh      # generate secrets, paste them into .env   (Windows: .\scripts\gen-secrets.ps1)
./scripts/setup.sh            # copies .env.example to .env if absent, starts the stack
./scripts/health-check.sh
```

The first start creates a LangFuse organisation, project and keys from the `LANGFUSE_INIT_*` values
(`.env.example`), so applications can send traces at once. More commands: [`COMMANDS.md`](COMMANDS.md).

## Deploy it

Each deployment is a folder, kept in its own repository, beside a checkout of a release tag:

| In the folder | |
|---|---|
| `settings.env` | required: where and how to deploy (`OBS_DIR`, `OBS_PROJECT`, `BACKUP_DIR`, ports, retention, outside databases; `OBS_LAYOUT=vm` for one VM shared with its applications). No secrets |
| `projects.yaml` | required: the LangFuse projects traces are routed to |
| `compose.override.yml` | optional: a last Compose file on top |
| `dashboards/*.json` | optional: the deployment's own Grafana dashboards |
| `redaction.extra.json` | optional: redaction rules after the platform's, on logs and (since 1.3.0) traces |

```bash
git clone --branch v1.3.0 https://github.com/furqan90/agentic-observability-platform.git platform
cd platform
IMPL_DIR=../my-deployment ENV_FILE=/secrets/.env PROJECTS_ENV_FILE=/secrets/projects.env CHECK_ONLY=1 bash ci/deploy.sh
```

[`ci/settings.schema`](ci/settings.schema) lists every setting: its file, whether it's required, its default and
its kind. The deploy checks all of them, and Grafana's password, before changing anything; `CHECK_ONLY=1` stops
there. A real deploy backs up Postgres first, then copies the configuration, pulls the release's images and waits
until every service is healthy. Secrets stay in the `.env` and the projects env file, never in the folder.

## Instrument an application

```bash
pip install "agentic-observability-sdk @ git+https://github.com/furqan90/agentic-observability-platform.git@v1.3.0#subdirectory=sdk/python"
```

```python
from agentic_observability_sdk import get_tracer, record_usage, setup, trace_agent

get_tracer()                        # once at startup
setup("my-agent", app=app)          # logging, and one request line per call (app: a FastAPI app, or omit)

@trace_agent(name="my-agent", tags=["demo"])
def run(question: str) -> str:
    ...
    record_usage("my-agent", "gpt-4o", 1200, 350, 0.018)
    return answer
```

Applications import the SDK, never `langfuse` directly: it is the one place a backend change would touch.
Guide: [`sdk/python/AGENT-ONBOARDING.md`](sdk/python/AGENT-ONBOARDING.md); the contract every language SDK keeps:
[`sdk/CONTRACT.md`](sdk/CONTRACT.md). Any OpenTelemetry client can send telemetry as well.

## Layout

```
docker-compose/   the stack; docker-compose.vm.yml for a single VM; a local override with debug ports
ci/               deploy.sh, settings.schema, release-image.sh, Jenkins jobs
otel/             Collector config, generated from projects.yaml and a template (routing, redaction)
loki/ prometheus/ grafana/ clickhouse/   their configuration; Grafana's dashboards and alarms
services/         feedback-api
sdk/              the Python SDK and the contract for other languages
scripts/          setup, secrets, health checks, config generators, test senders
nginx/            a reverse proxy model for applications outside the machine (TLS, tokens)
```

## Versions

A release is a tag `vX.Y.Z` of this repository. Its compose file names a version for every image (Postgres and
Redis by major version), feedback-api included (`ghcr.io/furqan90/feedback-api:X.Y.Z`, published by
`ci/release-image.sh`). The SDK has its own version
(`sdk/python/pyproject.toml`); install it from the release tag you deploy.

Questions and problems: GitHub issues on this repository. Licence: [MIT](LICENSE).
