#!/usr/bin/env bash
# Deploy one implementation of the platform. Run from the root of a platform checkout (the version to deploy):
#
#   IMPL_DIR=../deployments/pc-dev ENV_FILE=/secrets/.env PROJECTS_ENV_FILE=/secrets/projects.env bash ci/deploy.sh
#
# The platform is this checkout; what differs per implementation is in IMPL_DIR, and secrets are in neither:
#   settings.env           required: where and how to deploy; also Compose variables; no secrets
#   projects.yaml          required: the projects (replaces otel/projects.yaml)
#   compose.override.yml   optional: a last Compose file on top
#   dashboards/*.json      optional: extra Grafana dashboards
#   redaction.extra.json   optional: log redaction rules after the platform's (scripts/gen-collector-config.py)
# ENV_FILE                 required: the stack's .env (.env.example)
# PROJECTS_ENV_FILE        the other projects' credentials (otel/langfuse-projects.env); needed if there are any
# DOCKER_HOST              optional: another machine's Docker. Default: this one
# CHECK_ONLY=1             stop after the checks, before anything is changed
#
# ci/settings.schema lists every name these files may hold: its file, whether it's required, its default.
#
# Nothing running is touched before "Backup", and nothing is replaced before "Copy".
set -euo pipefail
export MSYS_NO_PATHCONV=1   # Git Bash on Windows would rewrite the Docker host's paths

CLI_IMAGE=docker:29.10.1-cli
ALPINE=alpine:3.20
CURL=curlimages/curl:8.10.1
PYTHON=python:3.12-slim
step() { echo; echo "== $*"; }
die() { echo "STOPPED: $*" >&2; exit 1; }

: "${IMPL_DIR:?IMPL_DIR is not set: the implementation folder}"
: "${ENV_FILE:?ENV_FILE is not set: the .env of the stack}"
for f in "$IMPL_DIR/settings.env" "$IMPL_DIR/projects.yaml" "$ENV_FILE"; do [ -f "$f" ] || die "$f not found"; done
[ -z "${PROJECTS_ENV_FILE:-}" ] || [ -f "$PROJECTS_ENV_FILE" ] || die "PROJECTS_ENV_FILE not found"

# A name's value in a file: the last one wins, as in Compose. Quotes and a Windows line ending are dropped.
from() { { grep "^$2=" "$1" || true; } | tail -1 | cut -d= -f2- | tr -d '\r' | sed -E "s/^\"(.*)\"\$/\\1/; s/^'(.*)'\$/\\1/"; }
secret() { local v; v=$(from "$ENV_FILE" "$1"); [ -n "$v" ] || [ -z "${PROJECTS_ENV_FILE:-}" ] || v=$(from "$PROJECTS_ENV_FILE" "$1"); printf '%s' "$v"; }
# An env file for the settings check: the values of the schema's names that aren't secrets, and "x" for any other
# value that isn't empty. No secret goes into the check's container.
masked() {
    awk 'NR == FNR { if ($0 !~ /^#/ && NF >= 5 && $5 != "secret") keep[$1] = 1; next }
         /^[A-Za-z_][A-Za-z0-9_]*=/ {
             n = substr($0, 1, index($0, "=") - 1); v = substr($0, index($0, "=") + 1); sub(/\r$/, "", v)
             if (keep[n]) print n "=" v
             else { t = v; gsub(/^[ \t"\047]+|[ \t"\047]+$/, "", t); print n "=" (t == "" ? "" : "x") } }' ci/settings.schema "$1"
}
COMMIT=$(git rev-parse --short=12 HEAD 2>/dev/null || echo unknown)

STAGE=$(mktemp -d); trap 'rm -rf "$STAGE"' EXIT
umask 077

step "Platform $COMMIT (${PLATFORM_VERSION:-no version given}) with $(basename "$IMPL_DIR")"
os=$(docker version --format '{{.Server.Os}}')
echo "${DOCKER_HOST:-local docker}: $os, Docker $(docker version --format '{{.Server.Version}}')"
[ "$os" = linux ] || die "the target's Docker runs $os containers; the stack needs a Linux engine"

