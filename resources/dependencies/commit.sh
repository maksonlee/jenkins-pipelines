#!/bin/bash
# Commit the files upgrade.py changed, from the repository root, after the build and tests passed. The tracked
# changes must be exactly the files in $DEPENDENCY_REPORT_DIR/changed-files.txt: anything else (a build step that
# rewrote a tracked file, for example) stops the commit. The commit uses the Jenkins identity and the message upgrade.py
# wrote. Pushing is the caller's step.
set -euo pipefail
report_dir="${DEPENDENCY_REPORT_DIR:?DEPENDENCY_REPORT_DIR is required}"

expected=$(sort -u "$report_dir/changed-files.txt")
actual=$(git diff --name-only HEAD | sort -u)
if [[ -z "$expected" ]]; then
    echo 'No changed files to commit.' >&2
    exit 3
fi
if [[ "$expected" != "$actual" ]]; then
    echo 'The tracked changes differ from the files the upgrade changed; nothing is committed.' >&2
    diff <(printf '%s\n' "$expected") <(printf '%s\n' "$actual") >&2 || true
    exit 4
fi

git diff HEAD > "$report_dir/upgrade.diff"
mapfile -t files <<< "$expected"
git add -- "${files[@]}"
git -c user.name='Jenkins' -c user.email='jenkins@jenkins.maksonlee.com' commit --quiet --file "$report_dir/commit-message.txt"
git log -1 --format='%H %s'
