// Weekly report of newer dependency versions for one Android or Flutter app, called from the project's thin
// Jenkinsfile at Jenkinsfile/<type>/<repo>/dependencies/Jenkinsfile:
//
//     dependencyUpdates(repo: 'beepbeep', branch: 'master')
//     dependencyUpdates(repo: 'termstay', gradleDir: 'apps/termstay-android')
//     dependencyUpdates(repo: 'share-notes', branch: 'master', flutter: true)
//
// It checks out the branch tip and runs the Gradle Versions Plugin's dependencyUpdates task through an init script
// (resources/dependencies), so no project file changes; a Flutter app also gets `flutter pub outdated`. Nothing is
// built, signed, committed or uploaded, and no credential other than the checkout key is read. A newer version makes
// the build unstable; a report that cannot be made fails it. See docs/jobs.md.

def call(Map cfg) {
    def config = dependencyUpdatesConfig(cfg)

    pipeline {
        agent { label 'ssh-agent-with-docker' }

        options {
            timestamps()
            disableConcurrentBuilds()
            skipDefaultCheckout()
            timeout(time: 45, unit: 'MINUTES')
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
                        ['versions.init.gradle.kts', 'gradle-updates.sh', 'flutter-updates.sh', 'summarize.py'].each { name ->
                            writeFile file: "tools/${name}", text: libraryResource("dependencies/${name}")
                        }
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
                        if (status == 1) {
                            unstable('Newer versions are available: see the summary above and reports/summary.md')
                        } else if (status != 0) {
                            error('The dependency report is missing or unreadable')
                        }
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
    def config = [
        repo         : cfg.repo as String,
        branch       : (cfg.branch ?: 'main') as String,
        flutter      : cfg.flutter == true,
        gradleDir    : (cfg.gradleDir ?: '.') as String,
        image        : (cfg.image ?: '') as String,
        insideArgs   : (cfg.insideArgs ?: []) as List,
        prepareScript: (cfg.prepareScript ?: '') as String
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
    return config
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
