#!/usr/bin/env bash
# Publish the feedback-api image of one release tag. Run anywhere with git and Docker, logged in to the registry
# (ci/Jenkinsfile.release logs in per build):
#
#   bash ci/release-image.sh v1.0.0              # a release
#   bash ci/release-image.sh v1.0.0-rc.1         # a try: published as 1.0.0-rc.1, which no compose file names
#   DRY_RUN=1 bash ci/release-image.sh v1.0.0    # only the checks
#
# It builds the tag as it is on GitHub, never a working tree, so what's published is exactly the tag. It refuses:
#   - a tag that isn't v<major>.<minor>.<patch>, with an optional -<pre-release>;
#   - a tag whose docker-compose.yml doesn't name this version's image (the release commit raises it);
#   - a version already published: a published image never changes. Tag a new version instead.
# PLATFORM_REPO   optional: where to clone from. Default: the platform's GitHub repo
set -euo pipefail

die() { echo "ERROR: $*" >&2; exit 1; }

TAG=${1:-}
[[ $TAG =~ ^v([0-9]+\.[0-9]+\.[0-9]+)(-[0-9A-Za-z.]+)?$ ]] || die "the tag must look like v1.2.0 or v1.2.0-rc.1, got: '$TAG'"
VERSION=${TAG#v}
BASE=${BASH_REMATCH[1]}
REPO=${PLATFORM_REPO:-https://github.com/furqan90/agentic-observability-platform.git}

SRC=$(mktemp -d)
trap 'rm -rf "$SRC"' EXIT
git -c advice.detachedHead=false clone -q --depth 1 --branch "$TAG" "$REPO" "$SRC" || die "can't clone $TAG from $REPO"
REVISION=$(git -C "$SRC" rev-parse HEAD)

# The image line of the feedback-api service, up to the next service.
REF=$(sed -n '/^  feedback-api:/,/^  [a-z]/s/^    image: *//p' "$SRC/docker-compose/docker-compose.yml" | tr -d '\r"'"'")
[ -n "$REF" ] || die "$TAG: docker-compose.yml has no image for feedback-api"
IMAGE=${REF%:*}
[ "${REF##*:}" = "$BASE" ] \
    || die "$TAG: docker-compose.yml names $REF, not $IMAGE:$BASE. Raise it in the release commit, then tag that."
echo "$TAG ($(git -C "$SRC" log -1 --format='%h %s')) -> $IMAGE:$VERSION"
[ "${DRY_RUN:-0}" = 1 ] && { echo "dry run: nothing built or pushed"; exit 0; }

if docker manifest inspect "$IMAGE:$VERSION" >/dev/null 2>&1; then
    die "$IMAGE:$VERSION is already published, and a published image never changes. Tag a new version."
fi

echo "== Build"
docker build -q --pull -f "$SRC/services/feedback-api/Dockerfile" \
    --label org.opencontainers.image.title=feedback-api \
    --label "org.opencontainers.image.source=${REPO%.git}" \
    --label "org.opencontainers.image.version=$VERSION" \
    --label "org.opencontainers.image.revision=$REVISION" \
    -t "$IMAGE:$VERSION" "$SRC"

echo "== Push"
# A stalled upload fails after 30 minutes and is tried again.
for attempt in 1 2 3; do
    timeout 1800 docker push -q "$IMAGE:$VERSION" && break
    [ "$attempt" = 3 ] && die "push failed three times"
    echo "push attempt $attempt failed; trying again" >&2
    sleep 10
done
echo "published $(docker inspect --format '{{index .RepoDigests 0}}' "$IMAGE:$VERSION")"

# Without a login, as a customer pulls it. A new package is private until made public by hand, once.
if DOCKER_CONFIG=$(mktemp -d) docker manifest inspect "$IMAGE:$VERSION" >/dev/null 2>&1; then
    echo "anyone can pull it"
else
    echo "NOTE: it can't be pulled without a login: make the package public (GitHub > Packages > feedback-api > Package settings)"
fi