step "Settings (ci/settings.schema)"
mkdir "$STAGE/chk"
cp ci/settings.schema scripts/check-settings.py "$IMPL_DIR/settings.env" "$STAGE/chk/"
masked "$ENV_FILE" > "$STAGE/chk/env"
args="--schema settings.schema --settings settings.env --env env"
if [ -n "${PROJECTS_ENV_FILE:-}" ]; then masked "$PROJECTS_ENV_FILE" > "$STAGE/chk/projects"; args="$args --projects projects"; fi
if [ -f "$IMPL_DIR/compose.override.yml" ]; then cp "$IMPL_DIR/compose.override.yml" "$STAGE/chk/override.yml"; args="$args --override override.yml"; fi
# It answers with the settings, defaults filled in.
resolved=$(tar -C "$STAGE/chk" -cf - . | docker run --rm -i "$PYTHON" sh -c "mkdir /w && tar -xf - -C /w && cd /w && python check-settings.py $args") \
    || die "fix the settings above"
rm -rf "$STAGE/chk"
setting() { printf '%s\n' "$resolved" | { grep "^$1=" || true; } | cut -d= -f2-; }
OBS_DIR=$(setting OBS_DIR); OBS_PROJECT=$(setting OBS_PROJECT); BACKUP_DIR=$(setting BACKUP_DIR)
BACKUP_KEEP=$(setting BACKUP_KEEP); OBS_PROFILE=$(setting OBS_PROFILE)
OBS_LAYOUT=$(setting OBS_LAYOUT); TELEMETRY_NETWORK=$(setting TELEMETRY_NETWORK)
NET=${OBS_PROJECT}_default
echo "ok: project $OBS_PROJECT in $OBS_DIR, layout $OBS_LAYOUT"

# OBS_PROJECT names the volumes. A stack that changes it would start empty next to the old one, which still holds
# the ports, and "up" would fail half way, with the empty volumes made. A rename copies the volumes first.
step "The stack in $OBS_DIR"
others=$(docker ps --filter "label=com.docker.compose.project.working_dir=$OBS_DIR/docker-compose" \
    --format '{{.Label "com.docker.compose.project"}}' | sort -u | { grep -vxF "$OBS_PROJECT" || true; })
[ -z "$others" ] || die "project '$(echo $others)' runs from $OBS_DIR, and OBS_PROJECT is '$OBS_PROJECT'. To rename it, stop it and copy its volumes to ${OBS_PROJECT}_* first"
# The parent is mounted: mounting a folder that doesn't exist yet would make it, and the checks change nothing.
deployed=$(docker run --rm -v "$(dirname "$OBS_DIR"):/p:ro" "$ALPINE" sh -c "tail -1 '/p/$(basename "$OBS_DIR")/.deployed' 2>/dev/null || true")
if [ -n "$deployed" ] && ! docker volume inspect "${OBS_PROJECT}_postgres_data" >/dev/null 2>&1; then
    die "$OBS_DIR was deployed before ($deployed), but project '$OBS_PROJECT' has no volumes: it would start empty. Copy the old project's volumes to ${OBS_PROJECT}_* first; for a deliberate fresh start, delete $OBS_DIR/.deployed"
fi
if [ -n "$deployed" ]; then echo "ok: last deployed $deployed; ${OBS_PROJECT}'s volumes are there"
elif docker volume inspect "${OBS_PROJECT}_postgres_data" >/dev/null 2>&1; then
    echo "ok: first deploy with this script; ${OBS_PROJECT}'s volumes are there and are kept"
else echo "ok: first install"; fi

step "Bundle"
BUNDLE="docker-compose otel clickhouse prometheus grafana loki scripts sdk services"
mkdir "$STAGE/b"
tar -cf - docker-compose otel/otel-collector-config.tmpl.yaml clickhouse prometheus grafana loki \
          scripts/send_test_trace.py scripts/send_test_log.py scripts/gen-collector-config.py \
          sdk/python/agentic_observability_sdk services .dockerignore | tar -xf - -C "$STAGE/b"
