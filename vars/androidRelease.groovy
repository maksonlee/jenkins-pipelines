// Manual Google Play release for one native Android app, called from a project's thin Jenkinsfile:
//
//     androidRelease(repo: 'beepbeep', branch: 'master', packageName: 'com.maksonlee.beepbeep', ...)
//
// GIT_REF must be the release branch or a full commit SHA already contained in it. The job checks release notes,
// runs the configured verification tasks and builds the signed AAB, then verifies it on the agent (bundletool,
// manifest package and version, strict jarsigner) and records its signer certificate SHA-256. With
// verifyUploadCertificate the signer must also equal Vault certificate_sha256; otherwise Google Play checks the
// upload key at upload time, as before. Only with PUBLISH_TO_PLAY and after a manual input naming the exact commit,
// version, SHA-256, signer, track and status does it read the Play service account and upload that same verified
// AAB with the shared Play tools in resources/play (one edit: bundle, release notes and, when the project opts in,
// its store listing). inProgress with PLAY_ROLLOUT_FRACTION is a staged rollout. A project that publishes its store
// listing with releases, outside the guarded Internal modes, also offers PLAY_TRACK=store-listing: that store
// listing alone, from the selected commit, in its own reviewed edit. Gradle Play Publisher is not used. See
// docs/android.md.

