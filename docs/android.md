# Native Android jobs

## `androidCi`: `android/<repo>/ci`

```groovy
@Library('jenkins-shared-lib') _

androidCi(
    repo: 'beepbeep',
    branch: 'master',                                   // default main
    gradleTasks: [
        ':app:testDebugUnitTest', ':app:testDebugPages', ':app:lintDebug', ':app:assembleDebug',
        ':app:assembleDebugAndroidTest'
    ],
    memoryGb: 8,                                        // default 6
    debugApkModules: ['app'],
    androidTestModules: ['app'],
    lintModules: ['app'],
    unitTestTasks: ['app': ['testDebugUnitTest', 'testDebugPages']]
)
```

**Build.** The job checks out the tip of the branch and verifies that the checkout is that fetched tip and clean.
It then runs `./gradlew <gradleTasks> --continue --console=plain --no-daemon` in `buildImages.android()`:

- The image runs with the shared container limits, the Gradle cache, and the worker's Android SDK mounted read-only
  from `/home/administrator/jenkins/android-cache`.
- `--max-workers` is added only when `maxWorkers` is set; otherwise the project's `gradle.properties` decides.
- `kotlinInProcess: true` adds `-Pkotlin.compiler.execution.strategy=in-process`. Kotlin then compiles inside the
  Gradle process, without a separate Kotlin daemon that inherits the Gradle heap, so a project with a large Gradle
  heap stays within the container's 6 GB limit. The project's own settings are unchanged.
- `memoryGb: 8` raises the container's memory limit for one project, from 6 to 10 GB; its `dependencies` job takes the
  same value in `upgrade`. The projects with page tests (`:app:testDebugPages`, whole pages drawn by Robolectric) use
  it, because these tests are a third large JVM beside Gradle and Kotlin.
- `gradleProperties: [name: 'value']` adds `-Pname=value`, for example to build a test package of its own. Names that
  start with `signing` are refused.
- Android user home is a writable directory in the workspace, with the worker's `debug.keystore` mounted
  read-only.
- No release signing material, Play credentials or Artifactory upload is involved.

Projects use AGP's standard debug signing config and output paths. A project with a root aggregate task can list
only that task, for example `nativeAndroidCi`; learn-chess and cloud-cost-widgets do.

**Evidence.** Each listed output is copied into `evidence/` and archived:

- `junit/<module>/` from `<module>/build/test-results/<task>/*.xml`, for each `unitTestTasks` entry.
  An entry names one task, or a list of tasks whose test classes differ.
- `lint/<module>/` from `<module>/build/reports/lint-results-debug.{xml,html,sarif,txt}`; the XML report is required.
- `apk/debug/<module>/` from `<module>/build/outputs/apk/debug/*.apk`.
- `apk/androidTest/<module>/` from `<module>/build/outputs/apk/androidTest/debug/*.apk`.

`flatAppEvidence: true` drops the `<module>/` level. `SHA256SUMS` lists every APK; run `sha256sum --check SHA256SUMS`
inside the downloaded evidence. `source-commit.txt` and `build.txt` record the commit, image and Gradle exit. A
build fails when Gradle succeeds without every configured output. A failed build still archives what it produced.

**Python suites.** A project with Python beside its app (taiwandrive: the data pipeline, the upload server with
its deploy files, and the device scripts; learn-chess: its device runners and build summary) lists them:

```groovy
    pythonRequirements: ['pipeline/requirements.txt', 'server/requirements.txt'],
    pythonSuites: [
        'pipeline': ['discover', '-s', 'pipeline', '-p', 'test_*.py'],                 // python -m unittest <arguments>
        'scripts': ['scripts.test_runtime_fixture', 'scripts.test_verify_indoor_devices']
    ]
```

- The stage runs before the Gradle tasks, in `buildImages.python()`. The checkout is mounted read-only, the
  requirements go into a virtual environment inside the container, and each suite runs from the repository root
  as `python -m unittest <arguments>`.