find "$STAGE/b" -name __pycache__ -type d -prune -exec rm -rf {} +
cp "$IMPL_DIR/projects.yaml" "$STAGE/b/otel/projects.yaml"
# Checked with the projects below: the generator refuses a rule that removes, clashes or fails its own examples.
[ ! -f "$IMPL_DIR/redaction.extra.json" ] || cp "$IMPL_DIR/redaction.extra.json" "$STAGE/b/otel/redaction.extra.json"
FILES="-f docker-compose/docker-compose.yml"
[ "$OBS_LAYOUT" != vm ] || FILES="$FILES -f docker-compose/docker-compose.vm.yml"
if [ -f "$IMPL_DIR/compose.override.yml" ]; then
    cp "$IMPL_DIR/compose.override.yml" "$STAGE/b/docker-compose/implementation.yml"
    FILES="$FILES -f docker-compose/implementation.yml"
fi
for d in "$IMPL_DIR"/dashboards/*.json; do
    [ -e "$d" ] || continue
    [ ! -e "$STAGE/b/grafana/dashboards/$(basename "$d")" ] || die "dashboards/$(basename "$d") has the name of a platform dashboard"
    cp "$d" "$STAGE/b/grafana/dashboards/"
done
cp "$IMPL_DIR/settings.env" "$STAGE/b/settings.env"
# The Collector's config comes from this implementation's projects. Generated in a container: the machine that
# deploys may have no Python. It answers with the config and the credentials the projects need.
tar -C "$STAGE/b" -cf - otel scripts sdk services | docker run --rm -i "$PYTHON" sh -c '
    mkdir /w && tar -xf - -C /w && cd /w \
    && pip install -q --root-user-action=ignore --disable-pip-version-check pyyaml >&2 \
    && python scripts/gen-collector-config.py >&2 && python scripts/gen-collector-config.py --list-env > otel/needed.txt \
    && tar -cf - otel/otel-collector-config.yaml otel/needed.txt' > "$STAGE/gen.tar" \
    || die "the Collector config can't be made from projects.yaml and redaction.extra.json (above)"
tar -xf "$STAGE/gen.tar" -C "$STAGE/b"
auths=$(awk '{print $1}' "$STAGE/b/otel/needed.txt"); rm "$STAGE/b/otel/needed.txt"
[ -n "$auths" ] || die "the registry lists no credentials"

step "The projects' credentials (names only)"
missing=0
for k in $auths; do
    [ -n "$(secret "$k")" ] || { echo "missing: $k" >&2; missing=1; }
done
[ "$missing" = 0 ] || die "add them to the .env (other projects': the projects env file)"
echo "all there: $(echo $auths | wc -w) project(s)"

step "Compose and Collector configs"
{ cp "$ENV_FILE" "$STAGE/b/.env"; [ -z "${PROJECTS_ENV_FILE:-}" ] || cp "$PROJECTS_ENV_FILE" "$STAGE/b/otel/langfuse-projects.env"; }
ENVS="--env-file .env --env-file settings.env"
PROFILE=${OBS_PROFILE:+--profile $OBS_PROFILE}
tar -C "$STAGE/b" -cf - . | docker run --rm -i "$CLI_IMAGE" sh -c "
    mkdir /w && tar -xf - -C /w && cd /w && docker compose -p $OBS_PROJECT $FILES $ENVS $PROFILE config -q"
dummies=""; for k in $auths; do dummies="$dummies -e $k=x"; done
collector=$(sed -nE 's/^ *image: *(otel\/opentelemetry-collector-contrib:[^ ]+).*/\1/p' docker-compose/docker-compose.yml)
OTEL_CFG=$(cat "$STAGE/b/otel/otel-collector-config.yaml") docker run --rm -e OTEL_CFG $dummies \
    --tmpfs /var/lib/otelcol/queue:mode=1777 "$collector" validate --config=env:OTEL_CFG
echo "ok"

