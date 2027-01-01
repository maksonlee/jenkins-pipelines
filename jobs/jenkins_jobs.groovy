// Job DSL definitions for the per-project Jenkins jobs, applied by admin/seed-jobs with ignoreExisting: true.
//
// Each entry creates the project folder and one Pipeline-from-SCM job per role. Every job loads
// Jenkinsfile/<folder>/<role>/Jenkinsfile from this repository's main branch with a lightweight checkout; the
// Jenkinsfile owns parameters, triggers, options and retention. The seed only creates missing folders and jobs and
// never updates existing ones, because a Job DSL update replaces config.xml and would drop the Jenkinsfile's
// parameters and triggers until the next build. Never declare the top-level folders (android, flutter, web, ...):
// they hold folder-scoped credentials that a regenerated config would delete. Removing an entry never deletes a job.
// The file ends with the dependencies list view. See docs/jobs.md.

def projects = [
    [folder: 'android/beepbeep', roles: ['ci', 'release', 'dependencies'], repo: 'beepbeep', type: 'android'],
    [folder: 'android/bluetoothfinder', roles: ['ci', 'release', 'dependencies'], repo: 'bluetoothfinder', type: 'android'],
    [folder: 'android/float-level', roles: ['ci', 'release', 'dependencies'], repo: 'float-level', type: 'android'],
    [folder: 'android/headshot-maker-android', roles: ['ci', 'release', 'dependencies'], repo: 'headshot-maker-android', type: 'android'],
    [folder: 'android/ijing-learning', roles: ['ci', 'release', 'dependencies'], repo: 'ijing-learning', type: 'android'],
    [folder: 'android/taiwandrive', roles: ['ci', 'release', 'dependencies'], repo: 'taiwandrive', type: 'android'],
    [folder: 'android/taiwan-weather', roles: ['ci', 'release', 'dependencies'], repo: 'taiwan-weather', type: 'android'],
    [folder: 'android/chinese-almanac', roles: ['ci', 'release', 'dependencies'], repo: 'chinese-almanac', type: 'android'],
    [folder: 'android/gst-stream-wall', roles: ['ci', 'release', 'dependencies'], repo: 'gst-stream-wall', type: 'android'],
    [folder: 'android/learn-chess', roles: ['ci', 'release', 'dependencies'], repo: 'learn-chess', type: 'android'],
    [folder: 'android/learn-go-board-game', roles: ['ci', 'release', 'dependencies'], repo: 'learn-go-board-game', type: 'android'],
    [folder: 'android/cloud-cost-widgets', roles: ['ci', 'release', 'dependencies'], repo: 'cloud-cost-widgets', type: 'android'],
    [folder: 'android/veil-android', roles: ['ci', 'release', 'dependencies'], repo: 'veil-android', type: 'android'],
    [folder: 'android/termstay', roles: ['ci', 'release', 'dependencies'], repo: 'termstay', type: 'android'],
    [folder: 'android/phone-activity-observer', roles: ['ci', 'release', 'dependencies'], repo: 'phone-activity-observer', type: 'android'],
    [folder: 'flutter/taiwan-bus-app', roles: ['ci', 'release', 'dependencies'], repo: 'taiwan-bus-app', type: 'flutter'],
    [folder: 'flutter/share-notes', roles: ['ci', 'release', 'dependencies'], repo: 'share-notes', type: 'flutter'],
    [folder: 'flutter/classic-calculator', roles: ['ci', 'release', 'dependencies'], repo: 'classic-calculator', type: 'flutter'],
    [folder: 'flutter/kids-calculator', roles: ['ci', 'release', 'dependencies'], repo: 'kids-calculator', type: 'flutter'],
    [folder: 'web/calvinlee-portal', roles: ['ci'], repo: 'calvinlee-portal', type: 'web'],
    [folder: 'web/maksonlee-docs', roles: ['ci'], repo: 'maksonlee-docs', type: 'web'],
    [folder: 'web/readerplay', roles: ['ci'], repo: 'readerplay', type: 'web'],
    [folder: 'web/hongyu-portal', roles: ['ci'], repo: 'hongyu-portal', type: 'web'],
    [folder: 'web/veil-backend', roles: ['ci'], repo: 'veil-backend', type: 'web'],
    [folder: 'web/ip-location', roles: ['ci', 'release'], repo: 'ip-location', type: 'web'],
    [folder: 'web/taiwan-weather', roles: ['ci'], repo: 'taiwan-weather', type: 'web'],
    [folder: 'web/thingsboard', roles: ['release'], repo: 'thingsboard', type: 'web'],
    [folder: 'web/piano-practice', roles: ['ci'], repo: 'piano-practice', type: 'web'],
    [folder: 'web/typing-practice', roles: ['ci'], repo: 'typing-practice', type: 'web'],
    // The folder only: its deploy job is a standalone job below, and the Android app lives in flutter/share-notes.
    [folder: 'web/share-notes', roles: [], repo: 'share-notes', type: 'web'],
    [folder: 'infra/homelab-ansible', roles: ['ci', 'check'], repo: 'homelab-ansible', type: 'infra'],
]

