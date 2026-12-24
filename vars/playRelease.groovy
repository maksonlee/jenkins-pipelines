// The rules that the Google Play release steps androidRelease and flutterRelease share: which tracks and statuses a
// release may take, what GIT_REF and PLAY_ROLLOUT_FRACTION may hold, the release notes check, and the wording of the
// approvals. Nothing here reads credentials or talks to Google Play; playUpload does that, after the approval.
// Every value is passed explicitly: a job's first build has no parameter environment variables.

// The Google Play tracks a project may offer.
def allowedTracks() {
    return ['internal', 'alpha', 'beta', 'production']
}

// The release statuses a release may take; inProgress is a staged rollout.
def allowedStatuses() {
    return ['completed', 'draft', 'inProgress']
}

def checkTracks(String step, List tracks) {
    tracks.each { track ->
        if (!(track in allowedTracks())) {
            error "${step}: unsupported track '${track}'"
        }
    }
}

def checkStatuses(String step, List statuses) {
    statuses.each { status ->
        if (!(status in allowedStatuses())) {
            error "${step}: unsupported release status '${status}'"
        }
    }
}

// GIT_REF is the release branch or a full commit SHA; resolve-commit.sh then requires the commit to be on the branch.
def gitRef(value, String branch) {
    def ref = value?.trim()
    if (!ref || (ref != branch && !(ref ==~ /^[0-9a-fA-F]{40}$/))) {
        error "GIT_REF must be ${branch} or a full 40-character commit SHA"
    }
    return ref
}

// The user fraction of a staged rollout: required for inProgress on a track, greater than 0 and less than 1, and
// refused with any other status or operation. Returns it, or '' for a release that is not a staged rollout.
//   track, status, fraction   the build's PLAY_TRACK, PLAY_RELEASE_STATUS and PLAY_ROLLOUT_FRACTION
//   tracks                    the project's release tracks; any other PLAY_TRACK is a metadata operation
def rolloutFraction(Map release) {
    def fraction = release.fraction?.trim() ?: ''
    def staged = release.track in release.tracks && release.status == 'inProgress'
    if (staged && !(fraction ==~ /^0?\.[0-9]*[1-9][0-9]*$/)) {
        error 'PLAY_ROLLOUT_FRACTION must be greater than 0 and less than 1 for inProgress'
    }
    if (!staged && fraction) {
        error 'PLAY_ROLLOUT_FRACTION is only used with PLAY_RELEASE_STATUS=inProgress on a track'
    }
    return fraction
}

// Checks the release notes of a track with the tool the upload uses (resources/play/release_notes.py: every language
// directory needs a non-empty <track>.txt or default.txt of at most 500 characters) and writes them to output as
// language to text. The tool runs from the workspace's temporary directory, so a checkout stays clean.
def releaseNotes(String notesDir, String track, String output) {
    def tool = "${pwd(tmp: true)}/play-tools/release_notes.py"
    writeFile file: tool, text: libraryResource('play/release_notes.py')
    withEnv(["RELEASE_NOTES_TOOL=${tool}", "RELEASE_NOTES_DIR=${notesDir}", "PLAY_TRACK=${track}",
             "RELEASE_NOTES_OUTPUT=${output}"]) {
        sh '''#!/bin/bash
set -euo pipefail
trap 'rm -f -- "$RELEASE_NOTES_TOOL"' EXIT
python3 -I "$RELEASE_NOTES_TOOL" "$RELEASE_NOTES_DIR" "$PLAY_TRACK" > "$RELEASE_NOTES_OUTPUT"
'''
    }
}

// The notes the upload approval shows: the en-US notes, or else the first language's, from a file releaseNotes wrote.
def approvalNotes(String notesJson) {
    def notes = ''
    withEnv(["RELEASE_NOTES_JSON=${notesJson}"]) {
        notes = sh(returnStdout: true, script: '''#!/bin/bash
set -euo pipefail
python3 -I -c 'import json, os; notes = json.load(open(os.environ["RELEASE_NOTES_JSON"], encoding="utf-8")); print(notes.get("en-US") or notes[sorted(notes)[0]])'
''').trim()
    }
    return notes
}

// Where an approved release goes, for its approval: "Google Play alpha as inProgress at 0.05".
def destination(String track, String status, fraction) {
    return "Google Play ${track} as ${status}" + (fraction ? " at ${fraction}" : '')
}

// The approval of the store-listing operation (playUpload.planStoreListing and playUpload.storeListing).
//   packageName, metadataRoot, commit, summary (playUpload.storeListingSummary), planSha256
def storeListingApproval(Map listing) {
    return "Replace the Google Play store listing of ${listing.packageName} with the one in ${listing.metadataRoot} " +
        "from ${listing.commit} (${listing.summary}), listing plan SHA-256 ${listing.planSha256}? Only the parts that " +
        'differ are written; other languages, other image types and every track stay as they are. The commit sends ' +
        'the changes for review, stops if changes are already in review, and can also send other queued app ' +
        'changes for review.'
}
