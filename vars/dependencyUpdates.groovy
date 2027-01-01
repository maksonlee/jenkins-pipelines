// Weekly report of newer dependency versions for one Android or Flutter app, called from the project's thin
// Jenkinsfile at Jenkinsfile/<type>/<repo>/dependencies/Jenkinsfile:
//
//     dependencyUpdates(repo: 'beepbeep', branch: 'master')
//     dependencyUpdates(repo: 'termstay', gradleDir: 'apps/termstay-android')
//     dependencyUpdates(repo: 'share-notes', branch: 'master', flutter: true)
//     dependencyUpdates(repo: 'learn-go-board-game', upgrade: [gradleTasks: [':app:testDebugUnitTest', ...]])
//
// It checks out the branch tip and runs the Gradle Versions Plugin's dependencyUpdates task through an init script
// (resources/dependencies), so no project file changes; a Flutter app also gets `flutter pub outdated`. A newer version
// makes the build unstable; a report that cannot be made fails it.
//
// With upgrade, the job then applies the report to gradle/libs.versions.toml and the Gradle wrapper (upgrade.py),
// runs the project's CI Gradle tasks (the same gradleTasks, maxWorkers, kotlinInProcess and memoryGb as its androidCi
// job) and, when they pass, commits the changed files as Jenkins and pushes them to the branch, where the project's CI runs.
// When they fail, the items are tried one at a time, each on top of those that passed, and the last set that passed is
// pushed. Nothing is pushed that the tasks did not pass with, and a push that is not a fast-forward is refused. Nothing
// is signed or uploaded. See docs/jobs.md.

def call(Map cfg) {
    def config = dependencyUpdatesConfig(cfg)
    def state = [summary: 0]

    pipeline {
        agent { label 'ssh-agent-with-docker' }

        options {
            timestamps()
            disableConcurrentBuilds()
            skipDefaultCheckout()
            timeout(time: 180, unit: 'MINUTES')
            buildDiscarder(logRotator(numToKeepStr: '26', artifactNumToKeepStr: '26'))
        }

        triggers {
            cron('H H(1-5) * * 6')
        }

        stages {
            stage('Checkout') {
                steps {
                    deleteDir()
                    dir('source') {
                        git branch: config.branch, credentialsId: 'vault-github-ssh', poll: false, changelog: false,
                                url: "git@github.com:maksonlee/${config.repo}.git"
                    }
                    script {
                        def commit = sh(returnStdout: true, script: 'git -C source rev-parse HEAD').trim()
                        currentBuild.description = "${config.repo} ${config.branch} ${commit.take(12)}"
                        ['versions.init.gradle.kts', 'gradle-updates.sh', 'flutter-updates.sh', 'summarize.py', 'upgrade.py',
                         'commit.sh'].each { name ->
                            writeFile file: "tools/${name}", text: libraryResource("dependencies/${name}")
                        }
                        writeFile file: 'tools/ci-gradle.sh', text: libraryResource('android/ci/gradle.sh')
                        sh 'mkdir -p reports android-user-home'
                        writeFile file: 'reports/source.txt',
                                text: "Repository: maksonlee/${config.repo}\nBranch: ${config.branch}\nCommit: ${commit}\n"
                    }
                }
            }

            stage('List newer versions') {
                steps {
                    script {
                        if (config.flutter) {
                            dependencyUpdatesFlutter(config)
                        } else {
                            dependencyUpdatesGradle(config)
                        }
                    }
                }
            }

            stage('Summary') {
                steps {
                    script {
                        def status = sh(returnStatus: true,
                                script: 'python3 -I tools/summarize.py reports' + (config.flutter ? ' --flutter' : ''))
                        if (fileExists('reports/description.txt')) {
                            currentBuild.description += ': ' + readFile('reports/description.txt').trim()
                        }
                        if (status != 0 && status != 1) {
                            error('The dependency report is missing or unreadable')
                        }
                        state.summary = status
                        if (status == 1 && !config.upgrade) {
                            unstable('Newer versions are available: see the summary above and reports/summary.md')
                        }
                    }
                }
            }

            stage('Upgrade') {
                when {
                    expression { return config.upgrade && state.summary == 1 }
                }
                steps {
                    script {
                        dependencyUpgrade(config)
                    }
                }
            }
        }

        post {
            always {
                archiveArtifacts artifacts: 'reports/**', allowEmptyArchive: true
            }
            cleanup {
                cleanWs(deleteDirs: true, notFailBuild: true)
            }
        }
    }
}

