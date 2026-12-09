#!/bin/bash
# Run a Flutter project's optional scripts/repository_checks.sh hook: its checks that need neither Flutter nor Gradle,
# such as Node and Python unit tests. The hook runs in REPOSITORY_CHECKS_IMAGE (the pinned Playwright image: Node,
# Python 3 and git) from the repository root, with the checkout mounted read-only, as a named user with the agent's
# uid and gid, without network. No cache, credential or other host directory is visible; /tmp in the container is
# writable. The script fails when the hook fails.
set -euo pipefail
image="${REPOSITORY_CHECKS_IMAGE:?REPOSITORY_CHECKS_IMAGE is required}"
if [[ ! -f source/scripts/repository_checks.sh ]]; then
    echo 'Repository checks need source/scripts/repository_checks.sh' >&2
    exit 2
fi
docker pull "$image"
# shellcheck disable=SC2086
docker run --rm -i \
    ${BUILD_CONTAINER_RESOURCE_ARGS:-} \
    --network none \
    -e CI=true \
    -e PYTHONDONTWRITEBYTECODE=1 \
    -e "CI_UID=$(id -u)" \
    -e "CI_GID=$(id -g)" \
    -v "$PWD/source:/workspace:ro" \
    -w /workspace \
    "$image" bash -s <<'IN_CONTAINER'
set -euo pipefail
# Some tests ask for the name of the user they run as, and git needs one.
getent group "$CI_GID" >/dev/null || groupadd -g "$CI_GID" ci
getent passwd "$CI_UID" >/dev/null || useradd -m -u "$CI_UID" -g "$CI_GID" -s /bin/bash ci
user="$(getent passwd "$CI_UID" | cut -d: -f1)"
home="$(getent passwd "$CI_UID" | cut -d: -f6)"
echo "Node $(node --version), $(python3 --version), $(git --version)"
exec runuser -u "$user" -- env HOME="$home" bash scripts/repository_checks.sh
IN_CONTAINER
