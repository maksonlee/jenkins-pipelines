// Push-triggered debug CI for one native Android project, called from a project's thin Jenkinsfile:
//
//     androidCi(repo: 'beepbeep', branch: 'master', gradleTasks: [...], debugApkModules: ['app'], ...)
//
// It checks out the tip of the project's branch, runs the configured Gradle tasks with --continue in the pinned
// Android image (no release signing material), and archives JUnit XML, debug lint reports, debug and
// instrumentation APKs with SHA256SUMS under evidence/. See docs/android.md for the project contract.
// With trace: true (learn-chess) it also keeps the plain Gradle log, run.json and summary.md, and with
// deviceRunner it runs the project's device suite on a disposable emulator. With honorSkipCi, a GitHub push whose
// commits since the previous build all say [skip ci] or [ci skip] is recorded as NOT_BUILT.
// With kotlinInProcess, Kotlin compiles inside the Gradle process instead of a separate Kotlin daemon, so a project
// whose Gradle heap is large still fits the shared container memory limit.
// memoryGb raises that limit for one project (default 6).
// unitTestTasks names the test task of each module, or a list of them, whose JUnit XML is kept and published.
// With gradleProperties, project properties are passed as -P arguments, for example a test build of its own package.
// With pythonSuites, the project's Python unittest suites run first, in the pinned Python image; a failing suite
// fails the build and the Gradle tasks still run.