def call(Map cfg) {
    def config = androidReleaseConfig(cfg)

    pipeline {
        agent none

        options {
            timestamps()
            disableConcurrentBuilds()
            skipDefaultCheckout()
            // Stage timeouts instead of one build timeout: the approval wait has its own limit so that a
            // forgotten input does not hold the only executor indefinitely.
            buildDiscarder(logRotator(numToKeepStr: '50', artifactNumToKeepStr: '20'))
        }

        parameters {
            string(name: 'GIT_REF', defaultValue: config.branch, trim: true,
                description: "${config.branch} or a full commit SHA already contained in origin/${config.branch}")
            booleanParam(name: 'PUBLISH_TO_PLAY', defaultValue: false,
                description: config.updateDraftListing || config.saveDefaultListing ?
                    'Apply the selected Play operation after manual approval' :
                    config.metadataOperations ?
                        'Upload the verified AAB, or apply the selected Play operation, after a manual approval' :
                        'Upload the verified AAB to Google Play after a manual approval')
            choice(name: 'PLAY_TRACK', choices: config.tracks + config.metadataOperations,
                description: config.metadataOperations ? 'Google Play track or project metadata operation' :
                    'Google Play API track ID')
            choice(name: 'PLAY_RELEASE_STATUS', choices: config.releaseStatuses,
                description: config.defaultListingStatuses ?
                    'New bundle release status. Default listing approval asks for the existing Internal release status.' :
                    'Google Play release status; inProgress is a staged rollout')
            string(name: 'PLAY_ROLLOUT_FRACTION', defaultValue: '', trim: true,
                description: 'Only for inProgress: the user fraction, greater than 0 and less than 1, for example 0.05')
        }

        stages {
            stage('Build and verify') {
                agent { label 'ssh-agent-with-docker' }
                stages {
                    stage('Resolve release') {
                        steps {
                            script {
                                def gitRef = params.GIT_REF?.trim()
                                if (!gitRef || (gitRef != config.branch && !(gitRef ==~ /^[0-9a-fA-F]{40}$/))) {
                                    error "GIT_REF must be ${config.branch} or a full 40-character commit SHA"
                                }
                                if (params.PLAY_TRACK == 'default-listing' && !(gitRef ==~ /^[0-9a-fA-F]{40}$/)) {
                                    error 'GIT_REF must be a full commit SHA for a default store listing save'
                                }
                                if (!(params.PLAY_TRACK in config.tracks + config.metadataOperations) ||
                                    !(params.PLAY_RELEASE_STATUS in config.releaseStatuses)) {
                                    error 'PLAY_TRACK or PLAY_RELEASE_STATUS is not offered for this project'
                                }
                                if (config.verifyInternalUpdate && params.PUBLISH_TO_PLAY && params.PLAY_TRACK in config.tracks &&
                                    params.PLAY_RELEASE_STATUS != 'completed') {
                                    error 'A verified Internal update requires PLAY_RELEASE_STATUS=completed'
                                }
                                def fraction = params.PLAY_ROLLOUT_FRACTION?.trim() ?: ''
                                def stagedRollout = params.PLAY_TRACK in config.tracks && params.PLAY_RELEASE_STATUS == 'inProgress'
                                if (stagedRollout && (!(fraction ==~ /^0?\.[0-9]+$/) || fraction.toBigDecimal() <= 0)) {
                                    error 'PLAY_ROLLOUT_FRACTION must be greater than 0 and less than 1 for inProgress'
                                }
                                if (!stagedRollout && fraction) {
                                    error 'PLAY_ROLLOUT_FRACTION is only used with PLAY_RELEASE_STATUS=inProgress on a track'
                                }
                                env.GIT_REF = gitRef
                            }
                        }
                    }

                    stage('Fetch code') {
                        steps {
                            deleteDir()
                            checkout(changelog: false, poll: false, scm: [
                                $class: 'GitSCM',
                                branches: [[name: env.GIT_REF]],
                                extensions: [],
                                userRemoteConfigs: [[
                                    credentialsId: 'vault-github-ssh',
                                    url: "git@github.com:maksonlee/${config.repo}.git"
                                ]]
                            ])
                            script {
                                withEnv([
                                    "RELEASE_BRANCH=${config.branch}",
                                    'RELEASE_FORBIDDEN_PATHS=' + config.forbiddenPaths.join('\n')
                                ]) {
                                    env.RELEASE_COMMIT = sh(returnStdout: true,
                                        script: libraryResource('android/release/resolve-commit.sh')).trim()
                                }
                                // Pass parameters explicitly: a job's first build has no parameter environment variables.
                                if (params.PLAY_TRACK in config.tracks) {
                                    withEnv(["RELEASE_NOTES_DIR=${config.module}/src/main/play/release-notes", "PLAY_TRACK=${params.PLAY_TRACK}"]) {
                                        sh libraryResource('android/release/check-release-notes.sh')
                                    }
                                }
                                currentBuild.description = "${config.repo} ${env.RELEASE_COMMIT.take(12)}"
                            }
                        }
                    }

                    stage('Test, lint, build & sign AAB') {
                        when { expression { params.PLAY_TRACK in config.tracks } }
                        options { timeout(time: config.buildTimeoutMinutes, unit: 'MINUTES') }
                        steps {
                            script {
                                gradleRelease(":${config.module}:bundleRelease", androidReleaseGradleConfig(config, [
                                    extraArgs: config.verifyTasks + (config.kotlinInProcess ?
                                        ['-Pkotlin.compiler.execution.strategy=in-process'] : [])
                                ]))
                            }
                        }
                    }

                    stage('Verify AAB') {
                        when { expression { params.PLAY_TRACK in config.tracks } }
                        options { timeout(time: 20, unit: 'MINUTES') }
                        steps {
                            script {
                                def bundle = androidBundle.verify(
                                    aab: config.aab,
                                    packageName: config.packageName,
                                    forbiddenEntry: config.forbiddenAabEntry,
                                    certificateVaultPath: config.verifyUploadCertificate ? config.keystoreVaultPath : null
                                )
                                env.RELEASE_VERSION_CODE = bundle.versionCode
                                env.RELEASE_VERSION_NAME = bundle.versionName
                                env.RELEASE_SIGNER_SHA256 = bundle.signerSha256
                                env.RELEASE_AAB_SHA256 = bundle.sha256
                                currentBuild.description = "${config.repo} ${env.RELEASE_VERSION_NAME} (${env.RELEASE_VERSION_CODE}) ${env.RELEASE_COMMIT.take(12)}"
                            }
                            stash name: 'android-release-aab', includes: config.evidence
                            script {
                                if ((config.verifyInitialListing || config.verifyInternalUpdate) && params.PUBLISH_TO_PLAY) {
                                    stash name: 'android-release-listing', includes: "${config.module}/src/main/play/**"
                                }
                            }
                            archiveArtifacts artifacts: config.evidence, fingerprint: true
                        }
                    }

                    stage('Verify Play listing metadata') {
                        when { expression { params.PLAY_TRACK in ['listing', 'default-listing'] } }
                        steps {
                            script {
                                def listingTool = params.PLAY_TRACK == 'default-listing' ?
                                    'play_default_listing.py' : 'play_draft_listing.py'
                                def playTools = ['play_api.py', 'play_upload.py', 'play_draft_listing.py', listingTool].unique()
                                playTools.each { name ->
                                    writeFile file: ".ci/play/${name}", text: libraryResource("play/${name}")
                                }
                                env.PLAY_LISTING_PLAN_SHA256 = withEnv([
                                    "PLAY_METADATA_ROOT=${config.module}/src/main/play",
                                    "PLAY_LISTING_TOOL=.ci/play/${listingTool}"
                                ]) {
                                    sh(returnStdout: true, script: '''#!/bin/bash
set -euo pipefail
python3 "$PLAY_LISTING_TOOL" plan "$PLAY_METADATA_ROOT" > .ci/play/listing-plan.json
sha256sum .ci/play/listing-plan.json | cut -d ' ' -f 1
''').trim()
                                }
                            }
                            archiveArtifacts artifacts: '.ci/play/listing-plan.json', fingerprint: true
                            stash name: 'android-draft-listing', includes: "${config.module}/src/main/play/**,.ci/play/**"
                        }
                    }

                    stage('Plan Play store listing') {
                        when { expression { params.PLAY_TRACK == 'store-listing' } }
                        steps {
                            script {
                                env.PLAY_LISTING_PLAN_SHA256 = playUpload.planStoreListing(
                                    metadataRoot: "${config.module}/src/main/play")
                                env.PLAY_LISTING_SUMMARY = playUpload.storeListingSummary()
                                echo "Store listing plan SHA-256 ${env.PLAY_LISTING_PLAN_SHA256}: ${env.PLAY_LISTING_SUMMARY}"
                            }
                            archiveArtifacts artifacts: '.ci/play/store-listing-plan.json', fingerprint: true
                            stash name: 'android-store-listing', includes: "${config.module}/src/main/play/**"
                        }
                    }

                    stage('Verify Play Data safety declaration') {
                        when { expression { params.PLAY_TRACK == 'data-safety' } }
                        steps {
                            script {
                                env.PLAY_DATA_SAFETY_SHA256 = playUpload.prepareDataSafety(
                                    path: config.dataSafetyPath, privacyPolicyUrl: config.privacyPolicyUrl)
                                stash name: 'android-data-safety', includes: config.dataSafetyPath
                                archiveArtifacts artifacts: config.dataSafetyPath, fingerprint: true
                            }
                        }
                    }
                }
            }

            stage('Approve Google Play upload') {
                when { expression { params.PUBLISH_TO_PLAY && params.PLAY_TRACK in config.tracks } }
                options { timeout(time: config.approvalTimeoutMinutes, unit: 'MINUTES') }
                steps {
                    script {
                        def approval = "Upload ${config.packageName} ${env.RELEASE_VERSION_NAME} (${env.RELEASE_VERSION_CODE}) " +
                            "from ${env.RELEASE_COMMIT}, AAB SHA-256 ${env.RELEASE_AAB_SHA256}, signed by certificate " +
                            "SHA-256 ${env.RELEASE_SIGNER_SHA256}" +
                            (config.verifyUploadCertificate ? ' (matches Vault certificate_sha256)' : '') + ', to Google Play ' +
                            "${params.PLAY_TRACK} as ${params.PLAY_RELEASE_STATUS}" +
                            (params.PLAY_RELEASE_STATUS == 'inProgress' ? " at ${params.PLAY_ROLLOUT_FRACTION?.trim()}" : '') +
                            (config.updateInternalDescriptions ? ', with the en-US and zh-TW short and full descriptions and phone screenshots from this commit?' :
                                config.verifyInternalUpdate ? ', with the phone screenshots from this commit?' :
                                config.publishListingsWithRelease ? ', together with the store listing from this commit?' : '?') +
                            (config.approvalNote ? " ${config.approvalNote}" : '')
                        if (config.verifyInternalUpdate) {
                            def approvalFields = [
                                string(name: 'PREVIOUS_INTERNAL_VERSION_CODE', trim: true,
                                    description: 'Version code in the verified previous Play release receipt'),
                                string(name: 'PREVIOUS_INTERNAL_AAB_SHA256', trim: true,
                                    description: 'AAB SHA-256 in the verified previous Play release receipt')
                            ]
                            if (config.updateInternalDescriptions) {
                                approvalFields.add(string(name: 'PREVIOUS_INTERNAL_LISTING_SHA256', trim: true,
                                    description: 'SHA-256 of the en-US and zh-TW title and descriptions from the verified predecessor commit'))
                            }
                            def previous = input id: 'ApproveInternalUpdate',
                                message: approval + ' Enter the approved identity of the existing Internal release. ' +
                                    'Play will reject the update if changes are already in review. ' +
                                    'An accepted edit can send other queued app changes for review.' +
                                    (config.updateInternalDescriptions ? ' Use the verified predecessor listing SHA-256 for both locales.' : ''),
                                parameters: approvalFields
                            def version = previous.PREVIOUS_INTERNAL_VERSION_CODE?.trim()
                            def sha = previous.PREVIOUS_INTERNAL_AAB_SHA256?.trim()?.toLowerCase()
                            if (!(version ==~ /^[1-9][0-9]{0,9}$/) || !(sha ==~ /^[a-f0-9]{64}$/) ||
                                version.toLong() >= env.RELEASE_VERSION_CODE.toLong()) {
                                error 'The approved previous Internal AAB identity must contain a lower version code and SHA-256'
                            }
                            env.PREVIOUS_INTERNAL_VERSION_CODE = version
                            env.PREVIOUS_INTERNAL_AAB_SHA256 = sha
                            if (config.updateInternalDescriptions) {
                                def listingSha = previous.PREVIOUS_INTERNAL_LISTING_SHA256?.trim()?.toLowerCase()
                                if (!(listingSha ==~ /^[a-f0-9]{64}$/)) {
                                    error 'The verified previous Internal listing SHA-256 is required'
                                }
                                env.PREVIOUS_INTERNAL_LISTING_SHA256 = listingSha
                            }
                        } else {
                            input message: approval
                        }
                    }
                }
            }

            stage('Publish to Google Play') {
                agent { label 'ssh-agent-with-docker' }
                when { beforeAgent true; expression { params.PUBLISH_TO_PLAY && params.PLAY_TRACK in config.tracks } }
                options { timeout(time: 30, unit: 'MINUTES') }
                steps {
                    script {
                        if (config.verifyInitialListing || config.verifyInternalUpdate) {
                            deleteDir()
                        }
                        unstash 'android-release-aab'
                        if (config.verifyInitialListing || config.verifyInternalUpdate) {
                            unstash 'android-release-listing'
                        }
                        withEnv(["RELEASE_AAB=${config.aab}", "PUBLICATION_DIR=${config.publicationDir}"]) {
                            sh libraryResource('android/release/stage-verified-aab.sh')
                        }
                        // The same upload as the Flutter releases: a version preflight, then one edit with the
                        // verified bundle, the release notes and, when the project opts in, its store listing.
                        def playRoot = "${config.module}/src/main/play"
                        playUpload(
                            aabGlob: "${config.publicationDir}/*.aab",
                            packageName: config.packageName,
                            versionName: env.RELEASE_VERSION_NAME,
                            versionCode: env.RELEASE_VERSION_CODE,
                            track: params.PLAY_TRACK,
                            releaseStatus: params.PLAY_RELEASE_STATUS,
                            rolloutFraction: params.PLAY_ROLLOUT_FRACTION?.trim() ?: '',
                            expectedSha256: env.RELEASE_AAB_SHA256,
                            releaseNotesDir: "${playRoot}/release-notes",
                            metadataRoot: config.publishListingsWithRelease ? playRoot : '',
                            verifyInternalDraft: config.verifyInternalDraft,
                            verifyInitialListing: config.verifyInitialListing,
                            verifyInternalUpdate: config.verifyInternalUpdate,
                            updateInternalDescriptions: config.updateInternalDescriptions,
                            previousInternalVersionCode: config.verifyInternalUpdate ? env.PREVIOUS_INTERNAL_VERSION_CODE : '',
                            previousInternalAabSha256: config.verifyInternalUpdate ? env.PREVIOUS_INTERNAL_AAB_SHA256 : '',
                            previousInternalListingSha256: config.updateInternalDescriptions ? env.PREVIOUS_INTERNAL_LISTING_SHA256 : ''
                        )
                    }
                }
            }

            stage('Identify existing Play release') {
                when { expression { params.PUBLISH_TO_PLAY && params.PLAY_TRACK == 'listing' } }
                options { timeout(time: config.approvalTimeoutMinutes, unit: 'MINUTES') }
                steps {
                    script {
                        def target = input(id: 'IdentifyRelease', message: "Identify the verified existing Internal release for ${config.packageName}.",
                            parameters: [
                                string(name: 'VERSION_CODE', description: 'VersionCode from the verified Internal release'),
                                string(name: 'AAB_SHA256', description: 'SHA-256 of its signed App Bundle'),
                                choice(name: 'INTERNAL_STATUS', choices: ['draft', 'completed'],
                                    description: 'Existing Internal release status'),
                                choice(name: 'LISTING_OPERATION', choices: ['validate', 'submit'],
                                    description: 'Validate a temporary edit or submit the listing and queued Play Console changes for review')
                            ])
                        if (!(target.VERSION_CODE ==~ /^[1-9][0-9]*$/) || !(target.AAB_SHA256 ==~ /^[0-9a-f]{64}$/) ||
                            !(target.INTERNAL_STATUS in ['draft', 'completed']) ||
                            !(target.LISTING_OPERATION in ['validate', 'submit'])) {
                            error 'Listing operations require an explicit operation and the existing Internal status, versionCode and AAB SHA-256'
                        }
                        env.PLAY_LISTING_VERSION_CODE = target.VERSION_CODE
                        env.PLAY_LISTING_AAB_SHA256 = target.AAB_SHA256
                        env.PLAY_LISTING_INTERNAL_STATUS = target.INTERNAL_STATUS
                        env.PLAY_LISTING_OPERATION = target.LISTING_OPERATION
                    }
                }
            }

            stage('Approve Play listing update') {
                when { expression { params.PUBLISH_TO_PLAY && params.PLAY_TRACK in ['listing', 'default-listing'] } }
                options { timeout(time: config.approvalTimeoutMinutes, unit: 'MINUTES') }
                steps {
                    script {
                        if (params.PLAY_TRACK == 'default-listing') {
                            def listingParameters = [
                                choice(name: 'LISTING_OPERATION', choices: ['save', 'submit'],
                                    description: 'Submit sends this listing and any additional queued changes for this app for review'),
                                string(name: 'VERSION_CODE', description: 'VersionCode of the verified existing Internal release'),
                                string(name: 'AAB_SHA256', description: 'SHA-256 of the verified existing Internal bundle')
                            ]
                            def statusPrompt = "The existing Internal release must have status ${params.PLAY_RELEASE_STATUS}."
                            if (config.defaultListingStatuses) {
                                listingParameters.add(choice(name: 'INTERNAL_STATUS', choices: config.defaultListingStatuses,
                                    description: 'Current status of the existing Internal release to verify'))
                                statusPrompt = 'Choose the current status of the existing Internal release to verify.'
                            }
                            def target = input(id: 'ApproveDefaultListing',
                                message: "Approve the Default store listing for ${config.packageName} in en-US, zh-TW and zh-CN " +
                                    "from ${env.RELEASE_COMMIT}, listing plan SHA-256 ${env.PLAY_LISTING_PLAN_SHA256}. " +
                                    "${statusPrompt} " +
                                    (config.replaceDefaultListingGraphics ? 'A feature graphic or phone screenshot set on Play ' +
                                        'that differs from this commit is replaced; the icons must already match. ' : '') +
                                    'Select save to keep changes out of review. Select submit to send these listing changes ' +
                                    "and any queued Play Console changes for this app for review.",
                                parameters: listingParameters)
                            def existingStatus = config.defaultListingStatuses ? target.INTERNAL_STATUS : params.PLAY_RELEASE_STATUS
                            if (!(target.LISTING_OPERATION in ['save', 'submit']) ||
                                !(existingStatus in (config.defaultListingStatuses ?: config.releaseStatuses)) ||
                                !(target.VERSION_CODE ==~ /^[1-9][0-9]*$/) || !(target.AAB_SHA256 ==~ /^[0-9a-f]{64}$/)) {
                                error 'Expected a listing operation and the existing Internal status, versionCode and AAB SHA-256'
                            }
                            env.PLAY_LISTING_VERSION_CODE = target.VERSION_CODE
                            env.PLAY_LISTING_AAB_SHA256 = target.AAB_SHA256
                            env.PLAY_LISTING_INTERNAL_STATUS = existingStatus
                            env.PLAY_LISTING_OPERATION = "${target.LISTING_OPERATION}-default"
                            return
                        }
                        def operation = env.PLAY_LISTING_OPERATION == 'submit' ?
                            'Submit support contact, descriptions and graphics and any queued Play Console changes for review' :
                            'Validate support contact, descriptions and graphics in a temporary edit without committing or sending for review'
                        input message: "${operation} for ${config.packageName} " +
                            "Internal release status ${env.PLAY_LISTING_INTERNAL_STATUS}, versionCode ${env.PLAY_LISTING_VERSION_CODE}, " +
                            "AAB SHA-256 ${env.PLAY_LISTING_AAB_SHA256}, from ${env.RELEASE_COMMIT}, " +
                            "listing plan SHA-256 ${env.PLAY_LISTING_PLAN_SHA256}?"
                    }
                }
            }

            stage('Update Play listing') {
                agent { label 'ssh-agent-with-docker' }
                when { beforeAgent true; expression { params.PUBLISH_TO_PLAY && params.PLAY_TRACK in ['listing', 'default-listing'] } }
                options { timeout(time: 30, unit: 'MINUTES') }
                steps {
                    script {
                        deleteDir()
                        unstash 'android-draft-listing'
                        playUpload(
                            packageName: config.packageName,
                            metadataRoot: "${config.module}/src/main/play",
                            listingDraft: [versionCode: env.PLAY_LISTING_VERSION_CODE, sha256: env.PLAY_LISTING_AAB_SHA256,
                                status: env.PLAY_LISTING_INTERNAL_STATUS, operation: env.PLAY_LISTING_OPERATION,
                                replaceGraphics: params.PLAY_TRACK == 'default-listing' && config.replaceDefaultListingGraphics],
                            planSha256: env.PLAY_LISTING_PLAN_SHA256
                        )
                    }
                }
            }

            stage('Approve Play store listing') {
                when { expression { params.PUBLISH_TO_PLAY && params.PLAY_TRACK == 'store-listing' } }
                options { timeout(time: config.approvalTimeoutMinutes, unit: 'MINUTES') }
                steps {
                    input message: "Replace the Google Play store listing of ${config.packageName} with the one in " +
                        "${config.module}/src/main/play from ${env.RELEASE_COMMIT} (${env.PLAY_LISTING_SUMMARY}), " +
                        "listing plan SHA-256 ${env.PLAY_LISTING_PLAN_SHA256}? Only the parts that differ are written; " +
                        'other languages, other image types and every track stay as they are. The commit sends the ' +
                        'changes for review, stops if changes are already in review, and can also send other queued ' +
                        'app changes for review.'
                }
            }

            stage('Update Play store listing') {
                agent { label 'ssh-agent-with-docker' }
                when { beforeAgent true; expression { params.PUBLISH_TO_PLAY && params.PLAY_TRACK == 'store-listing' } }
                options { timeout(time: 30, unit: 'MINUTES') }
                steps {
                    script {
                        deleteDir()
                        unstash 'android-store-listing'
                        playUpload.storeListing(packageName: config.packageName,
                            metadataRoot: "${config.module}/src/main/play", planSha256: env.PLAY_LISTING_PLAN_SHA256)
                    }
                }
            }

            stage('Approve Play Data safety declaration') {
                when { expression { params.PUBLISH_TO_PLAY && params.PLAY_TRACK == 'data-safety' } }
                options { timeout(time: config.approvalTimeoutMinutes, unit: 'MINUTES') }
                steps {
                    input message: "Save the Play Data safety declaration for ${config.packageName}, " +
                        "from ${env.RELEASE_COMMIT}, CSV SHA-256 ${env.PLAY_DATA_SAFETY_SHA256}?"
                }
            }

            stage('Save Play Data safety declaration') {
                agent { label 'ssh-agent-with-docker' }
                when { beforeAgent true; expression { params.PUBLISH_TO_PLAY && params.PLAY_TRACK == 'data-safety' } }
                options { timeout(time: 10, unit: 'MINUTES') }
                steps {
                    script {
                        deleteDir()
                        unstash 'android-data-safety'
                        playUpload.saveDataSafety(
                            packageName: config.packageName, path: config.dataSafetyPath,
                            privacyPolicyUrl: config.privacyPolicyUrl, sha256: env.PLAY_DATA_SAFETY_SHA256)
                    }
                }
            }
        }

        post {
            always {
                node('ssh-agent-with-docker') {
                    cleanWs(deleteDirs: true, notFailBuild: true)
                }
            }
        }
    }
}

