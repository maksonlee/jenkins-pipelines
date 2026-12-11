#!/bin/bash
set -euo pipefail

expected_commit=${1:?Expected source commit is required}
actual_commit=$(git rev-parse HEAD)
if [[ "$actual_commit" != "$expected_commit" ]]; then
    echo "Expected source commit $expected_commit, checked out $actual_commit" >&2
    exit 1
fi
echo "Source commit: $actual_commit"
git --version
python3 --version
node --version
node -p '"Playwright " + require("playwright/package.json").version'
CHROME_EXECUTABLE=$(node -p 'require("playwright").chromium.executablePath()')
export CHROME_EXECUTABLE
"$CHROME_EXECUTABLE" --version

result=0
python3 -m unittest discover -s tests || result=1

export PORTAL_TEST_URL=http://127.0.0.1:8080
python3 scripts/preview.py >/reports/preview.log 2>&1 &
preview_pid=$!
stop_preview() {
    kill "$preview_pid" 2>/dev/null || true
    wait "$preview_pid" 2>/dev/null || true
}
trap stop_preview EXIT
python3 - "$PORTAL_TEST_URL" <<'PY'
import sys
from time import monotonic, sleep
from urllib.error import URLError
from urllib.request import urlopen

deadline = monotonic() + 10
while True:
    try:
        with urlopen(sys.argv[1], timeout=1) as response:
            if response.status != 200:
                sys.exit(f"Preview returned HTTP {response.status}")
        break
    except (URLError, TimeoutError) as error:
        if monotonic() >= deadline:
            sys.exit(f"Preview did not become ready: {error}")
        sleep(0.2)
PY

node --test tests/browser.test.cjs || result=1
exit "$result"
