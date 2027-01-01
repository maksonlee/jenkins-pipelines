// Complete validation of a revision of a native Android project, for a release: its Gradle tasks in the build container,
// then the project's own validation with the phones and emulators of this agent. Called from a project's thin
// Jenkinsfile, beside its androidCi job, which checks every push:
//
//     androidValidation(repo: 'bluetoothfinder', branch: '2.x', gradleTasks: [...], deviceConfig: '/…/test-devices.json', ...)
//
// Somebody starts it: it has no trigger, because it needs the phones and the executor for the whole run. GIT_REF names
// the release candidate (revision.sh). Only commits of the branch are accepted, because the phones are personal ones.
// The project's tool lets one run at a time use the devices.
//
// The job reads no signing material and never starts a microphone. It is green only for a complete pass: a stage that
// could not run makes it unstable; a failure, missing evidence or evidence of another revision makes it red. See
// docs/android.md.

def call(Map cfg) {
    def config = androidCi.androidCiConfig(cfg + [trace: true])
    def deviceConfig = cfg.deviceConfig as String
    if (!(deviceConfig ==~ /^\/[A-Za-z0-9_.\/-]+\.json$/) || deviceConfig.contains('..')) {
        error "androidValidation: invalid deviceConfig '${deviceConfig}'"
    }

    pipeline {
        agent none

        options {
            timestamps()
            disableConcurrentBuilds()
            skipDefaultCheckout()
            buildDiscarder(logRotator(numToKeepStr: '60', artifactNumToKeepStr: '20'))
        }

        parameters {
            string(name: 'GIT_REF', defaultValue: '', trim: true,
                description: "Full SHA of a commit on ${config.branch} to validate; empty for the newest one")
            choice(name: 'MODE', choices: ['full-release', 'full'],
                description: 'full-release: every phone runs the complete suite, as a release candidate needs; full: the phones share it')
        }

        stages {
            stage('Validation') {
                agent { label 'ssh-agent-with-docker' }
                stages {
                    stage('Fetch revision') {
                        options { timeout(time: 10, unit: 'MINUTES') }
                        steps {
                            script {
                                env.NATIVE_ANDROID_REPO = config.repo
                                env.NATIVE_ANDROID_BRANCH = config.branch
                                env.NATIVE_ANDROID_TRACE = 'true'
                                env.NATIVE_ANDROID_IMAGE = buildImages.android()
                                env.NATIVE_ANDROID_GRADLE_EXIT = 'not run'
                                deleteDir()
                                dir('source') {
                                    checkout(poll: false, scm: scmGit(
                                        branches: [[name: "refs/heads/${config.branch}"]],
                                        extensions: [cloneOption(honorRefspec: true, noTags: true, shallow: false)],
                                        userRemoteConfigs: [[
                                            credentialsId: 'vault-github-ssh',
                                            refspec: "+refs/heads/${config.branch}:refs/remotes/origin/${config.branch}",
                                            url: "git@github.com:maksonlee/${config.repo}.git"
                                        ]]
                                    ))
                                    withEnv(["NATIVE_ANDROID_GIT_REF=${(params.GIT_REF ?: '').toLowerCase()}"]) {
                                        env.NATIVE_ANDROID_SOURCE_COMMIT = sh(returnStdout: true,
                                            script: libraryResource('android/validation/revision.sh')).trim()
                                    }
                                }
                                currentBuild.description = "${config.repo} ${env.NATIVE_ANDROID_SOURCE_COMMIT.take(12)} ${params.MODE}"
                            }
                        }
                    }

                    stage('Build and check') {
                        options { timeout(time: config.timeoutMinutes, unit: 'MINUTES') }
                        steps {
                            script {
                                catchError(buildResult: 'FAILURE', stageResult: 'FAILURE', catchInterruptions: false) {
                                    androidCi.androidCiBuild(config)
                                }
                                catchError(buildResult: 'FAILURE', stageResult: 'FAILURE', catchInterruptions: false) {
                                    androidCi.androidCiCollect(config)
                                }
                            }
                        }
                    }

                    stage('Validate') {
                        // It may wait for the devices first, which a session on this host can hold for a whole run.
                        options { timeout(time: config.deviceTimeoutMinutes, unit: 'MINUTES') }
                        steps {
                            script {
                                androidValidationRun(deviceConfig)
                            }
                        }
                    }
                }
                post {
                    always {
                        script {
                            if (env.NATIVE_ANDROID_SOURCE_COMMIT) {
                                catchError(buildResult: 'FAILURE', message: 'Could not archive the evidence', catchInterruptions: false) {
                                    dir('evidence') {
                                        writeFile file: 'source-commit.txt', text: env.NATIVE_ANDROID_SOURCE_COMMIT + '\n'
                                        writeFile file: 'build.txt', text: androidCi.androidCiBuildText(config)
                                    }
                                    archiveArtifacts artifacts: 'evidence/**', fingerprint: true, followSymlinks: false
                                }
                                junit testResults: 'evidence/validation/junit/*.xml', allowEmptyResults: true, skipPublishingChecks: true
                            }
                        }
                    }
                    cleanup {
                        cleanWs(deleteDirs: true, notFailBuild: true)
                    }
                }
            }
        }
    }
}

// The project's validation, and what the files it leaves prove about the revision.
def androidValidationRun(String deviceConfig) {
    def built = env.NATIVE_ANDROID_GRADLE_EXIT == '0'
    def exitCode
    withEnv([
        'ANDROID_HOME=/home/administrator/jenkins/android-cache/flutter-android-sdk',
        "NATIVE_ANDROID_DEVICE_CONFIG=${deviceConfig}",
        "NATIVE_ANDROID_VALIDATION_MODE=${built ? params.MODE : 'host'}"
    ]) {
        exitCode = sh(returnStatus: true, script: libraryResource('android/validation/run.sh'))
    }
    if (!built) {
        error 'The Gradle tasks of this revision failed, so no device has tested it'
    }
    def judge = "${pwd(tmp: true)}/judge.py"
    writeFile file: judge, text: libraryResource('android/validation/judge.py')
    withEnv(["JUDGE=${judge}", "MODE=${params.MODE}", "VALIDATION_EXIT=${exitCode}"]) {
        exitCode = sh(returnStatus: true, script: '''#!/bin/bash
exec python3 -I -B "$JUDGE" --evidence evidence --source source --commit "$NATIVE_ANDROID_SOURCE_COMMIT" \\
    --mode "$MODE" --exit "$VALIDATION_EXIT"
''')
    }
    if (exitCode == 3) {
        currentBuild.description += ' blocked'
        unstable('Something could not run, so this revision is not validated: see evidence/verdict.json')
    } else if (exitCode != 0) {
        error 'This revision did not pass its validation: see evidence/verdict.json'
    }
}
