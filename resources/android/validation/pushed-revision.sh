#!/bin/bash
# Check out the revision that a build of androidValidation stands for, in a complete and clean clone of the branch, and
# print its SHA. NATIVE_ANDROID_GIT_REF names it, or is empty for a build that a push has started.
#
# GitHub's push trigger does not hand over the pushed commit, and a build that waited for the executor finds the branch
# as it is by then. The pushed revision is the newest commit that was there when the build was started
# (NATIVE_ANDROID_STARTED_MILLIS, since 1970): one that came later has a build of its own. NATIVE_ANDROID_PREVIOUS_COMMIT
# is the revision of the build before this one. A choice that is not newer than it means that a clock is wrong, and the
# newest commit of all is taken rather than nothing new.
set -euo pipefail
branch="${NATIVE_ANDROID_BRANCH:?NATIVE_ANDROID_BRANCH is required}"
started="${NATIVE_ANDROID_STARTED_MILLIS:?NATIVE_ANDROID_STARTED_MILLIS is required}"
ref="${NATIVE_ANDROID_GIT_REF:-}"
previous="${NATIVE_ANDROID_PREVIOUS_COMMIT:-}"
remote="refs/remotes/origin/${branch}"
tip=$(git rev-parse --verify "${remote}^{commit}")
if [[ "$(git rev-parse --is-shallow-repository)" != false ]]; then
    echo 'The clone must not be shallow.' >&2
    exit 1
fi
if [[ -n "$ref" ]]; then
    if [[ ! "$ref" =~ ^[0-9a-f]{40}$ ]] || ! git merge-base --is-ancestor "$ref" "$tip"; then
        echo "GIT_REF must be the full SHA of a commit on ${branch}." >&2
        exit 1
    fi
    commit="$ref"
else
    if [[ ! "$started" =~ ^[0-9]+$ ]]; then
        echo 'The start of the build is unknown.' >&2
        exit 1
    fi
    commit=$(git rev-list --first-parent -1 --before="@$((started / 1000))" "$tip")
    if [[ -z "$commit" ]] || { [[ "$previous" =~ ^[0-9a-f]{40}$ ]] && git merge-base --is-ancestor "$commit" "$previous" 2>/dev/null; }; then
        commit="$tip"
    fi
fi
git checkout --quiet --detach "$commit"
if [[ -n "$(git status --porcelain=v1)" ]]; then
    echo 'The source checkout is dirty before the build.' >&2
    exit 1
fi
echo "$commit"