- The suites run as a named unprivileged user with the worker's user and group IDs: some tests ask for their
  user's name, and some of the tools they test refuse to run as root.
- Every suite runs. `evidence/python/<name>.log` keeps each one's output; the console shows its last lines, or the
  last 80 of a failing one.
- A failing suite fails the build. The Gradle tasks still run and leave their evidence.
- The container gets no Gradle or SDK cache, no signing material and no Docker socket. It has network access,
  which `pip` needs.

**`[skip ci]`.** With `honorSkipCi: true`, a GitHub push ends as `NOT_BUILT` when every commit since the commit
that the job's previous build checked out says `[skip ci]` or `[ci skip]` in its message. A push of code commits
under a documentation commit is therefore still built. When the previous build recorded no commit, or the branch
was rewritten so that its commit is no longer an ancestor, only the head commit's message counts. Manual builds
always run.

**Tracing (learn-chess, bluetoothfinder) and device tests (no project now).** With `trace: true`, the job also keeps the plain Gradle log, the Gradle
version, the SDK platform list and before/after checkout state. It runs `summaryScript` from the repository on
the worker, with `ANDROID_HOME` set to the SDK of the builds; a script that fails after a good build fails the job. It then
writes `run.json` and `summary.md` and archives everything as `ci-evidence.tar.gz`.

`deviceRunner` adds a device stage. No job sets it: learn-chess runs its device tests outside Jenkins and
bluetoothfinder in a job of its own (below), on phones, so a green CI job says nothing about a device. The stage:

- checks the APK hashes;
- starts the prepared CI emulator `ci-api34` (Android 34 AOSP, Pixel 2) on the owner's Windows PC, which has run
  the CI emulators since 2026-12-07, with `win-emulator` (`~/.local/bin` on the agent). `win-emulator` loads its saved
  state read-only, so it is booted in seconds and keeps nothing a build installed or changed. It renders on the
  PC's GPU, and this host reaches it through an SSH tunnel as `127.0.0.1:<port>` on its own ADB server. Where the
  PC has no prepared AVD of that name, the stage creates a disposable emulator of the same kind,
  `<repo>-ci-<build>`, and deletes it afterwards. An AVD of that pattern that a killed build left on the PC is
  removed first, and a prepared one it left running is stopped;
- falls back to the same emulator on this host's KVM, with a private ADB server and per-build Android data, when the
  PC cannot provide a booted one: `win-emulator` is missing, the PC is off or nobody is signed in, or the emulator
  does not boot. Tests that fail on the PC are not run again on this host;
- runs the repository's runner with both APKs, the emulator's serial and its AVD name;
- stops the emulator afterwards, and removes a disposable one and its data.

`device/emulator-host.txt` and the `deviceEmulator` field of `run.json` record `windows-pc` or `local-kvm`. The
runner must accept a `127.0.0.1:<port>` serial and identify the AVD by its `ro.boot.qemu.avd_name`, because the tunnel
does not carry the emulator console.

The PC needs `system-images;android-34;default;x86_64` in its SDK (`D:\Android\Sdk`); the prepared AVD is made
from that image, and `win-emulator list` marks it `=`. An emulator, system image or GPU driver update on the PC
invalidates its saved state: `win-emulator` then warns that the emulator booted from scratch, which still works and
still keeps nothing, until the state is saved again. For the fallback the worker
needs host Python 3, Java for `avdmanager`, the emulator and platform tools, and the same image in its SDK. The
device stage reports `skipped` when the APKs or the runner are missing, or when the PC has no emulator and this host
lacks the image or KVM.

## `androidRelease`: `android/<repo>/release`

