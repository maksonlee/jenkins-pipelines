// Complete validation of every pushed revision of a native Android project: its Gradle tasks in the build container,
// then the project's own validation with the phones and emulators of this agent. Called from a project's thin
// Jenkinsfile, beside its androidCi job, which stays the quick answer:
//
//     androidValidation(repo: 'bluetoothfinder', branch: '2.x', gradleTasks: [...], deviceConfig: '/…/test-devices.json', ...)
//
// Each push starts a build of its own at once. It waits for the executor and then takes the revision that was pushed,
// not the branch as it is by then (pushed-revision.sh). So there is no disableConcurrentBuilds here: it would merge the
// pushes that wait into one build. The agent has one executor, and the project's tool lets one run at a time use the
// devices. Only commits of the branch are accepted, because the phones are personal ones. A push whose commits all say
// [skip ci] ends as NOT_BUILT.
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
            skipDefaultCheckout()
            // No timeout for the whole build: it may wait for the builds of several earlier pushes.
            buildDiscarder(logRotator(numToKeepStr: '60', artifactNumToKeepStr: '20'))
        }

        triggers {
            githubPush()
        }

        parameters {
            string(name: 'GIT_REF', defaultValue: '', trim: true,
                description: "Full SHA of a commit on ${config.branch} to validate; empty for the newest one")
            choice(name: 'MODE', choices: ['full', 'full-release'],
                description: 'full-release: every phone runs the complete suite, as a release candidate needs')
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
                                    // Polling stays enabled so that the GitHub push trigger matches this repository.
                                    checkout(scmGit(
                                        branches: [[name: "refs/heads/${config.branch}"]],
                                        extensions: [cloneOption(honorRefspec: true, noTags: true, shallow: false)],
                                        userRemoteConfigs: [[
                                            credentialsId: 'vault-github-ssh',
                                            refspec: "+refs/heads/${config.branch}:refs/remotes/origin/${config.branch}",
                                            url: "git@github.com:maksonlee/${config.repo}.git"
                                        ]]
                                    ))
                                    def previous = androidCi.androidCiPreviousCommit()
                                    withEnv([
                                        "NATIVE_ANDROID_GIT_REF=${(params.GIT_REF ?: '').toLowerCase()}",
                                        "NATIVE_ANDROID_STARTED_MILLIS=${currentBuild.startTimeInMillis}",
                                        "NATIVE_ANDROID_PREVIOUS_COMMIT=${previous}"
                                    ]) {
                                        env.NATIVE_ANDROID_SOURCE_COMMIT = sh(returnStdout: true,
                                            script: libraryResource('android/validation/pushed-revision.sh')).trim()
                                        if (!currentBuild.getBuildCauses('com.cloudbees.jenkins.GitHubPushCause').isEmpty() &&
                                            sh(returnStatus: true, script: libraryResource('android/ci/skip-ci.sh')) == 0) {
                                            env.NATIVE_ANDROID_SKIPPED = 'true'
                                            currentBuild.result = 'NOT_BUILT'
                                        }
                                    }
                                }
                                currentBuild.description = "${config.repo} ${env.NATIVE_ANDROID_SOURCE_COMMIT.take(12)} ${params.MODE}" +
                                    (env.NATIVE_ANDROID_SKIPPED == 'true' ? ' skipped by [skip ci]' : '')
                            }
                        }
                    }

                    stage('Build and check') {
                        when { expression { env.NATIVE_ANDROID_SKIPPED != 'true' } }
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
                        when { expression { env.NATIVE_ANDROID_SKIPPED != 'true' } }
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
                            if (env.NATIVE_ANDROID_SOURCE_COMMIT && env.NATIVE_ANDROID_SKIPPED != 'true') {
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