running() { docker ps -q --filter "label=com.docker.compose.project=$OBS_PROJECT" --filter "label=com.docker.compose.service=$1" | head -1; }
# Asks LangFuse itself. The start-up keys (LANGFUSE_INIT_*) only count on a first install, so comparing with them
# would refuse a stack whose keys were made later in the UI.
check_auths() {
    local k code bad=0
    for k in $auths; do
        code=$(AUTH=$(secret "$k") docker run --rm --network "$NET" -e AUTH --entrypoint sh "$CURL" -c \
            'curl -s -m 10 -o /dev/null -w "%{http_code}" -H "Authorization: Basic $AUTH" http://langfuse-web:3000/api/public/projects' || true)
        echo "$k: LangFuse says $code"
        [ "$code" = 200 ] || bad=1
    done
    return $bad
}
# GRAFANA_ADMIN_PASSWORD also counts only on a first install, so the running Grafana may have another one.
# Only a refusal (401) stops the deploy: a Grafana that is broken may be what it is meant to repair.
check_grafana() {
    local code
    code=$(GRAFANA_PASSWORD=$(secret GRAFANA_ADMIN_PASSWORD) docker run --rm --network "$NET" -e GRAFANA_PASSWORD --entrypoint sh "$CURL" -c \
        'curl -s -m 10 -o /dev/null -w "%{http_code}" -u "admin:$GRAFANA_PASSWORD" http://grafana:3000/api/org' || true)
    echo "GRAFANA_ADMIN_PASSWORD: Grafana says $code"
    [ "$code" != 401 ]
}
if [ -n "$(running langfuse-web)" ]; then
    step "LangFuse accepts every project's credentials"
    check_auths || die "LangFuse refused a credential: that project's traces would be lost"
fi
if [ -n "${SMOKE_GRAFANA---grafana}" ] && [ -n "$(running grafana)" ]; then
    step "Grafana accepts the admin password"
    check_grafana || die "Grafana refused it: put the password you log in with in the .env, or reset Grafana's"
fi
[ "${CHECK_ONLY:-0}" != 1 ] || { echo; echo "Checks passed; nothing was changed (CHECK_ONLY=1)."; exit 0; }

step "Backup (Postgres)"
pg=$(running postgres)
if [ -n "$pg" ]; then
    name="$OBS_PROJECT-postgres-$(date -u +%Y%m%dT%H%M%SZ).sql.gz"
    docker exec "$pg" sh -c 'pg_dumpall -U "$POSTGRES_USER"' \
        | docker run --rm -i -v "$BACKUP_DIR:/backup" "$ALPINE" sh -c "
            set -e; umask 077; gzip > /backup/$name.part
            gunzip -c /backup/$name.part | tail -5 | grep -q 'cluster dump complete' || { rm /backup/$name.part; echo 'incomplete dump' >&2; exit 1; }
            mv /backup/$name.part /backup/$name
            ls -1 /backup/$OBS_PROJECT-postgres-*.sql.gz | sort -r | tail -n +$((BACKUP_KEEP + 1)) | xargs -r rm --
            ls -lh /backup/$name | awk '{print \$5, \$9}'"
elif docker volume inspect "${OBS_PROJECT}_postgres_data" >/dev/null 2>&1; then
    die "the Postgres volume exists but Postgres isn't running, so it can't be backed up: start it first"
else
    echo "first install: nothing to back up"
fi

answers() {   # <name> <url> [network]: within 5 minutes
    local i
    for i in $(seq 1 60); do
        docker run --rm --network "${3:-$NET}" "$CURL" -fsS -m 5 -o /dev/null "$2" 2>/dev/null && { echo "$1: ok"; return 0; }
        sleep 5
    done
    die "$1 didn't answer within 5 minutes"
}
config_services="otel-collector feedback-api prometheus loki grafana clickhouse"
ids() { local s; for s in $config_services; do echo "$s $(running "$s")"; done; }
before=$(ids)

step "Copy to $OBS_DIR"
# In place, never 'rm -rf' first: running containers have these folders mounted, and would be left with the
# deleted ones. Nor is a file replaced: a container that mounts a single file keeps the old one, and on Docker Desktop
# loses it altogether (it reads as missing, so a service that reloads its config drops it; seen 2026-12-07). A file
# that changed is written into the existing one; one that didn't is left alone. Files no longer in the bundle go.
(cd "$STAGE/b" && find $BUNDLE -type f | sort) > "$STAGE/files.txt"
cp "$STAGE/files.txt" "$STAGE/b/.files"
tar -C "$STAGE/b" -cf - . | docker run --rm -i -e BUNDLE="$BUNDLE" -v "$OBS_DIR:/obs" "$ALPINE" sh -c '
    set -e; mkdir /tmp/new; tar -xf - -C /tmp/new; cd /tmp/new
    find . -type f | sed "s|^\./||" | sort > /tmp/all
    while read -r f; do
        if [ ! -e "/obs/$f" ]; then mkdir -p "$(dirname "/obs/$f")"; cp "$f" "/obs/$f"; echo "$f" >> /tmp/written
        elif ! cmp -s "$f" "/obs/$f"; then cat "$f" > "/obs/$f"; echo "$f" >> /tmp/written; fi
    done < /tmp/all
    echo "written: $(cat /tmp/written 2>/dev/null | wc -l) of $(wc -l < /tmp/all) files; the rest unchanged"
    cd /obs
    find $BUNDLE -type f | sort | grep -vxFf .files | while read -r f; do echo "removed $f"; rm -- "$f"; done
    find $BUNDLE -type d -exec chmod 755 {} +; find $BUNDLE settings.env -type f -exec chmod 644 {} +
    chmod 600 .env; [ ! -f otel/langfuse-projects.env ] || chmod 600 otel/langfuse-projects.env'
