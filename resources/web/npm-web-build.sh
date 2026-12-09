#!/bin/bash
# Test and build the static site of the Node project in ./source, for staticSiteDeploy(npmScripts: [...]): `npm ci`
# with network access, then the project's npm scripts in order in a container without it. The scripts must leave the
# checkout clean apart from ignored files; the result is source/NPM_OUTPUT.
#   NODE_IMAGE, NPM_SCRIPTS (space-separated), NPM_OUTPUT, BUILD_CONTAINER_RESOURCE_ARGS   set by the step
set -euo pipefail
: "${NODE_IMAGE:?}" "${NPM_SCRIPTS:?}" "${NPM_OUTPUT:?}" "${WORKSPACE:?}"

test -z "$(git -C source status --porcelain)"
test ! -e "source/$NPM_OUTPUT"
# shellcheck disable=SC2206
run=(docker run --rm --init ${BUILD_CONTAINER_RESOURCE_ARGS:-} --user "$(id -u):$(id -g)"
     --mount "type=bind,src=$WORKSPACE/source,dst=/app" --workdir /app
     --env HOME=/tmp --env CI=true --env npm_config_cache=/tmp/npm --env NPM_SCRIPTS)

# Dependencies: the only step with network access.
"${run[@]}" "$NODE_IMAGE" bash -euo pipefail -c '
  echo "Node $(node --version), npm $(npm --version)"
  npm ci --no-audit --no-fund
'
"${run[@]}" --network none "$NODE_IMAGE" bash -euo pipefail -c '
  for script in $NPM_SCRIPTS; do
    echo "== npm run $script"
    npm run "$script"
  done
'

test -z "$(git -C source status --porcelain)"
test -d "source/$NPM_OUTPUT" && test ! -L "source/$NPM_OUTPUT"