```groovy
@Library('jenkins-shared-lib') _

androidRelease(
    repo: 'taiwandrive',
    packageName: 'com.maksonlee.taiwandrive',
    verifyUploadCertificate: true,                      // the signer must equal Vault certificate_sha256
    verifyTasks: [':engine:test', ':pack:test', ':app:testDebugUnitTest', ':app:lintDebug'],  // default app unit tests + debug lint
    tracks: ['alpha', 'internal', 'production'],        // PLAY_TRACK choices, first is the default; default ['internal', 'alpha', 'production']
    releaseStatuses: ['draft', 'completed', 'inProgress'],  // default ['completed', 'draft', 'inProgress']
    forbiddenPaths: ['app/src/main/assets/offline_pack.zip'],
    forbiddenAabEntry: 'offline_pack\\.zip$'
)
```

Parameters are `GIT_REF`, `PUBLISH_TO_PLAY` (default false), `PLAY_TRACK`, `PLAY_RELEASE_STATUS` and
`PLAY_ROLLOUT_FRACTION` (only with `inProgress`). The rules it shares with `flutterRelease` (tracks, staged rollout,
release notes, store listing, approvals) are in [play.md](play.md). The stages run in this order:

1. **Resolve.** `GIT_REF` must be the branch or a full commit SHA contained in `origin/<branch>`. The checkout must be
   clean and must not contain any `forbiddenPaths`. This is checked before any signing material is read.