def dependencyUpdatesConfig(Map cfg) {
    def upgrade = cfg.upgrade ? [
        gradleTasks    : (cfg.upgrade.gradleTasks ?: []) as List,
        maxWorkers     : cfg.upgrade.maxWorkers,
        kotlinInProcess: cfg.upgrade.kotlinInProcess == true,
        memoryGb       : (cfg.upgrade.memoryGb ?: 6) as int
    ] : null
    def config = [
        repo         : cfg.repo as String,
        branch       : (cfg.branch ?: 'main') as String,
        flutter      : cfg.flutter == true,
        gradleDir    : (cfg.gradleDir ?: '.') as String,
        image        : (cfg.image ?: '') as String,
        insideArgs   : (cfg.insideArgs ?: []) as List,
        prepareScript: (cfg.prepareScript ?: '') as String,
        upgrade      : upgrade
    ]
    if (!(config.repo ==~ /^[A-Za-z0-9._-]+$/)) {
        error "dependencyUpdates: invalid repo '${config.repo}'"
    }
    if (!(config.branch ==~ /^[A-Za-z0-9._\/-]+$/) || config.branch.contains('..')) {
        error "dependencyUpdates: invalid branch '${config.branch}'"
    }
    if (!(config.gradleDir ==~ /^[A-Za-z0-9._\/-]+$/) || config.gradleDir.contains('..') || config.gradleDir.startsWith('/')) {
        error "dependencyUpdates: invalid gradleDir '${config.gradleDir}'"
    }
    if (config.prepareScript && (!(config.prepareScript ==~ /^[A-Za-z0-9_][A-Za-z0-9_.\/-]*\.sh$/) ||
            config.prepareScript.contains('..'))) {
        error "dependencyUpdates: invalid prepareScript '${config.prepareScript}'"
    }
    if (config.flutter && (config.gradleDir != '.' || config.image || config.insideArgs || config.prepareScript)) {
        error 'dependencyUpdates: a Flutter app takes its layout, image and Flutter version from flutterAndroid'
    }
    if (upgrade) {
        if (config.flutter || config.image || config.insideArgs || config.prepareScript) {
            error 'dependencyUpdates: upgrade is for native Android projects in the standard Android image'
        }
        if (!upgrade.gradleTasks || upgrade.gradleTasks.any { !(it.toString() ==~ /^[A-Za-z0-9:_.-]+$/) }) {
            error "dependencyUpdates: upgrade needs the project's CI gradleTasks"
        }
        if (upgrade.maxWorkers != null && !(upgrade.maxWorkers.toString() ==~ /^[1-9][0-9]?$/)) {
            error "dependencyUpdates: invalid upgrade maxWorkers '${upgrade.maxWorkers}'"
        }
    }
    return config
}

// Apply the report, run the project's CI Gradle tasks on the result and, when they pass, commit and push. When they
// fail with every item, each item is tried on top of the ones that passed, and the last set that passed is committed.
def dependencyUpgrade(Map config) {
    def workspace = pwd()
    def gradleDir = config.gradleDir == '.' ? 'source' : "source/${config.gradleDir}"
    // Every attempt starts from the checked-out files.
    def apply = { String options ->
        sh 'git -C source checkout --quiet -- .'
        return sh(returnStatus: true,
                script: "python3 -I tools/upgrade.py reports '${gradleDir}' --repo-root source ${options}")
    }
    def prepared = apply('')
    if (prepared == 3) {
        currentBuild.description += ' | nothing could be upgraded automatically'
        unstable('Newer versions are available, but none could be applied automatically: see reports/upgrade.md')
        return
    }
    if (prepared != 0) {
        error('The upgrade could not be prepared: see the log above')
    }
    def count = readFile('reports/upgrade-units.txt').readLines().size()
    if (!dependencyUpgradeVerify(config, gradleDir, 'all')) {
        def kept = []
        def failed = []
        for (int i = 0; i < count; i++) {
            // With every earlier item kept, adding the last one repeats the attempt that just failed.
            if (count == 1 || (i == count - 1 && kept.size() == count - 1)) {
                failed << i
                continue
            }
            if (apply("--units ${(kept + [i]).join(',')}") != 0) {
                error('The upgrade could not be prepared: see the log above')
            }
            if (dependencyUpgradeVerify(config, gradleDir, "item-${i}")) {
                kept << i
            } else {
                failed << i
            }
        }
        def last = apply("--units=${kept.join(',')} --failed ${failed.join(',')}")
        if (!kept) {
            currentBuild.description += ' | the build or tests failed with every update, nothing pushed'
            error('The build or tests failed with every update, so nothing was committed: see reports/upgrade.md')
        }
        if (last != 0) {
            error('The upgrade could not be prepared: see the log above')
        }
    }
    dir('source') {
        withEnv(["DEPENDENCY_REPORT_DIR=${workspace}/reports"]) {
            sh "bash '${workspace}/tools/commit.sh'"
        }
        sshagent(credentials: ['vault-github-ssh']) {
            withEnv(['GIT_SSH_COMMAND=ssh -o BatchMode=yes -o StrictHostKeyChecking=yes']) {
                sh "git push origin HEAD:refs/heads/${config.branch}"
            }
        }
        def commit = sh(returnStdout: true, script: 'git rev-parse HEAD').trim()
        currentBuild.description += " | upgraded and pushed ${commit.take(12)}"
    }
    if (readFile('reports/upgrade.md').contains('Not applied')) {
        unstable('Some newer versions were not applied: see reports/upgrade.md')
    }
}

