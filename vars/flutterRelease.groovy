// Manual Google Play release for one Flutter app, called from a project's thin Jenkinsfile:
//
//     flutterRelease(repo: 'taiwan-bus-app', backendTests: [coverageFloor: 70, postgresDatabase: 'taiwan_bus_test'])
//
// GIT_REF must be the release branch or a full commit SHA already contained in it. The job loads the release notes
// for the selected track, runs the same quality gates as flutterCi, builds and signs the release AAB, runs the
// optional scripts/check_android_release_artifact.py, archives it and uploads it to Artifactory. Only with
// PUBLISH_TO_PLAY and after a manual input naming the exact commit, version, SHA-256, track and status does it read
// the Play service account, check that the versionCode is new and upload that same AAB, with the store listing when
// the project sets publishListingsWithRelease. Such a project also offers PLAY_TRACK=store-listing, which builds
// nothing and publishes that store listing alone, after its own approval. The rules it shares with androidRelease are
// in playRelease. See docs/flutter.md and docs/play.md.

def call(Map cfg) {
    def config = flutterAndroid.config(cfg, 'flutterRelease')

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
                description: 'Upload the release AAB to Google Play after a manual approval')
            choice(name: 'PLAY_TRACK', choices: config.tracks + config.metadataOperations,
                description: config.metadataOperations ? 'Google Play API track ID, or store-listing for the store listing alone' :
                    'Google Play API track ID')
            choice(name: 'PLAY_RELEASE_STATUS', choices: config.releaseStatuses,
                description: 'Google Play release status; inProgress is a staged rollout')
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
                                def gitRef = checkoutReleaseCommit.gitRef(params.GIT_REF, config.branch)
                                if (!(params.PLAY_TRACK in config.tracks + config.metadataOperations) ||
                                    !(params.PLAY_RELEASE_STATUS in config.releaseStatuses)) {
                                    error 'PLAY_TRACK or PLAY_RELEASE_STATUS is not offered for this project'
                                }
                                env.RELEASE_ROLLOUT_FRACTION = playRelease.rolloutFraction(track: params.PLAY_TRACK,
                                    tracks: config.tracks, status: params.PLAY_RELEASE_STATUS, fraction: params.PLAY_ROLLOUT_FRACTION)
                                env.GIT_REF = gitRef
                            }
                        }
                    }

                    stage('Fetch code') {
                        steps {
                            deleteDir()
                            script {
                                flutterAndroid.setEnvironment(config)
                            }
                            dir('source') {
                                checkout(changelog: false, poll: false, scm: [
                                    $class: 'GitSCM',
                                    branches: [[name: env.GIT_REF]],
                                    extensions: [],
                                    userRemoteConfigs: [[credentialsId: 'vault-github-ssh', url: env.PROJECT_REPO]]
                                ])
                                script {
                                    withEnv(["RELEASE_BRANCH=${config.branch}", 'RELEASE_FORBIDDEN_PATHS=']) {
                                        env.RELEASE_COMMIT = sh(returnStdout: true,
                                            script: libraryResource('android/release/resolve-commit.sh')).trim()
                                    }
                                }
                            }
                            script {
                                flutterAndroid.resolveProject()
                                if (params.PLAY_TRACK in config.tracks) {
                                    flutterAndroid.resolveVersion()
                                    flutterAndroid.checkStoreListing(config)
                                    flutterAndroid.loadReleaseNotes(params.PLAY_TRACK)
                                    currentBuild.description = "${config.repo} ${env.PLAY_VERSION_NAME}+${env.PLAY_VERSION_CODE} ${env.RELEASE_COMMIT.take(12)}"
                                } else {
                                    currentBuild.description = "${config.repo} store listing ${env.RELEASE_COMMIT.take(12)}"
                                }
                            }
                        }
                    }

                    stage('Plan Play store listing') {
                        when { expression { params.PLAY_TRACK == 'store-listing' } }
                        steps {
                            script {
                                env.PLAY_LISTING_PLAN_SHA256 = playUpload.planStoreListing(metadataRoot: env.PLAY_METADATA_ROOT)
                                env.PLAY_LISTING_SUMMARY = playUpload.storeListingSummary()
                                echo "Store listing plan SHA-256 ${env.PLAY_LISTING_PLAN_SHA256}: ${env.PLAY_LISTING_SUMMARY}"
                                stash name: 'flutter-store-listing', includes: "${env.PLAY_METADATA_ROOT}/**"
                            }
                            archiveArtifacts artifacts: '.ci/play/store-listing-plan.json', fingerprint: true
                        }
                    }

                    stage('Fetch image') {
                        when { expression { params.PLAY_TRACK in config.tracks } }
                        steps {
                            script {
                                flutterAndroid.fetchImage()
                            }
                        }
                    }

                    stage('Backend and metadata tests') {
                        when { expression { params.PLAY_TRACK in config.tracks } }
                        options { timeout(time: 30, unit: 'MINUTES') }
                        steps {
                            script {
                                flutterAndroid.backendTests(config)
                            }
                        }
                    }

                    stage('Prepare release signing') {
                        when { expression { params.PLAY_TRACK in config.tracks } }
                        steps {
                            script {
                                flutterAndroid.prepareSigning()
                            }
                        }
                    }

                    stage('Build') {
                        when { expression { params.PLAY_TRACK in config.tracks } }
                        options { timeout(time: 60, unit: 'MINUTES') }
                        steps {
                            script {
                                flutterAndroid.build('appbundle-release')
                            }
                        }
                    }

                    stage('Connected Android tests') {
                        when { expression { params.PLAY_TRACK in config.tracks && flutterAndroid.hasConnectedTests() } }
                        options { timeout(time: 60, unit: 'MINUTES') }
                        steps {
                            script {
                                flutterAndroid.connectedTests()
                            }
                        }
                    }

                    stage('Release artifact checks') {
                        when { expression { params.PLAY_TRACK in config.tracks && flutterAndroid.hasReleaseArtifactChecks() } }
                        options { timeout(time: 20, unit: 'MINUTES') }
                        steps {
                            script {
                                flutterAndroid.releaseArtifactChecks()
                            }
                        }
                    }

                    stage('Archive and upload to Artifactory') {
                        when { expression { params.PLAY_TRACK in config.tracks } }
                        steps {
                            script {
                                env.RELEASE_AAB_SHA256 = flutterAndroid.artifactSha256()
                                flutterAndroid.archiveAndUpload()
                            }
                        }
                    }
                }
            }

            stage('Approve Google Play upload') {
                when { expression { params.PUBLISH_TO_PLAY && params.PLAY_TRACK in config.tracks } }
                options { timeout(time: 60, unit: 'MINUTES') }
                steps {
                    script {
                        input message: "Upload ${env.PLAY_PACKAGE_NAME} ${env.PLAY_VERSION_NAME} (${env.PLAY_VERSION_CODE}) " +
                            "from ${env.RELEASE_COMMIT}, AAB SHA-256 ${env.RELEASE_AAB_SHA256}, to " +
                            playRelease.destination(params.PLAY_TRACK, params.PLAY_RELEASE_STATUS, env.RELEASE_ROLLOUT_FRACTION) +
                            (config.publishListingsWithRelease ? ', together with the store listing from this commit' : '') +
                            "? Release notes: ${env.PLAY_RELEASE_NOTES}"
                    }
                }
            }

            stage('Upload to Google Play') {
                agent { label 'ssh-agent-with-docker' }
                when { beforeAgent true; expression { params.PUBLISH_TO_PLAY && params.PLAY_TRACK in config.tracks } }
                options { timeout(time: 30, unit: 'MINUTES') }
                steps {
                    script {
                        // Pass parameters explicitly: a job's first build has no parameter environment variables.
                        flutterAndroid.playPublish(
                            track: params.PLAY_TRACK,
                            releaseStatus: params.PLAY_RELEASE_STATUS,
                            rolloutFraction: env.RELEASE_ROLLOUT_FRACTION ?: '',
                            expectedSha256: env.RELEASE_AAB_SHA256,
                            metadataRoot: config.publishListingsWithRelease ? env.PLAY_METADATA_ROOT : ''
                        )
                    }
                }
            }

            stage('Approve Play store listing') {
                when { expression { params.PUBLISH_TO_PLAY && params.PLAY_TRACK == 'store-listing' } }
                options { timeout(time: 60, unit: 'MINUTES') }
                steps {
                    script {
                        input message: playRelease.storeListingApproval(packageName: env.PLAY_PACKAGE_NAME,
                            metadataRoot: env.PLAY_METADATA_ROOT, commit: env.RELEASE_COMMIT,
                            summary: env.PLAY_LISTING_SUMMARY, planSha256: env.PLAY_LISTING_PLAN_SHA256)
                    }
                }
            }

            stage('Update Play store listing') {
                agent { label 'ssh-agent-with-docker' }
                when { beforeAgent true; expression { params.PUBLISH_TO_PLAY && params.PLAY_TRACK == 'store-listing' } }
                options { timeout(time: 30, unit: 'MINUTES') }
                steps {
                    script {
                        deleteDir()
                        unstash 'flutter-store-listing'
                        playUpload.storeListing(packageName: env.PLAY_PACKAGE_NAME, metadataRoot: env.PLAY_METADATA_ROOT,
                            planSha256: env.PLAY_LISTING_PLAN_SHA256)
                    }
                }
            }
        }

        post {
            always {
                node('ssh-agent-with-docker') {
                    cleanWs()
                }
            }
        }
    }
}