echo "ok"

compose() {
    docker run --rm -v /var/run/docker.sock:/var/run/docker.sock -v "$OBS_DIR:$OBS_DIR" -w "$OBS_DIR" "$CLI_IMAGE" \
        docker compose -p "$OBS_PROJECT" $FILES $ENVS $PROFILE "$@"
}

if [ "$OBS_LAYOUT" = vm ]; then
    step "Network $TELEMETRY_NETWORK (shared with the applications)"
    docker network inspect "$TELEMETRY_NETWORK" >/dev/null 2>&1 && echo "exists" || docker network create "$TELEMETRY_NETWORK"
fi

step "Pull and build"
compose pull -q --ignore-buildable
# Only what the folder's compose.override.yml builds from source (pc-dev: feedback-api); otherwise nothing.
compose build -q

step "Up"
# A changed subnet (compose.override.yml) needs the stack's network made again. Compose's own way, in "up", drops
# the containers' service names from it, so they can no longer find each other (seen 2026-12-07). Stopping the stack
# and starting it again keeps them: "down" keeps the volumes.
want=$(compose config | sed -n 's/^[ -]*subnet: *//p' | tr -d "\"'" | sort | xargs)
have=$(docker network inspect -f '{{range .IPAM.Config}}{{.Subnet}} {{end}}' "$NET" 2>/dev/null | xargs || true)
if [ -n "$want" ] && [ -n "$have" ] && [ "$want" != "$have" ]; then
    echo "network $NET: $have -> $want; the stack stops and starts again (volumes kept)"
    compose down
fi
compose run --rm minio-init
# One-shot *-init services are left out: "up --wait" counts a listed one-shot's exit as a failure.
services=$(compose config --services | grep -v -- '-init$' | tr '\n' ' ')
compose up -d --wait --wait-timeout 600 $services 2>&1 | tee "$STAGE/up.txt"
# Any other network change: Compose skips it with only a warning. Stop rather than run on the old network.
! grep -q 'not recreated' "$STAGE/up.txt" || die "Compose didn't apply a network change (above): stop the stack, then deploy"

step "Restart services whose config files changed"
# Compose recreates a container when its definition changes, not when a mounted file does. One that was just created
# already has the new files. LangFuse first: it migrates ClickHouse when it starts, and a restart in the middle leaves
# the database "dirty", which it can't recover from by itself (seen 2026-12-03).
answers LangFuse http://langfuse-web:3000/api/public/health
now=$(ids)
dirhash() { (cd "$STAGE/b" && find "$@" -type f -print0 | sort -z | xargs -0 sha256sum | sha256sum | cut -c1-64); }
new_hashes=$(printf '%s %s\n' \
    otel-collector "$(dirhash otel/otel-collector-config.yaml)" \
    feedback-api   "$(dirhash otel/projects.yaml)" \
    prometheus     "$(dirhash prometheus)" \
    loki           "$(dirhash loki)" \
    grafana        "$(dirhash grafana)" \
    clickhouse     "$(dirhash clickhouse)")
old_hashes=$(docker run --rm -v "$OBS_DIR:/obs:ro" "$ALPINE" sh -c 'cat /obs/.config-hashes 2>/dev/null || true')
changed=""
while read -r svc h; do
    if printf '%s\n' "$old_hashes" | grep -qx "$svc $h"; then continue; fi
    id=$(printf '%s\n' "$now" | grep "^$svc ")
    # The same container as before the copy: it still has the old file.
    if [ "$id" != "$svc " ] && printf '%s\n' "$before" | grep -qxF "$id"; then changed="$changed $svc"; fi