def call(Map cfg) {
    def config = androidCiConfig(cfg)

    pipeline {
        agent { label 'ssh-agent-with-docker' }

        options {
            timestamps()
            disableConcurrentBuilds()
            skipDefaultCheckout()
            timeout(time: config.timeoutMinutes, unit: 'MINUTES')
            buildDiscarder(logRotator(numToKeepStr: '30', artifactNumToKeepStr: '10'))
        }

        triggers {
            githubPush()
        }

        stages {
            stage('Fetch source') {
                steps {
                    script {
                        env.NATIVE_ANDROID_REPO = config.repo
                        env.NATIVE_ANDROID_BRANCH = config.branch
                        env.NATIVE_ANDROID_TRACE = config.trace.toString()
                        env.NATIVE_ANDROID_IMAGE = buildImages.android()
                        env.NATIVE_ANDROID_GRADLE_EXIT = 'not run'
                        env.NATIVE_ANDROID_BUILD_OUTCOME = 'pending'
                        deleteDir()
                        env.NATIVE_ANDROID_WORKSPACE_READY = 'true'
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
                            env.NATIVE_ANDROID_SOURCE_COMMIT = sh(
                                returnStdout: true,
                                script: libraryResource('android/ci/checkout-verify.sh')
                            ).trim()
                            // A push is not built when every commit since the previous build says [skip ci] or
                            // [ci skip], so code pushed under a documentation commit is still built.
                            if (config.honorSkipCi && !currentBuild.getBuildCauses('com.cloudbees.jenkins.GitHubPushCause').isEmpty()) {
                                withEnv(["NATIVE_ANDROID_PREVIOUS_COMMIT=${androidCiPreviousCommit()}"]) {
                                    if (sh(returnStatus: true, script: libraryResource('android/ci/skip-ci.sh')) == 0) {
                                        env.NATIVE_ANDROID_SKIPPED = 'true'
                                    }
                                }
                            }
                        }
                        currentBuild.description = "${config.repo} ${config.branch} ${env.NATIVE_ANDROID_SOURCE_COMMIT.take(12)}" +
                            (env.NATIVE_ANDROID_SKIPPED == 'true' ? ' skipped by [skip ci]' : '')
                    }
                }
            }

            stage('Run Python tests') {
                when { expression { config.pythonSuites && env.NATIVE_ANDROID_SKIPPED != 'true' } }
                steps {
                    script {
                        // A failing suite fails the build, and the Gradle tasks still run and leave their evidence.
                        catchError(buildResult: 'FAILURE', stageResult: 'FAILURE', catchInterruptions: false) {
                            androidCiPythonTests(config)
                        }
                    }
                }
            }

            stage('Build and check debug') {
                when { expression { env.NATIVE_ANDROID_SKIPPED != 'true' } }
                steps {
                    script {
                        if (config.trace) {
                            def passed = false
                            catchError(buildResult: 'FAILURE', stageResult: 'FAILURE', catchInterruptions: false) {
                                androidCiBuild(config)
                                passed = true
                            }
                            if (!passed) {
                                env.NATIVE_ANDROID_BUILD_OUTCOME = 'failure'
                            }
                        } else {
                            androidCiBuild(config)
                        }
                    }
                }
            }

            stage('Collect build evidence') {
                when { expression { config.trace && env.NATIVE_ANDROID_SKIPPED != 'true' } }
                steps {
                    script {
                        env.NATIVE_ANDROID_OUTPUTS_COLLECTED = 'false'
                        catchError(buildResult: 'FAILURE', stageResult: 'FAILURE', catchInterruptions: false) {
                            androidCiCollect(config)
                            env.NATIVE_ANDROID_OUTPUTS_COLLECTED = 'true'
                        }
                        env.NATIVE_ANDROID_SOURCE_UNCHANGED = 'false'
                        catchError(buildResult: 'FAILURE', stageResult: 'FAILURE', catchInterruptions: false) {
                            sh libraryResource('android/ci/verify-unchanged.sh')
                            env.NATIVE_ANDROID_SOURCE_UNCHANGED = 'true'
                        }
                        if (env.NATIVE_ANDROID_OUTPUTS_COLLECTED != 'true' || env.NATIVE_ANDROID_SOURCE_UNCHANGED != 'true') {
                            env.NATIVE_ANDROID_BUILD_OUTCOME = 'failure'
                        } else if (env.NATIVE_ANDROID_BUILD_OUTCOME == 'pending') {
                            env.NATIVE_ANDROID_BUILD_OUTCOME = 'success'
                        }
                    }
                }
            }

            stage('Run Android device tests') {
                when { expression { config.deviceRunner && env.NATIVE_ANDROID_SOURCE_UNCHANGED == 'true' } }
                steps {
                    script {
                        env.NATIVE_ANDROID_DEVICE_OUTCOME = 'pending'
                        def exitCode = null
                        catchError(buildResult: 'FAILURE', stageResult: 'FAILURE', catchInterruptions: false) {
                            timeout(time: config.deviceTimeoutMinutes, unit: 'MINUTES') {
                                withEnv(["NATIVE_ANDROID_DEVICE_RUNNER=${config.deviceRunner}"]) {
                                    exitCode = sh(returnStatus: true, script: libraryResource('android/ci/device.sh'))
                                }
                            }
                            env.NATIVE_ANDROID_DEVICE_EXIT = exitCode.toString()
                            if (exitCode == 3) {
                                env.NATIVE_ANDROID_DEVICE_OUTCOME = 'skipped'
                            } else if (exitCode in [130, 143]) {
                                env.NATIVE_ANDROID_DEVICE_OUTCOME = 'aborted'
                                currentBuild.result = 'ABORTED'
                            }
                            if (exitCode != 0) {
                                error "Android device verification exited with status ${exitCode}"
                            }
                        }
                        if (env.NATIVE_ANDROID_DEVICE_OUTCOME == 'pending') {
                            env.NATIVE_ANDROID_DEVICE_OUTCOME = exitCode == 0 ? 'success' : 'failure'
                        }
                    }
                }
            }
        }

        post {
            always {
                script {
                    if (env.NATIVE_ANDROID_SKIPPED == 'true') {
                        currentBuild.result = 'NOT_BUILT'
                    } else if (config.trace) {
                        androidCiFinishTraced(config)
                    } else if (env.NATIVE_ANDROID_SOURCE_COMMIT) {
                        dir('evidence') {
                            writeFile file: 'source-commit.txt', text: env.NATIVE_ANDROID_SOURCE_COMMIT + '\n'
                            writeFile file: 'build.txt', text: androidCiBuildText(config)
                        }
                        catchError(buildResult: 'FAILURE', message: 'Could not collect all required CI outputs', catchInterruptions: false) {
                            androidCiCollect(config)
                        }
                        catchError(buildResult: 'FAILURE', message: 'Could not archive CI evidence', catchInterruptions: false) {
                            archiveArtifacts artifacts: 'evidence/**', fingerprint: true, followSymlinks: false
                        }
                        junit testResults: 'evidence/junit/**/*.xml', allowEmptyResults: true, skipPublishingChecks: true
                    }
                }
            }
            cleanup {
                cleanWs(deleteDirs: true, notFailBuild: true)
            }
        }
    }
}