def descriptions = [
    'android/ci'    : 'Debug CI for maksonlee/%s: unit tests, debug lint, debug and instrumentation APKs with SHA256SUMS. Triggered by GitHub pushes; uses no release signing material.',
    'android/release': 'Manual Google Play release for maksonlee/%s: release-branch commit only, tests and lint, signed AAB verification, then a manual approval before the verified AAB is uploaded.',
    'flutter/ci'    : 'CI for maksonlee/%s: quality gates and a debug AAB uploaded to Artifactory snapshots. Triggered by GitHub pushes; uses no release signing material.',
    'web/ci'        : 'CI for maksonlee/%s: the repository\'s tests in a container without network access. Triggered by GitHub pushes.',
    'web/release'   : 'Manual release for maksonlee/%s: builds and smoke-tests a Linux release archive.',
    'flutter/release': 'Manual Google Play release for maksonlee/%s: release-branch commit only, quality gates, signed release AAB, then a manual approval before any Play access.',
    'android/dependencies': 'Weekly report of newer library, plugin and Gradle versions for maksonlee/%s, from the Gradle Versions Plugin through an init script; a newer version makes the build unstable. When the Jenkinsfile sets upgrade, the job applies the newer versions it can to the version catalog and Gradle wrapper, runs the CI Gradle tasks and pushes the change when they pass.',
    'flutter/dependencies': 'Weekly report of newer Dart packages (flutter pub outdated) and Android library, plugin and Gradle versions (Gradle Versions Plugin) for maksonlee/%s. Changes nothing; a newer version makes the build unstable.',
    'infra/ci'      : 'CI for maksonlee/%s: the unit tests and a syntax check of every playbook in a container without network access, reading no secret and connecting to no host. Polls the repository every ten minutes.',
    'infra/check'   : 'Weekly check of every host against maksonlee/%s main: the managed playbooks in check mode, without --diff. Nothing to change is a success; a host that differs makes the build unstable.',
]

// Jobs with their own Jenkinsfile instead of androidRelease or flutterRelease.
def jobDescriptions = [
    'web/ip-location/ci': 'Rust and browser checks for the reviewed IP Location default branch, triggered by GitHub pushes.',
    'web/ip-location/release': 'Manual Linux arm64 IP Location release. Builds, smoke-tests, archives and fingerprints a release bundle.',
    'web/taiwan-weather/ci': 'Rust publisher tests and a verified Linux ARM64 release archive for maksonlee/taiwan-weather. Triggered by GitHub pushes.',
    'web/thingsboard/release': 'Manual ThingsBoard Debian release from an exact upstream tag and a reviewed source patch. Builds and tests the application and archives the verified package and source identity.',
    'android/veil-android/release': 'Manual Google Play release for maksonlee/veil-android with its own Jenkinsfile: unsigned bundle, signing outside Gradle, verification, then a manual approval before the upload.',
    'android/termstay/release': 'Manual Google Play release for the Android client of maksonlee/termstay with its own Jenkinsfile: the repository release script builds and signs, then a manual approval before it publishes.',
    'web/piano-practice/ci': 'CI for maksonlee/piano-practice: builds and tests the site and archives the release bundle. Triggered by GitHub pushes.',
    'web/typing-practice/ci': 'CI for maksonlee/typing-practice: dependencies with network access, then the typecheck, unit tests, production build and browser tests in a container without it. Triggered by GitHub pushes.',
    'android/termstay/ci': 'CI for the Android client of maksonlee/termstay with its own Jenkinsfile: the repository\'s setup script and tool/build-android.ps1 -Abi x86_64 (native library, WebView page, debug APK and lint) with the repository\'s own toolchains. Triggered by GitHub pushes; uses no signing material.',
    'android/veil-android/ci': 'CI for maksonlee/veil-android with its own Jenkinsfile: the documented full gate (checks, debug lint, debug, unsigned release and instrumentation APKs) with the Rust toolchain its native crate requires. Triggered by GitHub pushes; uses no signing material.',
    'android/gst-stream-wall/ci': 'CI for maksonlee/gst-stream-wall with its own Jenkinsfile: unit tests, debug lint and the shell debug APK in the release job\'s image and Rust toolchain. Triggered by GitHub pushes; uses no release signing material.',
    'android/cloud-cost-widgets/release': 'Manual Google Play release for maksonlee/cloud-cost-widgets with its own Jenkinsfile: alpha-status reads the Play state, internal-preflight builds and verifies a signed phone or Wear OS bundle, internal-submit uploads the bundle of an approved preflight build to Internal testing, and production-submit promotes the bundles already on Internal testing to Production after approval.',
]