2. **Release notes.** `<module>/src/main/play/release-notes/` is checked with the shared rule
   ([play.md](play.md#release-notes)) before anything is built; the approval shows them.
3. **Build.** `gradleRelease(':<module>:bundleRelease', extraArgs: verifyTasks)`. Signing comes from Vault
   `secret/jenkins/mobile/shared/upload-key` (`upload_jks_b64`, `store_password`, `key_password`, `key_alias`), the upload key all
   native apps share, through the `SIGNING_*` environment variables. An app registered in Play with its own key sets
   `keystoreVaultPath`. `passSigningProperties: true` would also pass them as
   `-Psigning.*` Gradle properties, which put the passwords on the Gradle command line; no project uses it.
4. **Verify.** On the agent (`androidBundle.verify`, which the veil-android and termstay release jobs also call):
   - the AAB must be the only bundle in its directory, and bundletool 1.18.3 (checked against its pinned SHA-256)
     validates it;
   - the manifest package must equal `packageName`, and its versionCode and versionName are recorded in
     `release-manifest.txt`;
   - strict `jarsigner -verify` must pass with no unsigned entries;
   - the signer certificate SHA-256 is recorded as `signerSha256` and shown in the approval input. With
     `verifyUploadCertificate: true` it must also equal Vault `certificate_sha256`. Without it, Google Play checks
     the upload key when the AAB is uploaded. Fingerprints are never written to this public repository;
   - no entry may match `forbiddenAabEntry`.

   The AAB, its `.sha256`, the signature report, the manifest summary and the bundletool output are archived and
   fingerprinted.
5. **Approve** (only with `PUBLISH_TO_PLAY`). The input names the package, version, commit, AAB SHA-256, signer, track,
   status and, for `inProgress`, the rollout fraction, and shows the release notes. It times out after 60 minutes.
6. **Publish.** The verified AAB is checked against its recorded SHA-256 and staged alone in
   `<module>/build/outputs/play-publication`. Then the `playUpload` step reads
   `secret/jenkins/mobile/shared/play-service` and runs the shared Play tools in `resources/play`, the same step
   the Flutter releases and veil-android use:
   - `play_version_preflight.py` refuses a version code that is not above every bundle already uploaded;
   - `release_notes.py` takes each language's `<track>.txt`, or `default.txt`, from
     `<module>/src/main/play/release-notes`;
   - `play_upload.py` checks the bundle against the approved SHA-256 and, in one edit, uploads it, sets the track
     release with those notes and the chosen status, and commits.

   Gradle Play Publisher is no longer used for the upload (2026-11-25), so a project's `play {}` block does not
   affect what the job sends. A project may keep the plugin for its own local use.

`approvalNote` appends one fixed sentence to the approval message. `learn-go-board-game` uses it to warn that an
upload replaces a release that is still in review, which the job cannot detect.

`verifyInternalDraft: true` requires `tracks: ['internal']` and `releaseStatuses: ['draft']`. The A Eye release job
uses this mode for its first draft. In the upload edit it requires empty tracks and no APKs. The bundle inventory
must be empty or contain only the exact approved version and SHA-256, which it reuses. The job updates the title
and descriptions in the configured locales, preserving other listing fields, existing images and app details.
It validates the edit and commits the `draft` with `changesInReviewBehavior=ERROR_IF_IN_REVIEW`. Google rejects
`changesNotSentForReview` for this new app. A separate edit confirms the version, AAB SHA-256, localized release
notes and updated listing text, then the job discards the read edit.

`verifyInitialListing: true` also updates the app details and checks the approved image sets in
that draft edit. It checks the details and image hashes again in the read edit. An existing image
set that differs from the approved files causes validation to stop without committing.

`verifyInternalUpdate: true` requires the Internal track, completed status for publication, the
verified upload signer and store listing files. The approval asks for the preceding Internal
version code and AAB SHA-256 from its verified Play receipt. The update checks that exact
predecessor in the upload edit and allows its status to be `draft` or `completed`. The update writes
only the Internal track. The signed candidate must have a new version code. The upload uses
the Play files from the approved commit, checks the existing listing text, app details and other
configured graphic sets, and replaces only the phone screenshot sets that differ. It includes the
approved release notes for every listing locale.

`updateInternalDescriptions: true` adds the listing descriptions to that update. No job enables it now: Taiwan
Weather used it for its Internal releases up to 1.0.9. Its approval covers the `en-US` and `zh-TW`
short and full descriptions and phone screenshots in the same commit. The approval also requires
`PREVIOUS_INTERNAL_LISTING_SHA256` from the verified predecessor's listing files. In the upload edit,
the job compares that hash with the live titles and descriptions and requires the approved titles to
match the candidate. It patches only descriptions that differ and checks the resulting listings,
including their existing promotional video URLs, before commit and again in the fresh read edit.

Compute the predecessor listing hash from that release's verified app checkout. Use the normalized
listing parser, then encode the language-to-fields mapping as compact, sorted-key UTF-8 JSON without
escaping non-ASCII characters. Run this from the pipeline repository root with the predecessor's
Play metadata directory as the argument.

```bash
python3 -B - /path/to/verified-app/app/src/main/play <<'PY'
from pathlib import Path
import sys

sys.path.insert(0, str(Path('resources/play').resolve()))
from play_upload import listing_text, listing_text_sha256

listings = Path(sys.argv[1]) / 'listings'
print(listing_text_sha256({locale: listing_text(listings / locale) for locale in ('en-US', 'zh-TW')}))
PY
```

The Internal update records the other tracks with releases when it opens the edit. It validates the
edit and checks those tracks again before committing with `ERROR_IF_IN_REVIEW`. A change to another
track or a rejected commit stops the job. A successful edit may send other queued app changes for
review. A fresh read edit checks the other tracks again and verifies the sole Internal release, its
completed status, bundle hash, notes, listing and image hashes. Earlier bundles can remain in the
bundle inventory. The readback does not establish the result of any Google review or delivery to a tester.

For a verified Internal update, select `PLAY_TRACK=internal` and `PLAY_RELEASE_STATUS=completed` for an
approved upload. If Jenkins still shows only the previous choices after changing a
job definition, first verify the chosen commit with `PUBLISH_TO_PLAY=false` and an existing
choice. The verification run refreshes the job choices and does not contact Play.

Projects with `dataSafetyPath` and `privacyPolicyUrl` offer `PLAY_TRACK=data-safety` for an
independent declaration. The job validates and archives the CSV from `GIT_REF` and checks the
public HTTPS privacy page. With `PUBLISH_TO_PLAY=true` a separate approval identifies the package,
commit and CSV SHA-256 before sending the declaration to the Google Play API.

With `publishListingsWithRelease: true` the same edit also carries the store listing from that commit
([play.md](play.md#store-listing)), except that the verified Internal draft mode keeps existing images. Such a
project also offers `PLAY_TRACK=store-listing`, the store listing alone ([play.md](play.md#store-listing-alone)),
unless it uses `verifyInternalDraft`, `verifyInternalUpdate` or `saveDefaultListing`, which keep their own `listing`
and `default-listing` operations.

`PLAY_RELEASE_STATUS=inProgress` is a staged rollout ([play.md](play.md#staged-rollout)). The guarded Internal modes
and the Default listing statuses do not accept it.

## Complete validation of every push (bluetoothfinder)

`android/bluetoothfinder/validate` uses `androidValidation` (`vars/androidValidation.groovy`, scripts in
`resources/android/validation/`). The `ci` job beside it stays the quick answer to a push. The validation runs the same
Gradle tasks in the same container and then the project's `tool/test/run_all_tests.sh --full` with the devices of the
agent.

- **Every push has a build of its own.** The job has `githubPush()` and no `disableConcurrentBuilds()`, which would
  merge the pushes that wait into one build. A build starts with the push, waits for the executor, and then checks out
  the newest commit that was on the branch when it started, not the branch as it is by then. GitHub's push trigger does
  not hand over the SHA, so the choice goes by the committer time: a commit that was made before an earlier push but
  pushed after it is validated with that earlier push. A push whose commits all say `[skip ci]` ends as `NOT_BUILT`.
- **By hand.** `GIT_REF` takes the full SHA of a commit on the branch, `MODE` `full` (default) or `full-release`, where
  every phone runs the complete suite, as a release candidate needs.
- **Result.** `judge.py` reads what the run left: the revision, the mode, unchanged sources, a result for every stage
  and the SHA-256 of both APKs. Green is a complete pass only. Unstable means that something could not run, such as a
  missing phone. Red is a failure, missing or contradictory evidence, or a failed Gradle task, after which no device is
  used. `evidence/verdict.json` says why. A good exit status never replaces missing evidence.
- **Devices.** The project's tool reserves them with a lock file that every checkout, job and session of the agent
  shares, and waits for them. It prepares the phones, installs only the isolated test package and puts everything back,
  also when a build is aborted. After a build that was killed, `phone-test list` shows a phone that is still prepared.
- **The microphone check is not part of it** and no setting starts it.

The executor is busy for the whole run (about half an hour), and other builds wait meanwhile.

Setup, once: put the description of the agent's devices at the path that `deviceConfig` names, with absolute paths for
its hooks, release APKs and `lockFile` (the project's `tool/test/device_config.example.json` shows the format); push
this repository; run `admin/seed-jobs` after approving the changed Job DSL script; start the new job once by hand, which
validates the newest commit and registers its push trigger.

## Projects

| Job | Settings |
| --- | --- |
| `android/beepbeep/{ci,release}` | branch `master`; internal (default), alpha or production; completed (default), draft or staged rollout; listing with release, or the store listing alone |
| `android/bluetoothfinder/{ci,release}` | branch `2.x`; CI also compiles and lints the release, builds the isolated test package and runs the host part of the project's validation (`tool/test/ci_host_gate.py`) as `summaryScript`; otherwise same as beepbeep |
| `android/bluetoothfinder/validate` | every push to `2.x`; the complete validation with phones and emulators, see above |
| `android/float-level/{ci,release}` | package `com.maksonlee.floatinglevel`; otherwise same as beepbeep |
| `android/headshot-maker-android/{ci,release}` | package `com.maksonlee.headshotmaker`; otherwise same as beepbeep |
| `android/ijing-learning/{ci,release}` | `main`; unit tests, debug lint and both debug APKs; signed AAB with upload certificate verification; internal (default) or alpha, completed, with the store listing from the same commit; separate Default store listing operation |
| `android/taiwandrive/{ci,release}` | engine and pack JVM tests; CI also runs the pipeline, server and script Python suites; alpha (default), internal or production; draft (default), completed or staged rollout; no store listing; no bundled offline pack; signer checked against Vault |
| `android/taiwan-weather/{ci,release}` | Standard debug outputs with in-process Kotlin. Release adds release lint, checks the signer against Vault and rejects demo resources; internal (default), alpha or production, as draft (default), completed or staged rollout, with the store listing from the same commit; the store listing alone; Data safety declaration. |
| `android/chinese-almanac/{ci,release}` | Standard debug reports and APKs with in-process Kotlin. Release adds release lint, checks the signer against Vault, and defaults to Internal draft; publication is a verified Internal update as completed that replaces the phone screenshot sets that differ. Its Default store listing has a separate metadata operation that can also replace a differing feature graphic. |
| `android/gst-stream-wall/ci` | own Jenkinsfile: unit tests, debug lint and the shell debug APK in the gst image; one Gradle worker |
| `android/termstay/ci` | own Jenkinsfile and image (Ubuntu 26.04 with the packages its DEVELOPMENT.md lists): the repository's setup script and `tool/build-android.ps1 -Abi x86_64`, with its own toolchains cached on the agent |
| `android/veil-android/ci` | own Jenkinsfile and image (Android image plus Rust 1.98.0 with four Android targets and Clippy): the native crate's `cargo test` and `cargo clippy` with warnings denied, as the repository documents them, then the documented full gate with one worker, strict dependency verification and in-process Kotlin; a build that passed archives `ci-passed.txt`, the commit it built, which only `android/veil-android/release` may copy |
| `android/learn-chess/ci` | device runners' Python tests, `nativeAndroidCi` (with the content validator's own tests and the page tests), traced evidence, honors `[skip ci]`; no device tests, which the project runs on phones |
| `android/learn-chess/release` | core, lesson and content-validator tests, app unit tests, debug lint; alpha (default), internal or production; completed (default), draft or staged rollout; bundle and release notes only; signer checked against Vault; approval warns about a release in review |
| `android/learn-go-board-game/{ci,release}` | core, lesson and content-validator tests, app unit tests, debug lint, debug APKs; release adds release lint, alpha (default), internal or production, completed (default), draft or staged rollout, bundle and release notes with the store listing from `app/src/main/play/listings` in the same edit, or that store listing alone; approval warns about a release in review |
| `android/cloud-cost-widgets/ci` | `nativeAndroidCi` for the phone and Wear OS apps; Kotlin compiled in-process |
| `android/veil-android/release` | own Jenkinsfile: the release build is unsigned and takes `VERSION_CODE` on the command line. It releases only a commit for which `CI_BUILD`, a build of `android/veil-android/ci`, archived `ci-passed.txt`, and the approval names that build. Release unit tests and release lint, then the bundle, each in its own JVM, with strict dependency verification (Gradle downloads what its cache lacks; every artifact must match its recorded SHA-256); `sign-aab.sh` signs outside Gradle with the shared upload key, and the signer must equal Vault `certificate_sha256`; `compare_bundle_entries.py` proves that only signature files were added; the repository's `scripts/verify-play-internal.py`, run with `python3 -I`, inspects the signed bytes. With `PUBLISH_TO_PLAY`, after the approval, the Flutter Play tools upload the bundle with `distribution/google-play/<locale>/release-notes-v<code>.txt` to alpha. Emulator flows and the phone check are not run. `PLAY_TRACK=listing` builds nothing and reads no signing material: the repository's `scripts/play-listing.py` lays out `distribution/google-play` (listing text, phone screenshots checked against each language's `asset-manifest.json`, contact email and website), `play_store_listing.py plan` records the plan, and with `PUBLISH_TO_PLAY`, after an approval that names the plan's SHA-256, `play_store_listing.py apply` replaces in one edit the text, screenshot sets and contact details that differ, checks that the icon, feature graphic, other languages and tracks did not change, commits for review and reads the result back from a new edit |
| `android/termstay/release` | own Jenkinsfile: runs the repository's `tool/build-android.ps1 -Release -OutputDirectory dist` in the CI image, verifies the bundle on the agent and, with `PUBLISH_TO_PLAY`, after the approval runs `-Publish -Bundle` on the same file. The script reads Vault itself, so the container gets the agent's Vault token, the `vault` binary and `termstay-cache/release.env` (the Vault address and two KV paths), a private file on the agent |
| `android/gst-stream-wall/release` | own Jenkinsfile (Rust/GStreamer image, upload, promotion and listing modes) |
| `android/cloud-cost-widgets/release` | own Jenkinsfile and Play tools (one form factor per testing release; alpha-status, internal-preflight, alpha-submit, internal-submit and production-submit modes; only alpha-status while no release is pending) |
| `android/phone-activity-observer/ci` | `main`; unit tests, debug lint, both debug APKs and merged release manifest processing |
| `android/phone-activity-observer/internal-release` | `main`; signed AAB with upload certificate verification; Internal testing only, completed, with release notes from the same commit |
| `android/phone-activity-observer/alpha-release` | `main`; signed AAB with upload certificate verification; Closed testing Alpha only, completed, with listing and release notes from the same commit |

### Phone Recap

For Internal testing, use `android/phone-activity-observer/internal-release` with a full `GIT_REF` on `main`,
`PLAY_TRACK=internal`, and `PLAY_RELEASE_STATUS=completed`. With `PUBLISH_TO_PLAY=false`, the job builds, signs,
and verifies without accessing Play. Check the package, version, commit, AAB SHA-256, and Internal testing track
in the approval. The upload includes the bundle and release notes from each locale's `internal.txt` or
`default.txt`. The job validates the edit, checks that other tracks' releases are unchanged, and stops if Google
Play reports changes already in review. After the commit, it reads back the Internal release and verifies the
approved version, bundle hash, status, and notes, along with the other tracks' releases. Confirm tester
availability in Play after submission.

Use a full `GIT_REF` on `main` and select `PLAY_TRACK=alpha` and `PLAY_RELEASE_STATUS=completed` in
`android/phone-activity-observer/alpha-release`. With `PUBLISH_TO_PLAY=false`, it builds, signs and verifies
without accessing Play. For publication, confirm no submission is pending and check the exact package, version,
commit, verified AAB digest and Closed testing track at approval. The existing `release` job serves the original
guarded Internal draft and listing workflow.

The Alpha edit includes bilingual Play listing data and uses `alpha.txt` or `default.txt` for each locale's release
notes. Listing fields apply to the app across tracks. Only the Alpha track's release is written. A successful
Play edit commit records submission; confirm Play's review and tester availability separately.

### I Ching for Beginners

Both jobs need SDK Platform 37.1 and Build Tools 36.0.0 in the worker's Android
SDK cache. CI archives the instrumentation APK with the debug APK and their
checksums for device testing.

The manual release job targets `com.maksonlee.ijinglearning`. With the default
`PUBLISH_TO_PLAY=false`, it verifies the selected commit and archives the signed
AAB and verification evidence. Publishing also requires the Play app and its
upload key registration. A release goes to the Internal track (the default) or
to `alpha`, the closed testing track, and is `completed` on either. With
`publishListingsWithRelease: true`, the upload
edit also replaces the title, descriptions and every image set of each locale in
`app/src/main/play/listings` with the files from the approved commit, like the
beepbeep release. Approval names the bundle, its release notes and that listing.

Choose `PLAY_TRACK=default-listing` and a full `GIT_REF` on `main` to prepare
the English, Traditional Chinese and Simplified Chinese listings from
`app/src/main/play/listings`. This operation does not use `PLAY_RELEASE_STATUS` and
keeps existing images. With `PUBLISH_TO_PLAY=true`, the listing approval
shows the source commit and listing plan checksum. Select the existing Play
Internal status (`draft` or `completed`) in `INTERNAL_STATUS` and provide
the version code and AAB checksum. Choose `submit` to send the listing and any
queued changes for this app for review. The job verifies the existing release
and applies the approved listing operation.

### Prepare listings for an existing Internal release

A project with `updateDraftListing: true` offers the `listing` selection in `PLAY_TRACK`. Select it
with an explicit `GIT_REF` and `PLAY_RELEASE_STATUS=draft` for a listing-only update of the existing
Internal release. The job validates and archives a JSON plan with the support email, descriptions,
and each graphic's dimensions and SHA-256. Enable `PUBLISH_TO_PLAY` to request the prepared operation.
At the first input, give the existing release's track status, verified version code and bundle
checksum, then select `validate` or `submit`. Final approval names the operation, package, source
revision, status, version, bundle checksum and listing plan checksum.

Keep the public address in `<module>/src/main/play/contact-email.txt`. An optional `contact-website.txt`
can fill the contact website when it is empty. Under each configured
listing locale, keep one RGB PNG in `graphics/feature-graphic/` and two through eight RGB PNGs in
`graphics/phone-screenshots/`, ordered by filename. The job checks both `en-US` and `zh-TW`.
It adds missing approved images in order and stops if a preexisting image set or contact email differs.
The default operation, `validate`, discards the temporary edit and opens a fresh edit to verify the
existing listings, releases, notes and artifacts. Use Play Console to save changes separately from sending
them for review. Select `submit` only when the listing and all changes queued in Play Console can be sent for
review together. The job commits edits with a listing change and asks Play to reject the edit if an
existing review is underway. A fresh edit verifies the committed listings, release data and artifacts.
Submitting for an Internal `draft` requires a single Internal release and one AAB.
The formal privacy policy declaration is managed in Play Console App content.

### Update the Chinese Almanac Default store listing

For `android/chinese-almanac/release`, choose `PLAY_TRACK=default-listing`, an explicit full `GIT_REF`
on `main`, and the status of the existing Internal release in `PLAY_RELEASE_STATUS`. The job prepares
and archives a plan for the `en-US`, `zh-TW`, and `zh-CN` variants under `app/src/main/play/listings`.
With `PUBLISH_TO_PLAY=true`, approve the package, source revision, and listing plan SHA-256, and
provide the version code and AAB SHA-256 of the verified existing Internal release.

The job sets `replaceDefaultListingGraphics: true`. Where Play already has a feature graphic or phone
screenshot set that differs from the approved files, the operation deletes that set in the edit and
uploads the approved one. The icon is never replaced: a differing icon stops the operation before
any write. Without this setting, as for I Ching for Beginners, any differing image set stops it.

The operation looks up the app's actual default locale and checks the approved release against
Play. It builds and signs no app artifacts. It validates the listing-only edit before applying
the approved operation. The default, `save`, requests to keep changes out of review. Choose
`submit` only when the current listing and any other queued Play Console changes for this app
can be sent for review together. Either operation stops if Play reports an existing review or
rejects the chosen operation. A fresh edit checks the listing and the existing release after
an accepted commit. The listing readback does not indicate Google's review decision.

Its bundle releases use `verifyInternalUpdate: true` with `publishListingsWithRelease: true`. The
approval asks for the version code and AAB SHA-256 of the preceding Internal release. The upload
edit requires Play's listing text, icons and feature graphics to match the release commit, and
replaces each phone screenshot set that differs. Change the listing text or the other graphics with
the Default store listing operation first.
