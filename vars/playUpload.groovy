// The one Google Play upload path of flutterRelease, androidRelease and android/veil-android/release. Call it only
// after the manual approval input: it is the only place those jobs read the Play service account.
//
// It writes the Play tools from resources/play into .ci/play, refuses a version code that is not above every bundle
// already uploaded (play_version_preflight.py) and then, in one edit, uploads the single AAB matching aabGlob, sets
// the track release with the release notes and status, and commits (play_upload.py).
//   aabGlob, packageName, versionName, versionCode, track, releaseStatus, expectedSha256   required
//   rolloutFraction    only with releaseStatus inProgress
//   releaseNotesDir    build .play-release-notes.json from <dir>/<language>/<track>.txt or default.txt; without it
//                      the caller has already written that file
//   metadataRoot       a src/main/play directory whose store listing goes into the same edit; empty sends none
//   verifyInternalDraft   check initial app state in the upload edit and read back the Internal draft
//   verifyInternalUpdate, previousInternalVersionCode, previousInternalAabSha256   guarded existing Internal release update
//   updateInternalDescriptions, previousInternalListingSha256   allow approved description changes during a guarded update
//   listingDraft, planSha256, metadataRoot, packageName   listing operation for the specified existing Internal release
// Every value is passed explicitly: a job's first build has no parameter environment variables.

def call(Map cfg) {
    if (cfg.listingDraft) {
        if (!cfg.packageName || !cfg.metadataRoot || !(cfg.planSha256 ==~ /^[0-9a-f]{64}$/) ||
            !(cfg.listingDraft.operation in ['validate', 'submit', 'save-default', 'submit-default'])) {
            error 'playUpload: listing requires a package, metadata directory, approved plan checksum and explicit operation'
        }
        withEnv([
            "PLAY_PACKAGE_NAME=${cfg.packageName}",
            "PLAY_DRAFT_VERSION_CODE=${cfg.listingDraft.versionCode}",
            "PLAY_DRAFT_AAB_SHA256=${cfg.listingDraft.sha256}",
            "PLAY_LISTING_INTERNAL_STATUS=${cfg.listingDraft.status}",
            "PLAY_LISTING_OPERATION=${cfg.listingDraft.operation}",
            "PLAY_METADATA_ROOT=${cfg.metadataRoot}",
            "PLAY_LISTING_PLAN_SHA256=${cfg.planSha256}"
        ]) {
            withPlayService {
                sh libraryResource('play/play-draft-listing.sh')
            }
        }
        return
    }
    ['aabGlob', 'packageName', 'versionName', 'versionCode', 'track', 'releaseStatus', 'expectedSha256'].each { name ->
        if (!cfg[name]) {
            error "playUpload: '${name}' is required"
        }
    }
    if (cfg.verifyInternalUpdate == true &&
            (!(cfg.previousInternalVersionCode ==~ /^[1-9][0-9]{0,9}$/) ||
             !(cfg.previousInternalAabSha256 ==~ /^[a-f0-9]{64}$/))) {
        error 'playUpload: verified Internal update requires a prior approved version code and AAB SHA-256'
    }
    if (cfg.updateInternalDescriptions == true && (cfg.verifyInternalUpdate != true ||
            !(cfg.previousInternalListingSha256 ==~ /^[a-f0-9]{64}$/))) {
        error 'playUpload: Internal description updates require a verified previous listing SHA-256'
    }
    ['play_api.py', 'play_version_preflight.py', 'play_upload.py', 'release_notes.py'].each { name ->
        writeFile file: ".ci/play/${name}", text: libraryResource("play/${name}")
    }
    withEnv([
        "PLAY_TOOLS=${pwd()}/.ci/play",
        "PLAY_AAB_GLOB=${cfg.aabGlob}",
        "PLAY_PACKAGE_NAME=${cfg.packageName}",
        "PLAY_VERSION_NAME=${cfg.versionName}",
        "PLAY_VERSION_CODE=${cfg.versionCode}",
        "PLAY_TRACK=${cfg.track}",
        "PLAY_RELEASE_STATUS=${cfg.releaseStatus}",
        "PLAY_ROLLOUT_FRACTION=${cfg.rolloutFraction ?: ''}",
        "EXPECTED_AAB_SHA256=${cfg.expectedSha256}",
        "RELEASE_NOTES_DIR=${cfg.releaseNotesDir ?: ''}",
        "PLAY_METADATA_ROOT=${cfg.metadataRoot ?: ''}",
        'PLAY_VERIFY_INTERNAL_DRAFT=' + (cfg.verifyInternalDraft == true ? 'true' : 'false'),
        'PLAY_VERIFY_INITIAL_LISTING=' + (cfg.verifyInitialListing == true ? 'true' : 'false'),
        'PLAY_VERIFY_INTERNAL_UPDATE=' + (cfg.verifyInternalUpdate == true ? 'true' : 'false'),
        'PLAY_UPDATE_INTERNAL_DESCRIPTIONS=' + (cfg.updateInternalDescriptions == true ? 'true' : 'false'),
        "PLAY_PREVIOUS_INTERNAL_VERSION_CODE=${cfg.previousInternalVersionCode ?: ''}",
        "PLAY_PREVIOUS_INTERNAL_AAB_SHA256=${cfg.previousInternalAabSha256 ?: ''}",
        "PLAY_PREVIOUS_INTERNAL_LISTING_SHA256=${cfg.previousInternalListingSha256 ?: ''}"
    ]) {
        if (cfg.releaseNotesDir) {
            sh '''#!/bin/bash
set -euo pipefail
python3 -I "$PLAY_TOOLS/release_notes.py" "$RELEASE_NOTES_DIR" "$PLAY_TRACK" > .play-release-notes.json
'''
        }
        withPlayService {
            if (cfg.verifyInternalDraft != true) {
                sh libraryResource('play/play-preflight.sh')
            }
            sh libraryResource('play/play-upload.sh')
        }
    }
}