def androidReleaseConfig(Map cfg) {
    def module = (cfg.module ?: 'app') as String
    def config = [
        repo                     : cfg.repo as String,
        branch                   : (cfg.branch ?: 'main') as String,
        packageName              : cfg.packageName as String,
        module                   : module,
        // The native apps share one upload key; a project registered in Play with its own key sets its path.
        keystoreVaultPath        : (cfg.keystoreVaultPath ?: 'secret/jenkins/mobile/shared/upload-key') as String,
        // Compare the signer with Vault certificate_sha256 at that path; only projects that opt in compare it.
        verifyUploadCertificate  : cfg.verifyUploadCertificate == true,
        passSigningProperties    : cfg.get('passSigningProperties', false) as boolean,
        verifyTasks              : (cfg.verifyTasks ?: [":${module}:testDebugUnitTest", ":${module}:lintDebug"]) as List,
        kotlinInProcess          : cfg.kotlinInProcess == true,
        tracks                   : (cfg.tracks ?: ['internal', 'alpha', 'production']) as List,
        releaseStatuses          : (cfg.releaseStatuses ?: ['completed', 'draft', 'inProgress']) as List,
        publishListingsWithRelease: cfg.publishListingsWithRelease == true,
        verifyInternalDraft      : cfg.verifyInternalDraft == true,
        verifyInitialListing     : cfg.verifyInitialListing == true,
        verifyInternalUpdate     : cfg.verifyInternalUpdate == true,
        updateInternalDescriptions: cfg.updateInternalDescriptions == true,
        updateDraftListing       : cfg.updateDraftListing == true,
        saveDefaultListing       : cfg.saveDefaultListing == true,
        defaultListingStatuses   : (cfg.defaultListingStatuses ?: []) as List,
        // The Default listing operation replaces a differing feature graphic or phone screenshot set instead of stopping.
        replaceDefaultListingGraphics: cfg.replaceDefaultListingGraphics == true,
        dataSafetyPath           : (cfg.dataSafetyPath ?: '') as String,
        privacyPolicyUrl         : (cfg.privacyPolicyUrl ?: '') as String,
        forbiddenPaths           : (cfg.forbiddenPaths ?: []) as List,
        forbiddenAabEntry        : cfg.forbiddenAabEntry as String,
        buildTimeoutMinutes      : (cfg.buildTimeoutMinutes ?: 90) as int,
        approvalTimeoutMinutes   : (cfg.approvalTimeoutMinutes ?: 60) as int,
        // A fixed sentence appended to the approval message, for a project-specific warning.
        approvalNote             : (cfg.approvalNote ?: '') as String
    ]
    config.releaseDir = "${module}/build/outputs/bundle/release"
    config.aab = "${config.releaseDir}/${module}-release.aab"
    config.publicationDir = "${module}/build/outputs/play-publication"
    config.evidence = ['*.aab', '*.aab.sha256', 'signature-verification.txt', 'release-manifest.txt', 'bundletool-validate.txt']
        .collect { "${config.releaseDir}/${it}" }.join(',')
    // The guarded Internal modes keep their own listing operations; every other project that publishes its store
    // listing with releases can also publish that listing alone.
    config.storeListingOperation = config.publishListingsWithRelease && !config.verifyInternalDraft &&
        !config.verifyInternalUpdate && !config.saveDefaultListing
    config.metadataOperations = (config.updateDraftListing ? ['listing'] : []) +
        (config.saveDefaultListing ? ['default-listing'] : []) +
        (config.storeListingOperation ? ['store-listing'] : []) + (config.dataSafetyPath ? ['data-safety'] : [])

    if (!(config.approvalNote ==~ /^[A-Za-z0-9 .,;:()\/-]{0,300}$/)) {
        error 'androidRelease: approvalNote may hold only letters, digits, spaces and basic punctuation'
    }
    if (!(config.repo ==~ /^[A-Za-z0-9._-]+$/)) {
        error "androidRelease: invalid repo '${config.repo}'"
    }
    if (!(config.branch ==~ /^[A-Za-z0-9._\/-]+$/) || config.branch.contains('..')) {
        error "androidRelease: invalid branch '${config.branch}'"
    }
    if (!(config.packageName ==~ /^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$/)) {
        error "androidRelease: invalid packageName '${config.packageName}'"
    }
    if (!(module ==~ /^[A-Za-z0-9_-]+$/)) {
        error "androidRelease: invalid module '${module}'"
    }
    config.verifyTasks.each { task ->
        if (!(task.toString() ==~ /^[A-Za-z0-9:_.-]+$/)) {
            error "androidRelease: invalid verification task '${task}'"
        }
    }
    config.tracks.each { track ->
        if (!(track in ['internal', 'alpha', 'beta', 'production'])) {
            error "androidRelease: unsupported track '${track}'"
        }
    }
    if (config.defaultListingStatuses && !config.saveDefaultListing) {
        error 'androidRelease: defaultListingStatuses requires saveDefaultListing'
    }
    if (config.replaceDefaultListingGraphics && !config.saveDefaultListing) {
        error 'androidRelease: replaceDefaultListingGraphics requires saveDefaultListing'
    }
    config.releaseStatuses.each { status ->
        if (!(status in ['completed', 'draft', 'inProgress'])) {
            error "androidRelease: unsupported release status '${status}'"
        }
    }
    config.defaultListingStatuses.each { status ->
        if (!(status in ['completed', 'draft'])) {
            error "androidRelease: unsupported Default listing release status '${status}'"
        }
    }
    if (config.verifyInternalDraft && (config.tracks != ['internal'] || config.releaseStatuses != ['draft'])) {
        error 'androidRelease: verifyInternalDraft requires the internal track and draft status only'
    }
    if (config.updateDraftListing && !config.verifyInternalDraft) {
        error 'androidRelease: updateDraftListing requires verifyInternalDraft'
    }
    if (config.verifyInitialListing && !(config.verifyInternalDraft && config.publishListingsWithRelease)) {
        error 'androidRelease: verifyInitialListing requires verifyInternalDraft and publishListingsWithRelease'
    }
    if (config.verifyInternalUpdate && (config.verifyInternalDraft || config.tracks != ['internal'] ||
        !config.releaseStatuses.contains('completed') || !config.publishListingsWithRelease || !config.verifyUploadCertificate)) {
        error 'androidRelease: verifyInternalUpdate requires Internal completed, verified signer, and listing publication'
    }
    if (config.updateInternalDescriptions && !config.verifyInternalUpdate) {
        error 'androidRelease: updateInternalDescriptions requires verified Internal update mode'
    }
    if (config.dataSafetyPath && (!(config.dataSafetyPath ==~ /^[A-Za-z0-9_][A-Za-z0-9_.\/-]*\.csv$/) ||
            config.dataSafetyPath.contains('..') || !(config.privacyPolicyUrl ==~ /^https:\/\/[a-zA-Z0-9.-]+\/[a-zA-Z0-9_\/-]+$/))) {
        error 'androidRelease: Data safety requires a repository CSV path and a public HTTPS privacy-policy URL'
    }
    config.forbiddenPaths.each { path ->
        if (!(path.toString() ==~ /^[A-Za-z0-9_][A-Za-z0-9_.\/-]*$/) || path.toString().contains('..')) {
            error "androidRelease: invalid forbidden path '${path}'"
        }
    }
    return config
}

def androidReleaseGradleConfig(Map config, Map overrides) {
    return [
        // Gradle only builds: the upload runs outside it, and the shared helper must never pick a publish task.
        publishPlayListings: false,
        keystoreVaultPath: config.keystoreVaultPath,
        jksPath: "/tmp/${config.repo}-upload.jks",
        passSigningProperties: config.passSigningProperties
    ] + overrides
}