def androidCiConfig(Map cfg) {
    def config = [
        repo                : cfg.repo as String,
        branch              : (cfg.branch ?: 'main') as String,
        gradleTasks         : (cfg.gradleTasks ?: ['nativeAndroidCi']) as List,
        maxWorkers          : cfg.maxWorkers,
        kotlinInProcess     : cfg.kotlinInProcess == true,
        memoryGb            : (cfg.memoryGb ?: 6) as int,
        gradleProperties    : (cfg.gradleProperties ?: [:]) as Map,
        debugApkModules     : (cfg.debugApkModules ?: []) as List,
        androidTestModules  : (cfg.androidTestModules ?: []) as List,
        lintModules         : (cfg.lintModules ?: []) as List,
        unitTestTasks       : (cfg.unitTestTasks ?: [:]) as Map,
        pythonRequirements  : (cfg.pythonRequirements ?: []) as List,
        pythonSuites        : (cfg.pythonSuites ?: [:]) as Map,
        flatAppEvidence     : cfg.flatAppEvidence == true,
        trace               : cfg.trace == true,
        honorSkipCi         : cfg.honorSkipCi == true,
        summaryScript       : cfg.summaryScript as String,
        deviceRunner        : cfg.deviceRunner as String,
        timeoutMinutes      : (cfg.timeoutMinutes ?: 60) as int,
        deviceTimeoutMinutes: (cfg.deviceTimeoutMinutes ?: 70) as int
    ]
    if (!(config.repo ==~ /^[A-Za-z0-9._-]+$/)) {
        error "androidCi: invalid repo '${config.repo}'"
    }
    if (!(config.branch ==~ /^[A-Za-z0-9._\/-]+$/) || config.branch.contains('..')) {
        error "androidCi: invalid branch '${config.branch}'"
    }
    config.gradleTasks.each { task ->
        if (!(task.toString() ==~ /^[A-Za-z0-9:_.-]+$/)) {
            error "androidCi: invalid Gradle task '${task}'"
        }
    }
    config.gradleProperties.each { name, value ->
        if (!(name.toString() ==~ /^[A-Za-z][A-Za-z0-9_.]*$/) || !(value.toString() ==~ /^[A-Za-z0-9_.-]+$/) ||
            name.toString().toLowerCase().startsWith('signing')) {
            error "androidCi: invalid Gradle property '${name}'"
        }
    }
    if (config.maxWorkers != null && !(config.maxWorkers.toString() ==~ /^[1-9][0-9]?$/)) {
        error "androidCi: invalid maxWorkers '${config.maxWorkers}'"
    }
    (config.debugApkModules + config.androidTestModules + config.lintModules + config.unitTestTasks.keySet()).each { module ->
        if (!(module.toString() ==~ /^[A-Za-z0-9_][A-Za-z0-9_\/-]*$/)) {
            error "androidCi: invalid module path '${module}'"
        }
    }
    config.unitTestTasks.values().flatten().each { task ->
        if (!(task.toString() ==~ /^[A-Za-z0-9_]+$/)) {
            error "androidCi: invalid unit test task '${task}'"
        }
    }
    [config.summaryScript, config.deviceRunner].findAll { it }.each { script ->
        if (!(script ==~ /^[A-Za-z0-9_][A-Za-z0-9_.\/-]*\.py$/) || script.contains('..')) {
            error "androidCi: invalid repository script '${script}'"
        }
    }
    if (config.deviceRunner && !config.trace) {
        error 'androidCi: deviceRunner requires trace: true'
    }
    config.pythonRequirements.each { file ->
        if (!(file.toString() ==~ /^[A-Za-z0-9_][A-Za-z0-9_.\/-]*\.txt$/) || file.toString().contains('..')) {
            error "androidCi: invalid Python requirements file '${file}'"
        }
    }
    if (config.pythonRequirements && !config.pythonSuites) {
        error 'androidCi: pythonRequirements needs pythonSuites'
    }
    config.pythonSuites.each { name, arguments ->
        if (!(name.toString() ==~ /^[A-Za-z0-9_][A-Za-z0-9_-]*$/)) {
            error "androidCi: invalid Python suite name '${name}'"
        }
        if (!(arguments instanceof List) || arguments.isEmpty()) {
            error "androidCi: Python suite '${name}' needs a list of unittest arguments"
        }
        arguments.each { argument ->
            // Module names, paths, test_*.py patterns and unittest short options. The script passes each one as a
            // single word and never lets a shell expand it.
            if (!(argument.toString() ==~ /^[A-Za-z0-9_.*\/-]+$/) || argument.toString().contains('..')) {
                error "androidCi: invalid unittest argument '${argument}' in Python suite '${name}'"
            }
        }
    }
    return config
}

