# Flutter Android jobs

Each Flutter app has `flutter/<repo>/ci` (`flutterCi`) and `flutter/<repo>/release` (`flutterRelease`):

```groovy
@Library('jenkins-shared-lib') _

flutterCi(repo: 'share-notes', branch: 'master')        // branch defaults to main
```

```groovy
@Library('jenkins-shared-lib') _

flutterRelease(
    repo: 'taiwan-bus-app',
    // Repository-root Python tests with a disposable PostGIS database; omit for apps without a backend.
    backendTests: [coverageFloor: 70, postgresDatabase: 'taiwan_bus_test']
)
```

## Project rules

- Repository: `git@github.com:maksonlee/<repo>.git`, read with `vault-github-ssh`.
- Layout: `pubspec.yaml` at the root, or `mobile/pubspec.yaml`. The Android `applicationId` comes from
  `android/app/build.gradle(.kts)` under that directory.
- Flutter version: `.fvmrc` in the Flutter directory. The fallback is 3.47.8. Versions are installed by FVM into
  `/home/administrator/jenkins/flutter-cache/fvm`, and the image itself has Android, Dart and FVM.
- Version: `version: <major.minor.patch>+<versionCode>` in `pubspec.yaml`. Releases require that form.
- Caches: `/home/administrator/jenkins/flutter-cache/{fvm,pub-cache}` and
  `/home/administrator/jenkins/android-cache/{flutter-android-sdk,gradle}`.

## Quality gates (both jobs)

**Backend tests.** With `backendTests`, the project needs `tests/` and `requirements-dev.txt` at the repository root:

- `python -m coverage run --branch -m unittest discover -s tests` runs in `buildImages.python()`, and coverage must
  reach `coverageFloor`.
- With `postgresDatabase`, a disposable `buildImages.postgis()` container is reachable through `TEST_DATABASE_URL`.

**Optional repository hooks:**

- `scripts/validate_play_metadata.py`: runs in the Python image.
- `scripts/prepare_flutter_test_fixtures.py`: runs after the Python tests with
  `--output .tmp/flutter-test-fixtures`. Only that directory is writable; the source is read-only.
- `scripts/repository_checks.sh`: the project's checks that need neither Flutter nor Gradle, such as Node and Python
  unit tests. It runs after the hooks above, with `bash` from the repository root, in `buildImages.playwright()`
  (Node, Python 3 and git; no `zip`) with the build container limits, as a named user with the agent's uid and gid.
  The checkout is read-only, there is no network and no cache or credential, so the project's `node_modules` or
  other downloads are not available; only `/tmp` and the user's home in the container are writable. The stage runs
  before release signing is prepared. A failure fails the stage.

**Flutter and Android checks:** `pub get`, `analyze`, `test --coverage --branch-coverage`, `:app:lintDebug`, and
`:app:testDebugUnitTest` when `android/app/src/test` exists.

**Files in the Flutter directory:**

- `coverage-minimum.txt` and `branch-coverage-minimum.txt`: numeric percentage floors. The branch floor fails when
  the LCOV report has no branch records.
- `connected-device-minimum.txt`: runs every `integration_test/*_test.dart` and `connectedDebugAndroidTest` on at
  least that many devices. It uses the host Flutter SDK and ADB, and runs from a clean `git archive` of the same
  commit.
  - Authorized physical devices on the agent are used first. A phone that is asleep or shows its lock screen
    cannot run the tests and is skipped; the job never wakes, unlocks or reconfigures a phone. To use a phone, keep
    it unlocked with **Stay awake** on.
  - When fewer are usable, including when none is attached, the job makes up the difference with AOSP Pixel 2
    emulators. They run on the owner's Windows PC through `win-emulator` (reached as `127.0.0.1:<port>`; the
    owner's decision of 2026-12-07), one at a time: the job starts one, runs every test on it, stops it and only
    then starts the next. They are the PC's prepared CI emulators in turn: `ci-api34` (Android 14) for the first
    missing device and `ci-api30` (Android 11) for the second, so a project that needs two devices is tested on
    two Android versions and also runs the code it has for older ones. Android 11 is the oldest choice that covers
    haptics: the Android 10 and 8.0 emulators have no vibrator. `win-emulator` loads the saved states read-only:
    they are booted in seconds and keep nothing a build changed, so every start is the same clean device. With
    only one of them on the PC, that one is used for every missing device. With neither, each is a disposable
    Android 14 AVD (`<repo>-ci-<build>-<n>`), which needs `system-images;android-34;default;x86_64` in the PC's
    SDK and is deleted afterwards.
  - Emulators the PC cannot start run on the agent instead, all at once and all with Android 14, which needs that
    image, the emulator, avdmanager and KVM there; without them the job fails, before any test when the PC
    provided none. Tests that already ran on the PC are not run again. The log has a `CONNECTED_EMULATOR_HOST`
    line that says `windows-pc` or `local-kvm`, or one of each.
  - Physical devices are tested after the PC's emulators, together with any emulators on the agent. The JUnit
    results of each PC emulator are kept in a folder of their own (`pc-emulator-<n>`).
  - Emulators the job did not start are never used, including other `win-emulator` tunnels (`127.0.0.1:*`).
