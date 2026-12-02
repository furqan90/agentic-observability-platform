#!/usr/bin/env bash
# The tests in throwaway containers: a Postgres and the service's own image (build it first:
#   docker build -f services/feedback-api/Dockerfile -t feedback-api .   from the repo root).
set -euo pipefail
export MSYS_NO_PATHCONV=1
root=$(cd "$(dirname "$0")/../../.." && (pwd -W 2>/dev/null || pwd))
net=feedback-test-$$ pg=feedback-test-pg-$$
trap 'docker rm -fv $pg >/dev/null 2>&1; docker network rm $net >/dev/null 2>&1' EXIT
docker network create $net >/dev/null
docker run -d --name $pg --network $net -e POSTGRES_PASSWORD=test postgres:15 >/dev/null
until docker exec $pg pg_isready -h 127.0.0.1 -U postgres -q; do sleep 0.5; done
docker run --rm --network $net -u 0 -v "$root:/repo:ro" -w /tmp --entrypoint sh     -e PYTHONPATH=/repo/services/feedback-api:/repo/sdk/python -e PYTHONDONTWRITEBYTECODE=1     -e FEEDBACK_TEST_DSN="postgresql://postgres:test@$pg:5432/postgres" "${IMAGE:-feedback-api}"     -c "pip install -q --root-user-action=ignore pytest==8.4.2 httpx==0.28.1 && python -m pytest -q -p no:cacheprovider /repo/services/feedback-api/tests ${*:-}"