// The commit that the latest earlier build of this job checked out, whether it built or skipped it; '' when no
// earlier build recorded one, so that only the head commit counts for [skip ci].
def androidCiPreviousCommit() {
    try {
        def build = currentBuild.previousBuild
        while (build != null) {
            def commit = build.buildVariables.NATIVE_ANDROID_SOURCE_COMMIT
            if (commit) {
                return commit
            }
            build = build.previousBuild
        }
    } catch (error) {
        echo "androidCi: could not read the previous build's commit, so only the head commit counts for [skip ci]: ${error}"
    }
    return ''
}

def androidCiPythonTests(Map config) {
    withEnv([
        "NATIVE_ANDROID_PYTHON_IMAGE=${buildImages.python()}",
        'NATIVE_ANDROID_PYTHON_REQUIREMENTS=' + config.pythonRequirements.join('\n'),
        'NATIVE_ANDROID_PYTHON_SUITES=' + config.pythonSuites.collect { name, arguments -> "${name}\t${arguments.join(' ')}" }.join('\n')
    ]) {
        sh libraryResource('android/ci/python-tests.sh')
    }
}

def androidCiBuild(Map config) {
    def cache = '/home/administrator/jenkins/android-cache'
    def androidUserHome = "${pwd()}/android-user-home"
    // AGP writes preferences and lock files alongside the read-only keystore.
    sh 'mkdir -p -- android-user-home'
    def args = buildContainer.resourceArgs(config.memoryGb) + [
        "--mount type=bind,src=${cache}/gradle,dst=/home/ubuntu/.gradle",
        "--mount type=bind,src=${cache}/flutter-android-sdk,dst=/home/ubuntu/Android,readonly",
        "--mount 'type=bind,src=/home/administrator/.android/debug.keystore,dst=${androidUserHome}/debug.keystore,readonly'"
    ]
    def gradleArgs = config.gradleTasks + ['--continue', '--console=plain', '--no-daemon']
    if (config.maxWorkers != null) {
        gradleArgs << "--max-workers=${config.maxWorkers}"
    }
    config.gradleProperties.each { name, value -> gradleArgs << "-P${name}=${value}" }
    if (config.kotlinInProcess) {
        gradleArgs << '-Pkotlin.compiler.execution.strategy=in-process'
    }
    docker.image(env.NATIVE_ANDROID_IMAGE).inside(args.join(' ')) {
        withEnv([
            'GRADLE_USER_HOME=/home/ubuntu/.gradle',
            "ANDROID_USER_HOME=${androidUserHome}",
            'NATIVE_ANDROID_GRADLE_ARGS=' + gradleArgs.join('\n')
        ]) {
            dir('source') {
                def gradleExit = sh(returnStatus: true, script: libraryResource('android/ci/gradle.sh'))
                env.NATIVE_ANDROID_GRADLE_EXIT = gradleExit.toString()
                if (gradleExit != 0) {
                    error "Debug CI Gradle tasks exited with status ${gradleExit}"
                }
            }
        }
    }
}

def androidCiCollect(Map config) {
    withEnv([
        "NATIVE_ANDROID_DEBUG_APK_MODULES=${config.debugApkModules.join(' ')}",
        "NATIVE_ANDROID_ANDROID_TEST_MODULES=${config.androidTestModules.join(' ')}",
        "NATIVE_ANDROID_LINT_MODULES=${config.lintModules.join(' ')}",
        "NATIVE_ANDROID_FLAT_APP_EVIDENCE=${config.flatAppEvidence}",
        "NATIVE_ANDROID_UNIT_TEST_TASKS=${config.unitTestTasks.collect { module, tasks -> ([] + tasks).collect { task -> "${module}:${task}" } }.flatten().join(' ')}"
    ]) {
        sh libraryResource('android/ci/collect-evidence.sh')
    }
}

def androidCiBuildText(Map config) {
    return "Repository: maksonlee/${config.repo}\nBranch: ${config.branch}\nImage: ${env.NATIVE_ANDROID_IMAGE}\n" +
        "Build command exit: ${env.NATIVE_ANDROID_GRADLE_EXIT}\n"
}