def withPlayService(Closure body) {
    withVault([vaultSecrets: [[
        path: 'secret/jenkins/mobile/shared/play-service',
        engineVersion: 2,
        secretValues: [[envVar: 'PLAY_SERVICE_JSON_B64', vaultKey: 'json_b64']]
    ]]]) {
        body()
    }
}

def loadDataSafetyTools() {
    ['play_api.py', 'play_data_safety.py'].each { name ->
        writeFile file: ".ci/play/${name}", text: libraryResource("play/${name}")
    }
}

def prepareDataSafety(Map cfg) {
    loadDataSafetyTools()
    return withEnv(["PLAY_DATA_SAFETY_PATH=${cfg.path}", "PLAY_PRIVACY_POLICY_URL=${cfg.privacyPolicyUrl}"]) {
        sh(returnStdout: true, script: '''#!/bin/bash
set -euo pipefail
python3 .ci/play/play_data_safety.py check "$PLAY_DATA_SAFETY_PATH" "$PLAY_PRIVACY_POLICY_URL"
''').trim()
    }
}

def saveDataSafety(Map cfg) {
    if (!(cfg.sha256 ==~ /^[0-9a-f]{64}$/)) {
        error 'playUpload: Data safety requires the approved CSV SHA-256'
    }
    loadDataSafetyTools()
    withEnv([
        "PLAY_DATA_SAFETY_PATH=${cfg.path}",
        "PLAY_PRIVACY_POLICY_URL=${cfg.privacyPolicyUrl}",
        "PLAY_PACKAGE_NAME=${cfg.packageName}",
        "PLAY_DATA_SAFETY_SHA256=${cfg.sha256}"
    ]) {
        withPlayService {
            sh '''#!/bin/bash
set -euo pipefail
: "${PLAY_SERVICE_JSON_B64:?ERROR: PLAY_SERVICE_JSON_B64 is empty or unset}"
printf %s "$PLAY_SERVICE_JSON_B64" | sed 's/^data:[^,]*,//' | tr -d '\r\n ' | base64 -d | \\
    python3 .ci/play/play_data_safety.py save "$PLAY_DATA_SAFETY_PATH" "$PLAY_PRIVACY_POLICY_URL" \\
        "$PLAY_PACKAGE_NAME" "$PLAY_DATA_SAFETY_SHA256"
'''
        }
    }
}