// Jobs outside the per-project layout, listed so that a rebuilt Jenkins gets them back. Their top-level folders
// (admin, unity, web, backstage, artifactory) are not declared here and must exist before the seed runs.
def standaloneJobs = [
    [job: 'admin/pipelines-ci', description: 'Offline checks of maksonlee/jenkins-pipelines after every push to main: Python tests and a Groovy syntax check of the library, the Job DSL and all Jenkinsfiles.'],
    [job: 'android/bluetoothfinder/validate', description: 'Complete validation of every pushed revision of maksonlee/bluetoothfinder 2.x with the phones of the agent and the emulators. Triggered by GitHub pushes, one build for each. Green only for a complete pass; unstable when something could not run. Uses no signing material and no microphone.'],
    [job: 'unity/math-runner-android-build-in-docker', description: 'Builds, verifies, archives and fingerprints the signed Math Runner Android App Bundle in the sealed Unity worker image.'],
    [job: 'unity/math-runner-play-internal', description: 'Publishes a verified Math Runner AAB from the build job to Google Play Internal testing after a manual approval.'],
    [job: 'web/calvinlee-portal/deploy', description: 'Manual deployment of maksonlee/calvinlee-portal to its origin: verify-only, stage-only or activate-production.'],
    [job: 'web/piano-practice/deploy', description: 'Manual deployment of a piano-practice CI release bundle to the piano-practice origin: verify-only, stage-only or activate-production.'],
    [job: 'web/ip-location/deploy', description: 'Manual IP Location deployment of a verified ARM64 release artifact after approval.'],
    [job: 'web/taiwan-weather/deploy', description: 'Manual Taiwan Weather deployment of an exact successful CI artifact after approval.'],
    [job: 'web/thingsboard/deploy', description: 'Manual ThingsBoard deployment of a verified Debian package to the production origin after approval.'],
    [job: 'backstage/homelab-backstage-main-ci', description: 'CI for maksonlee/homelab-backstage: builds the image and pushes it to Harbor. Triggered by GitHub pushes.'],
    [job: 'web/hongyu-portal/deploy', description: 'Manual deployment of maksonlee/hongyu-portal to its origin: verify-only, stage-only or activate-production.'],
    [job: 'web/share-notes/deploy', description: 'Manual deployment of the maksonlee/share-notes web app to its origin: verify-only, stage-only or activate-production.'],
    [job: 'web/veil-backend/deploy', description: 'Manual deployment of the maksonlee/veil-backend server binary to its origin: verify-only, stage-only or activate-production.'],
    [job: 'web/maksonlee-docs/deploy', description: 'Manual deployment of the maksonlee/maksonlee-docs guides to their origin with verify-only, stage-only or activate-production.'],
    [job: 'web/readerplay/deploy', description: 'Manual deployment of maksonlee/readerplay to its origin: verify-only, stage-only or activate-production.'],
    [job: 'web/typing-practice/deploy', description: 'Manual deployment of maksonlee/typing-practice to its origin: verify-only, stage-only or activate-production.'],
    [job: 'android/taiwandrive/publisher-health', description: 'Daily read-only check of the TaiwanDrive data updates from outside the update server: the public signed index (age, source checks, the files of the current pack) and the health record of the server. A problem fails the build.'],
    [job: 'android/phone-activity-observer/alpha-release', description: 'Manual Google Play Closed testing Alpha release of A Eye: signed and verified bundle and same-commit listing after approval.'],
    [job: 'android/phone-activity-observer/internal-release', description: 'Manual Google Play Internal testing release of Phone Recap: signed and verified bundle and same-commit release notes after approval.'],
    [job: 'flutter/taiwan-bus-app/backend-deploy', description: 'Manual deployment of the maksonlee/taiwan-bus-app backend to its home host: verify-only or deploy-production, which runs the repository deploy script after an approval.'],
    [job: 'artifactory/artifactory-cleanup', description: 'Weekly cleanup of the Artifactory android-snapshots repository: every app keeps its newest version folders.'],
]

def pipelineFromScm = { String name, String text ->
    pipelineJob(name) {
        description(text)
        definition {
            cpsScm {
                scm {
                    git {
                        remote {
                            url('git@github.com:maksonlee/jenkins-pipelines.git')
                            credentials('vault-github-ssh')
                        }
                        branch('*/main')
                    }
                }
                scriptPath("Jenkinsfile/${name}/Jenkinsfile")
                lightweight(true)
            }
        }
    }
}

projects.each { project ->
    folder(project.folder) {
        description("Jenkins jobs for maksonlee/${project.repo}.")
    }
    project.roles.each { role ->
        def name = "${project.folder}/${role}"
        pipelineFromScm(name, jobDescriptions[name] ?: String.format(descriptions["${project.type}/${role}"], project.repo))
    }
}

standaloneJobs.each { standalone ->
    pipelineFromScm(standalone.job, standalone.description)
}

// One page with every app's dependency report. Like a job, the seed creates the view once and never updates it, so
// edit it in Jenkins and keep this definition in step. The pattern picks up a new app's dependencies job by itself.
listView('dependencies') {
    description('Weekly dependency reports of the Android and Flutter apps. Yellow (unstable): newer versions that were not applied, listed in summary.md (and upgrade.md when the job upgrades). Red: the report or the upgrade failed and nothing was pushed.')
    recurse(true)
    jobs {
        regex('(android|flutter)/[^/]+/dependencies')
    }
    columns {
        status()
        name()
        lastSuccess()
        lastFailure()
        lastDuration()
        buildButton()
    }
}