// The project's CI Gradle tasks in the androidCi image, mounts and arguments, with the network for new versions.
def dependencyUpgradeVerify(Map config, String gradleDir, String attempt) {
    def cache = '/home/administrator/jenkins/android-cache'
    def workspace = pwd()
    def androidUserHome = "${workspace}/android-user-home"
    def args = buildContainer.resourceArgs(config.upgrade.memoryGb) + [
        "--mount type=bind,src=${cache}/gradle,dst=/home/ubuntu/.gradle",
        "--mount type=bind,src=${cache}/flutter-android-sdk,dst=/home/ubuntu/Android,readonly",
        "--mount 'type=bind,src=/home/administrator/.android/debug.keystore,dst=${androidUserHome}/debug.keystore,readonly'"
    ]
    def gradleArgs = config.upgrade.gradleTasks + ['--continue', '--console=plain', '--no-daemon']
    if (config.upgrade.maxWorkers != null) {
        gradleArgs << "--max-workers=${config.upgrade.maxWorkers}"
    }
    if (config.upgrade.kotlinInProcess) {
        gradleArgs << '-Pkotlin.compiler.execution.strategy=in-process'
    }
    def status = 1
    docker.image(buildImages.android()).inside(args.join(' ')) {
        withEnv([
            'GRADLE_USER_HOME=/home/ubuntu/.gradle',
            "ANDROID_USER_HOME=${androidUserHome}",
            'NATIVE_ANDROID_GRADLE_ARGS=' + gradleArgs.join('\n')
        ]) {
            dir(gradleDir) {
                status = sh(returnStatus: true,
                        script: "#!/bin/bash\nset -o pipefail\nbash '${workspace}/tools/ci-gradle.sh' 2>&1 | tee '${workspace}/reports/verify-${attempt}.log'")
            }
        }
    }
    return status == 0
}

// Native Android: the project's Gradle directory in the Android image (or the project's own), with the Gradle cache
// and the worker's Android SDK, read-only, as androidCi mounts them.
def dependencyUpdatesGradle(Map config) {
    def cache = '/home/administrator/jenkins/android-cache'
    def args = buildContainer.resourceArgs() + [
        "--mount type=bind,src=${cache}/gradle,dst=/home/ubuntu/.gradle",
        "--mount type=bind,src=${cache}/flutter-android-sdk,dst=/home/ubuntu/Android,readonly"
    ] + config.insideArgs
    def workspace = pwd()
    docker.image(config.image ?: buildImages.android()).inside(args.join(' ')) {
        withEnv([
            'GRADLE_USER_HOME=/home/ubuntu/.gradle',
            "ANDROID_USER_HOME=${workspace}/android-user-home",
            "DEPENDENCY_REPORT_DIR=${workspace}/reports",
            "DEPENDENCY_INIT_SCRIPT=${workspace}/tools/versions.init.gradle.kts"
        ]) {
            dir('source') {
                if (config.prepareScript) {
                    sh "bash '${config.prepareScript}'"
                }
                dir(config.gradleDir) {
                    sh "bash '${workspace}/tools/gradle-updates.sh'"
                }
            }
        }
    }
}

// Flutter: the layout, Flutter version (.fvmrc), image and caches the flutterCi job uses.
def dependencyUpdatesFlutter(Map config) {
    flutterAndroid.setEnvironment(flutterAndroid.config([repo: config.repo, branch: config.branch], 'dependencyUpdates'))
    flutterAndroid.resolveProject()
    flutterAndroid.fetchImage()
    def flutterCache = env.FLUTTER_CACHE_ROOT
    def androidCache = env.ANDROID_CACHE_ROOT
    def args = buildContainer.resourceArgs() + [
        '-e HOME=/home/ubuntu',
        '-e ANDROID_HOME=/home/ubuntu/Android',
        '-e ANDROID_SDK_ROOT=/home/ubuntu/Android',
        '-e FVM_CACHE_PATH=/home/ubuntu/fvm',
        '-e PUB_CACHE=/home/ubuntu/pub-cache',
        "-v ${androidCache}/flutter-android-sdk:/home/ubuntu/Android",
        "-v ${flutterCache}/fvm:/home/ubuntu/fvm",
        "-v ${androidCache}/gradle:/home/ubuntu/.gradle",
        "-v ${flutterCache}/pub-cache:/home/ubuntu/pub-cache"
    ]
    def workspace = pwd()
    docker.image(env.FLUTTER_IMAGE).inside(args.join(' ')) {
        withEnv([
            'HOME=/home/ubuntu',
            "DEPENDENCY_REPORT_DIR=${workspace}/reports",
            "DEPENDENCY_INIT_SCRIPT=${workspace}/tools/versions.init.gradle.kts",
            "DEPENDENCY_GRADLE_SCRIPT=${workspace}/tools/gradle-updates.sh"
        ]) {
            dir(flutterAndroid.projectBase()) {
                sh "bash '${workspace}/tools/flutter-updates.sh'"
            }
        }
    }
}
