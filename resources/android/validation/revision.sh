#!/bin/bash
# Check out the revision that a build of androidValidation validates, in a complete and clean clone of the branch, and
# print its SHA. NATIVE_ANDROID_GIT_REF names it, or is empty for the newest commit of the branch.
set -euo pipefail
branch="${NATIVE_ANDROID_BRANCH:?NATIVE_ANDROID_BRANCH is required}"
ref="${NATIVE_ANDROID_GIT_REF:-}"
tip=$(git rev-parse --verify "refs/remotes/origin/${branch}^{commit}")
if [[ "$(git rev-parse --is-shallow-repository)" != false ]]; then
    echo 'The clone must not be shallow.' >&2
    exit 1
fi
if [[ -n "$ref" ]] && { [[ ! "$ref" =~ ^[0-9a-f]{40}$ ]] || ! git merge-base --is-ancestor "$ref" "$tip"; }; then
    echo "GIT_REF must be the full SHA of a commit on ${branch}." >&2
    exit 1
fi
commit="${ref:-$tip}"
git checkout --quiet --detach "$commit"
if [[ -n "$(git status --porcelain=v1)" ]]; then
    echo 'The source checkout is dirty before the build.' >&2
    exit 1
fi
echo "$commit"
