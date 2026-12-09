#!/bin/bash
# Run the project's Python unittest suites in the pinned Python image. NATIVE_ANDROID_PYTHON_REQUIREMENTS holds one
# requirements file per line. NATIVE_ANDROID_PYTHON_SUITES holds one suite per line: a name, a tab, and the unittest
# arguments separated by spaces, for example "pipeline<TAB>discover -s pipeline -p test_*.py".
#
# The checkout is mounted read-only and the suites run from its root, as a named unprivileged user, in a virtual
# environment outside the checkout. Every suite runs; its output is kept in evidence/python/<name>.log, and the
# script fails when any suite fails. No signing material, cache or host directory other than the two mounts is
# visible to the container.
set -euo pipefail
image="${NATIVE_ANDROID_PYTHON_IMAGE:?NATIVE_ANDROID_PYTHON_IMAGE is required}"
: "${NATIVE_ANDROID_PYTHON_SUITES:?NATIVE_ANDROID_PYTHON_SUITES is required}"
export NATIVE_ANDROID_PYTHON_REQUIREMENTS="${NATIVE_ANDROID_PYTHON_REQUIREMENTS:-}"
if [[ ! -d source ]]; then
    echo 'Python tests need the checkout in source/' >&2
    exit 2
fi
mkdir -p evidence/python
docker pull "$image"
docker run --rm -i \
    --cpus=4 --memory=4g --memory-swap=4g \
    -e PYTHONDONTWRITEBYTECODE=1 \
    -e "CI_UID=$(id -u)" \
    -e "CI_GID=$(id -g)" \
    -e NATIVE_ANDROID_PYTHON_REQUIREMENTS \
    -e NATIVE_ANDROID_PYTHON_SUITES \
    -v "$PWD/source:/workspace:ro" \
    -v "$PWD/evidence/python:/evidence" \
    -w /workspace \
    "$image" bash -s <<'IN_CONTAINER'
set -euo pipefail
# Some suites ask for the name of the user they run as, and some of the tools they test refuse to run as root.
getent group "$CI_GID" >/dev/null || groupadd -g "$CI_GID" ci
getent passwd "$CI_UID" >/dev/null || useradd -m -u "$CI_UID" -g "$CI_GID" -s /bin/bash ci
exec runuser -u "$(getent passwd "$CI_UID" | cut -d: -f1)" -- bash -s <<'AS_USER'
set -euo pipefail
python -m venv /tmp/venv
install=(/tmp/venv/bin/python -m pip install --disable-pip-version-check --quiet)
requirements=0
while IFS= read -r file; do
    if [[ -n "$file" ]]; then
        install+=(-r "$file")
        requirements=$((requirements + 1))
    fi
done <<< "$NATIVE_ANDROID_PYTHON_REQUIREMENTS"
if (( requirements > 0 )); then
    "${install[@]}"
    /tmp/venv/bin/python -m pip check
fi
/tmp/venv/bin/python --version
failed=0
while IFS=$'\t' read -r name arguments; do
    if [[ -z "$name" ]]; then
        continue
    fi
    # read -a splits on spaces without expanding patterns such as test_*.py.
    read -r -a unittest_arguments <<< "$arguments"
    echo "== $name: python -m unittest $arguments"
    if /tmp/venv/bin/python -m unittest "${unittest_arguments[@]}" > "/evidence/$name.log" 2>&1; then
        tail -n 4 "/evidence/$name.log"
    else
        failed=1
        tail -n 80 "/evidence/$name.log"
        echo "Python suite $name failed" >&2
    fi
done <<< "$NATIVE_ANDROID_PYTHON_SUITES"
exit "$failed"
AS_USER
IN_CONTAINER
