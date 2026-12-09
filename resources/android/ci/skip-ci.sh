#!/bin/bash
# Decide whether a GitHub push to a job with honorSkipCi is skipped: exit 0 to skip it, 1 to build it.
#
# NATIVE_ANDROID_PREVIOUS_COMMIT is the commit that the job's latest earlier build checked out. The push is skipped
# only when every commit after that one, up to HEAD, says [skip ci] or [ci skip], so code pushed under a
# documentation commit is still built. When that commit is unknown, is HEAD, or is not an ancestor of HEAD (the
# branch was rewritten), only HEAD's message counts.
set -euo pipefail
previous="${NATIVE_ANDROID_PREVIOUS_COMMIT:-}"
head=$(git rev-parse --verify 'HEAD^{commit}')
commits=("$head")
if [[ "$previous" =~ ^[0-9a-f]{40}$ && "$previous" != "$head" ]] && git merge-base --is-ancestor "$previous" "$head" 2>/dev/null; then
    mapfile -t commits < <(git rev-list "$previous..$head")
fi
for commit in "${commits[@]}"; do
    message=$(git log -1 --format=%B "$commit")
    if [[ "$message" != *'[skip ci]'* && "$message" != *'[ci skip]'* ]]; then
        echo "Building: $(git log -1 --format='%h %s' "$commit") does not say [skip ci]"
        exit 1
    fi
done
echo "Skipping: all ${#commits[@]} pushed commit(s) say [skip ci]"