done <<EOF
$new_hashes
EOF
if [ -n "$changed" ]; then
    echo "restarting:$changed"
    compose restart $changed
    compose up -d --wait --wait-timeout 300 $changed
else
    echo "none changed"
fi
printf '%s\n' "$new_hashes" | docker run --rm -i -v "$OBS_DIR:/obs" "$ALPINE" sh -c 'cat > /obs/.config-hashes'

step "Smoke: services"
answers LangFuse http://langfuse-web:3000/api/public/health
answers Loki http://loki:3100/ready
answers Grafana http://grafana:3000/api/health
answers feedback-api http://feedback-api:8000/health
if [ "$OBS_LAYOUT" = vm ]; then
    # What the applications reach. The Collector has no health page: any HTTP answer will do.
    answers "LangFuse on $TELEMETRY_NETWORK" http://langfuse-web:3000/api/public/health "$TELEMETRY_NETWORK"
    answers "feedback-api on $TELEMETRY_NETWORK" http://feedback-api:8000/health "$TELEMETRY_NETWORK"
    code=$(docker run --rm --network "$TELEMETRY_NETWORK" "$CURL" -s -m 5 -o /dev/null -w "%{http_code}" \
        http://otel-collector:4318/v1/traces || true)
    [ "$code" != 000 ] || die "the Collector doesn't answer on $TELEMETRY_NETWORK"
    echo "Collector on $TELEMETRY_NETWORK: ok ($code)"
fi
check_auths || die "LangFuse refused a credential"

step "Smoke: a trace through the Collector into LangFuse"
default_auth=$(secret LANGFUSE_OTEL_AUTH | base64 -d)
LANGFUSE_PUBLIC_KEY=${default_auth%%:*} LANGFUSE_SECRET_KEY=${default_auth#*:} \
docker run --rm --network "$NET" -v "$OBS_DIR:/w:ro" -e LANGFUSE_PUBLIC_KEY -e LANGFUSE_SECRET_KEY \
    -e LANGFUSE_HOST=http://langfuse-web:3000 -e OTEL_EXPORTER_OTLP_ENDPOINT=http://otel-collector:4318 \
    -e PROMETHEUS_URL=http://prometheus:9090 -e DEPLOY_ENV=deploy-smoke -e OTEL_SERVICE_NAME=deploy-smoke \
    "$PYTHON" sh -c 'pip install -q --root-user-action=ignore --disable-pip-version-check \
        "langfuse>=4.2.0,<5" "opentelemetry-sdk>=1.25" "opentelemetry-exporter-otlp>=1.25" \
        && cd /w && python scripts/send_test_trace.py' > "$STAGE/trace.txt" 2>&1 || trace_rc=$?
grep -v '^\s*\.\.\.' "$STAGE/trace.txt" || true
[ "${trace_rc:-0}" = 0 ] || die "the test trace failed"
trace_id=$(grep -m1 -oE 'id +: [0-9a-f]{32}' "$STAGE/trace.txt" | grep -oE '[0-9a-f]{32}' || true)

step "Smoke: a log line through the Collector into Loki, redacted"
GRAFANA_PASSWORD=$(secret GRAFANA_ADMIN_PASSWORD) \
docker run --rm --network "$NET" -v "$OBS_DIR:/w:ro" -e GRAFANA_PASSWORD \
    -e LOKI_URL=http://loki:3100 -e OTEL_EXPORTER_OTLP_ENDPOINT=http://otel-collector:4318 \
    -e GRAFANA_URL=http://grafana:3000 -e DEPLOY_ENV=deploy-smoke -e TRACE_ID="$trace_id" \
    "$PYTHON" python /w/scripts/send_test_log.py --to collector --checks ${SMOKE_GRAFANA---grafana}

echo "${PLATFORM_VERSION:-unversioned} $COMMIT $(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    | docker run --rm -i -v "$OBS_DIR:/obs" "$ALPINE" sh -c 'cat > /obs/.deployed; tail -1 /obs/.deployed'
echo "Deployed."
