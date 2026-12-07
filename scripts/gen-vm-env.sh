#!/usr/bin/env bash
# Generate a VM's .env for the observability stack, and print the lines its folder's settings.env needs.
#
#   bash scripts/gen-vm-env.sh --admin-email you@company.com --host <address people open the UIs at> \
#       --org-id <id> --org-name <name> --project <slug> [--out .env.vm]
#
# Every secret is fresh, and none is printed. Upload the file to Jenkins as the Secret file credential
# "observability-vm-env", then keep it somewhere safe (it holds the LangFuse admin password and the project keys
# the applications need) or delete it: Jenkins holds the copy that deploys. The printed settings (addresses, ports,
# the shared network; no secrets) go into the folder's settings.env, with OBS_LAYOUT=vm.
#
# What it guarantees (each one a V1 finding):
#   - LANGFUSE_OTEL_AUTH = base64("<public key>:<secret key>") of the bootstrap project, so the Collector's
#     exports authenticate against a fresh LangFuse (this PC's .env doesn't match its own keys);
#   - hex secrets only: URL-safe, since the MinIO keys go into minio-init's MC_HOST_local URL;
#   - no spaces in any value, so the file is also safe to source from a shell.
set -euo pipefail

OUT=.env.vm
EMAIL=
HOST=
ORG_ID=
ORG_NAME=
PROJECT=
TEST=0
while [ $# -gt 0 ]; do
    case "$1" in
        --admin-email) EMAIL="$2"; shift 2 ;;
        --out)         OUT="$2"; shift 2 ;;
        --host)        HOST="$2"; shift 2 ;;
        --org-id)      ORG_ID="$2"; shift 2 ;;
        --org-name)    ORG_NAME="$2"; shift 2 ;;
        --project)     PROJECT="$2"; shift 2 ;;
        # Local test of the overlay on this PC: other ports and network, so the PC's own stack is untouched.
        --test)        TEST=1; shift ;;
        -h|--help)     sed -n '2,15p' "$0"; exit 0 ;;
        *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
done
[ -n "$EMAIL" ] || { echo "--admin-email is required (the LangFuse admin's sign-in)" >&2; exit 2; }
case "$PROJECT" in *[!a-z0-9-]*|'') echo "--project is required: lowercase letters, digits and '-'" >&2; exit 2; esac
case "$ORG_ID" in *[!a-z0-9-]*|'') echo "--org-id is required: lowercase letters, digits and '-'" >&2; exit 2; esac
case "$ORG_NAME" in *" "*|'') echo "--org-name is required, without spaces" >&2; exit 2; esac
[ "$TEST" = 1 ] || case "$HOST" in *[!A-Za-z0-9.-]*|'') echo "--host is required: a host name or address" >&2; exit 2; esac
[ -e "$OUT" ] && { echo "$OUT exists; not overwriting (move it away first)" >&2; exit 1; }
command -v openssl >/dev/null || { echo "openssl is needed" >&2; exit 1; }

hex() { openssl rand -hex "$1"; }

PUB="pk-lf-$(hex 16)"
SEC="sk-lf-$(hex 24)"
PG_PW=$(hex 24)
CH_PW=$(hex 24)
S3_ID=$(hex 10)
S3_SECRET=$(hex 24)

if [ "$TEST" = 1 ]; then
    LF_URL=http://localhost:13000; GF_URL=http://localhost:13001; LF_PORT=13000; GF_PORT=13001; NET=telemetry-test
else
    LF_URL=http://$HOST:3000; GF_URL=http://$HOST:3001; LF_PORT=3000; GF_PORT=3001; NET=telemetry
fi

umask 077
cat > "$OUT" <<EOF
# VM observability stack. Generated $(date -u +%Y-%m-%dT%H:%M:%SZ) by scripts/gen-vm-env.sh. Secret: never commit.

# LangFuse
NEXTAUTH_URL=$LF_URL
NEXTAUTH_SECRET=$(hex 32)
SALT=$(hex 32)
ENCRYPTION_KEY=$(hex 32)
LANGFUSE_INIT_ORG_ID=$ORG_ID
LANGFUSE_INIT_ORG_NAME=$ORG_NAME
LANGFUSE_INIT_PROJECT_ID=$PROJECT
LANGFUSE_INIT_PROJECT_NAME=$PROJECT
LANGFUSE_INIT_PROJECT_PUBLIC_KEY=$PUB
LANGFUSE_INIT_PROJECT_SECRET_KEY=$SEC
LANGFUSE_INIT_USER_EMAIL=$EMAIL
LANGFUSE_INIT_USER_NAME=admin
LANGFUSE_INIT_USER_PASSWORD=$(hex 12)

# Postgres
POSTGRES_USER=langfuse
POSTGRES_PASSWORD=$PG_PW
POSTGRES_DB=langfuse
# The addresses (Postgres, ClickHouse, Redis, S3) are built by the compose file: bundled services by default.

# ClickHouse
CLICKHOUSE_USER=clickhouse
CLICKHOUSE_PASSWORD=$CH_PW

# MinIO (S3 event upload)
LANGFUSE_S3_EVENT_UPLOAD_BUCKET=langfuse
LANGFUSE_S3_EVENT_UPLOAD_ACCESS_KEY_ID=$S3_ID
LANGFUSE_S3_EVENT_UPLOAD_SECRET_ACCESS_KEY=$S3_SECRET
LANGFUSE_S3_EVENT_UPLOAD_REGION=us-east-1
LANGFUSE_S3_EVENT_UPLOAD_FORCE_PATH_STYLE=true

# Collector -> LangFuse: derived from the bootstrap project's keys above
LANGFUSE_OTEL_AUTH=$(printf '%s:%s' "$PUB" "$SEC" | base64 | tr -d '\n')

# Grafana (user: admin)
GRAFANA_ADMIN_PASSWORD=$(hex 12)
EOF

echo "Wrote $OUT (mode 600). LangFuse admin: $EMAIL; project: $PROJECT. Secrets are in the file, not shown here."
[ "$TEST" = 1 ] || echo "Next: upload it to Jenkins as the Secret file credential 'observability-vm-env'."
echo
echo "For the folder's settings.env (no secrets):"
printf '%s\n' "OBS_LAYOUT=vm" "LANGFUSE_PUBLIC_URL=$LF_URL" "GRAFANA_PUBLIC_URL=$GF_URL" \
    "LANGFUSE_PORT=$LF_PORT" "GRAFANA_PORT=$GF_PORT" "TELEMETRY_NETWORK=$NET"