- `connected-device-exclude.txt`: one serial or `ro.product.model` per line (`#` starts a comment). Listed devices
  are skipped and do not count toward the minimum.

## `flutterCi`

The job is triggered by a GitHub push (`githubPush()`; webhook `https://jenkins.maksonlee.com/github-webhook/`) or
started by hand. It builds the branch tip:

1. Runs the quality gates and builds a **debug** AAB.
2. Archives it and uploads it to `android-snapshots/com/maksonlee/<repo>/<version>-SNAPSHOT/`. Old version
   folders are pruned by `artifactory/artifactory-cleanup` (see [jobs.md](jobs.md)).

It uses no release signing and no Google Play access.

## `flutterRelease`

Parameters are `GIT_REF` (the branch or a full SHA contained in it), `PUBLISH_TO_PLAY` (default false), `PLAY_TRACK`
(`internal`, `alpha`, `beta`, `production`, and `store-listing` with `publishListingsWithRelease: true`),
`PLAY_RELEASE_STATUS` (`completed`, `draft`, `inProgress`) and `PLAY_ROLLOUT_FRACTION` (only with `inProgress` on a
track, between 0 and 1).

1. **Resolve.** Checks the commit is in `origin/<branch>`.
2. **Release notes.** Loads them for every language from `android/app/src/main/play/release-notes/<language>/<track>.txt`,
   or else `default.txt`. Each is at most 500 characters, and at least one language is required. A project with
   `publishListingsWithRelease: true` must also have `android/app/src/main/play/listings`.
3. **Build.** Runs the quality gates, prepares `android/key.properties` from Vault
   `secret/jenkins/mobile/app/<applicationId>` (`upload_jks_b64`, `store_password`, `key_password`, `key_alias`),
   and builds the **release** AAB.
4. **Artifact checks.** Optional `scripts/check_android_release_artifact.py --aab ... --repo-root . --android-sdk ...
   --bundletool <pinned 1.18.3> --report ...`. A failure blocks publication, and the report is archived either way.
5. **Archive.** The AAB is archived and uploaded to Artifactory snapshots like CI.
6. **Approve** (only with `PUBLISH_TO_PLAY`; every track). The input names the package, version, commit, AAB SHA-256,
   track, status, the rollout fraction for `inProgress`, whether the store listing goes with the release, and the
   release notes. It times out after 60 minutes.
7. **Upload.** The job reads `secret/jenkins/mobile/shared/play-service` (`json_b64`) and:
   - checks that the versionCode is greater than every bundle already in Play;
   - rechecks the approved SHA-256 and, when present, the artifact report against the commit, package and version;
   - in one Play edit, uploads that AAB, sends the store listing in `android/app/src/main/play/listings` when the
     project sets `publishListingsWithRelease: true`, sets the track release with the notes, and commits.

**Listing sync.** A project opts in with `publishListingsWithRelease: true`; without it a release sends no listing.
Text comes from `listings/<language>/{title,short-description,full-description}.txt` (50/80/4000
characters). Graphics come from `listings/<language>/graphics/{icon,feature-graphic,phone-screenshots,seven-inch-screenshots,ten-inch-screenshots}/`.
A graphics directory replaces that image type with its PNG/JPEG files. The app details come from
`contact-email.txt`, `contact-phone.txt`, `contact-website.txt` and `default-language.txt` beside `listings/`, when
present.

**Store listing alone.** With `publishListingsWithRelease: true`, `PLAY_TRACK=store-listing` publishes that store
listing from the selected commit without a release, as the native `store-listing` operation does (see
[android.md](android.md#store-listing-alone)). The job checks out the commit and resolves the package. It skips
the quality gates, signing, the build and Artifactory. It records and archives the plan from
`play_store_listing.py plan`, which also requires a title of at most 30 characters. With `PUBLISH_TO_PLAY`, after an
approval that names the package, commit, the plan's languages and parts and its SHA-256, it writes only what
differs in one reviewed edit and reads the result back.

**First Play setup is manual:**

1. Create the app in Play Console.
2. Complete the store listing and app content declarations.
3. Upload the first AAB by hand if the API cannot yet.
4. Grant the shared service account access.

## Projects

| Job | Settings |
| --- | --- |
| `flutter/taiwan-bus-app/{ci,release}` | `mobile/` layout; backend tests with PostGIS, coverage floor 70; all repository hooks |
| `flutter/share-notes/{ci,release}` | branch `master`; `scripts/repository_checks.sh` (extension and Python tests); JVM unit tests in `android/app/src/test` |
| `flutter/classic-calculator/{ci,release}` | 100% line and branch coverage, two connected devices, one excluded model |
| `flutter/kids-calculator/{ci,release}` | none |

All four releases set `publishListingsWithRelease: true`. The two calculators keep only `en-US` graphics, so their
releases and their `store-listing` operation change only those image sets.

These jobs replaced `flutter/flutter-android-build`, which served all four apps through one Generic Webhook job. It
had a `PROJECT` parameter and `BUILD_TARGET`, and required approval only for production. It was deleted on
2026-11-24.