def androidCiFinishTraced(Map config) {
    if (env.NATIVE_ANDROID_WORKSPACE_READY != 'true') {
        return
    }

    def aborted = currentBuild.currentResult == 'ABORTED'
    def buildOutcome = env.NATIVE_ANDROID_BUILD_OUTCOME
    if (buildOutcome == 'pending') {
        buildOutcome = aborted ? 'aborted' : 'failure'
    }
    def deviceOutcome = env.NATIVE_ANDROID_DEVICE_OUTCOME ?: 'skipped'
    if (deviceOutcome == 'pending') {
        deviceOutcome = aborted ? 'aborted' : 'failure'
    }

    catchError(buildResult: 'FAILURE', message: 'Could not archive Android CI run evidence', catchInterruptions: false) {
        sh 'mkdir -p evidence'
        if (env.NATIVE_ANDROID_SOURCE_COMMIT && env.NATIVE_ANDROID_OUTPUTS_COLLECTED != 'true') {
            catchError(buildResult: 'FAILURE', message: 'Could not collect partial build outputs', catchInterruptions: false) {
                androidCiCollect(config)
            }
        }
        if (env.NATIVE_ANDROID_SOURCE_COMMIT && config.summaryScript && fileExists("source/${config.summaryScript}")) {
            def summarize = "python3 source/${config.summaryScript} --source source --evidence evidence"
            if (buildOutcome == 'success') {
                summarize += ' --require-complete'
            }
            // The script may read the APKs with the SDK's own tools. It only reads the SDK.
            withEnv(['ANDROID_HOME=/home/administrator/jenkins/android-cache/flutter-android-sdk']) {
                if (sh(returnStatus: true, script: summarize) != 0 && buildOutcome == 'success') {
                    buildOutcome = 'failure'
                    currentBuild.result = 'FAILURE'
                }
            }
        }

        dir('evidence') {
            if (env.NATIVE_ANDROID_SOURCE_COMMIT) {
                writeFile file: 'source-commit.txt', text: env.NATIVE_ANDROID_SOURCE_COMMIT + '\n'
            }
            writeFile file: 'build.txt', text: androidCiBuildText(config)
            // device.sh names the emulator it used: windows-pc (through win-emulator) or local-kvm.
            def deviceEmulator = fileExists('device/emulator-host.txt') ?
                readFile('device/emulator-host.txt').trim().tokenize(' ')[0] : null
            def report = [
                repository: "maksonlee/${config.repo}", branch: config.branch, jenkinsBuildUrl: env.BUILD_URL,
                verifiedCommit: env.NATIVE_ANDROID_SOURCE_COMMIT ?: null,
                cleanBeforeBuild: env.NATIVE_ANDROID_SOURCE_COMMIT ? true : null,
                cleanAfterBuild: env.NATIVE_ANDROID_SOURCE_UNCHANGED ? env.NATIVE_ANDROID_SOURCE_UNCHANGED == 'true' : null,
                buildImage: env.NATIVE_ANDROID_IMAGE, gradleExit: env.NATIVE_ANDROID_GRADLE_EXIT,
                build: buildOutcome, device: deviceOutcome, deviceExit: env.NATIVE_ANDROID_DEVICE_EXIT ?: 'not run',
                deviceEmulator: deviceEmulator,
                buildSummary: fileExists('build-summary.json') ? 'build-summary.json' : null,
                deviceSummary: fileExists('device/results/summary.json') ? 'device/results/summary.json' : null
            ]
            writeFile file: 'run.json', text: groovy.json.JsonOutput.prettyPrint(groovy.json.JsonOutput.toJson(report)) + '\n'
            writeFile file: 'summary.md', text: """# Android CI

- Repository: ${report.repository}
- Jenkins build: ${report.jenkinsBuildUrl}
- Verified checkout: ${report.verifiedCommit ?: 'unavailable'} (${config.branch} tip)
- Checkout clean before / after build: ${report.cleanBeforeBuild} / ${report.cleanAfterBuild}
- Build: ${report.build} (Gradle exit ${report.gradleExit})
- Device: ${report.device} (runner exit ${report.deviceExit}, emulator ${report.deviceEmulator ?: 'none'})

See `build-summary.json` for build verification details, `gradle.log` for build output, `device/preflight.log` for device setup, and `device/results/summary.md` for device results when available. The APKs are available in `apk/` with checksums in `SHA256SUMS`.
"""
        }
        sh 'tar -C evidence -czf ci-evidence.tar.gz .'
        archiveArtifacts artifacts: 'evidence/**,ci-evidence.tar.gz', fingerprint: true, followSymlinks: false
    }
    catchError(buildResult: 'FAILURE', message: 'Could not publish Android CI JUnit reports', catchInterruptions: false) {
        junit testResults: 'evidence/junit/**/*.xml,evidence/device/results/junit/*.xml', allowEmptyResults: true, skipPublishingChecks: true
    }
}
