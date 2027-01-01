# Jenkins job layout

Every product gets its own folder with standard jobs. Shared behavior lives in the `jenkins-shared-lib` library
(`vars/` steps and `resources/` scripts), not in a job shared by several projects. Each project's history, triggers,
artifacts, retention and approvals therefore stay separate, and a library change can be rolled out project by
project.

| Job | Trigger | Purpose |
| --- | --- | --- |
| `android/<repo>/ci` | GitHub push | `androidCi`: unit tests, debug lint, debug and instrumentation APKs. No signing material. |
| `android/bluetoothfinder/validate` | GitHub push | `androidValidation`: the project's complete validation of every pushed revision, with the phones of the agent and the emulators. No signing material. |
| `android/<repo>/release` | manual | `androidRelease`: tests, signed AAB, verification, approval, Google Play upload. |
| `flutter/<repo>/ci` | GitHub push | `flutterCi`: quality gates and a debug AAB uploaded to Artifactory snapshots. |
| `flutter/<repo>/release` | manual | `flutterRelease`: quality gates, signed AAB, approval, Google Play upload. |
| `android/<repo>/dependencies` | weekly | `dependencyUpdates`: newer libraries and plugins, and the Gradle version a newer AGP needs. With `upgrade`, applies them, runs the CI Gradle tasks and pushes when they pass. |
| `flutter/<repo>/dependencies` | weekly | `dependencyUpdates(flutter: true)`: newer Dart packages too. Changes nothing. |
| `web/<repo>/ci` | GitHub push | The project's own Jenkinsfile: its tests in a container without network access. |
| `web/<repo>/deploy` | manual | `staticSiteDeploy` for a static site, or the project's own Jenkinsfile: verify-only, stage-only, activate-production. |
| `infra/<repo>/ci` | polls the repository | Offline checks of a host-configuration repository in a container without network access. |
| `infra/<repo>/check` | weekly | That repository's playbooks in check mode against every host; nothing is changed. |
| `admin/seed-jobs` | manual | Creates the folders and jobs listed in `jobs/jenkins_jobs.groovy`. |
| `admin/pipelines-ci` | polls this repository | Runs `tools/run_checks.sh`: every offline test and a Groovy syntax check. |

The folder is the GitHub repository name. A project's Jenkinsfile lives at `Jenkinsfile/<folder>/<role>/Jenkinsfile`
and only passes the project's settings to one library step. See [android.md](android.md) and [flutter.md](flutter.md).

Jobs that do not follow the layout yet:

- `unity/math-runner-*`: dedicated and recently qualified; its job names are part of its evidence.
- `web/piano-practice/{ci,deploy}`: their own Jenkinsfiles; the deploy job takes the CI job and build to deploy and
  checks the release at the origin. The former `web/piano-practice-main-ci` and `web/piano-practice-deploy` were
  deleted on 2026-11-25. Releases the former CI job built stay on the origin and the origin helper still accepts
  them, but they can no longer be staged again from Jenkins.
- `android/gst-stream-wall/release`: has the new path but keeps its own Jenkinsfile, with promotion, listing-only and
  qualification gates.
- `android/cloud-cost-widgets/release`: has the new path but keeps its own Jenkinsfile and Play tools, with
  `alpha-status`, `internal-preflight`, `alpha-submit`, `internal-submit` and `production-submit` modes. While no release is pending
  (`RELEASE_PENDING` in its Jenkinsfile is not `true`), only `alpha-status` runs: the other modes stop before any
  checkout, signing key or Play access. A release goes to Closed testing with `alpha-submit` or to Internal testing
  with `internal-submit`: its Jenkinsfile accepts only the one in `SUBMIT_MODE`, which matches the track in
  `play_publish.py`. The submission takes the number of a preflight build that ran at the same
  jenkins-pipelines commit (rerun the preflight if `main` moved in between), reads that build's AAB SHA-256 from its
  archive and asks for approval before any Play access. The status read uses Play's release
  lifecycle method, which Play limits far below the documented API quota: after about a dozen reads of the app
  within a few minutes it answers 403 "Listing releases quota exceeded." for up to half an hour. A run therefore
  reads only the three testing tracks that hold a release, `alpha-status` also reads both Production tracks, and a
  limited read does not block a submission: before any
  write the publisher compares the exact track inventory of a fresh Play edit, and the commit fails if changes
  are in review. Do not rerun the preflight repeatedly. `production-submit` builds nothing and uploads no bundle: it
  reads the status, proves in a deleted edit that Play holds the bundles named in `play_promote.py` with the digests
  the earlier preflight builds archived, asks for approval with that text, then stages the Production tracks named
  there and commits them. The same edit replaces the store listing graphics named there with the files of
  `LISTING_SHA` in the app repository, whose digests the tool pins; the listing text and all other graphics stay. With managed publishing off Play sends the commit for review itself and rejects
  `changesNotSentForReview=true`, except while changes it rejected wait in Play Console: then it refuses to send the
  commit and asks for that parameter. The submit modes then commit the same edit once more
  with it and report `committed_not_sent_for_review`; send the changes from Publishing overview. A rejected commit records only the name of a known cause from Play's message. Bundles
  must be signed by the Vault upload key used for the build; no fingerprint is kept in this repository. The old
  `android/cloud-cost-widgets-release`, which loaded a pinned commit of an unmerged branch, was deleted on
  2026-11-25.
- `artifactory/artifactory-cleanup`: runs weekly. In `android-snapshots`, every app under `com/maksonlee` keeps its
  newest `KEEP_VERSIONS` (default 5) version folders, ordered by their newest file. `math-runner` is never touched,
  because its per-build folders are Unity release evidence, and paths in any other layout are only reported.
  Every run archives the plan as `snapshot-cleanup.json`. `DELETE` defaults to true, so scheduled runs delete the
  planned folders, which go to the Artifactory trash can first. Uncheck it to only list them.
- `web/hongyu-portal/deploy`: its own Jenkinsfile and origin helper (`release_ops.py`, sent over SSH on every run).
  It builds the release from a commit on `main` with production dependencies and a security audit. `verify-only`
  stops there and reports what is live; `stage-only` also unpacks the release beside the live one, builds
  Laravel's caches and runs `nginx -t`; `activate-production` asks for approval, renames the `current` link, reloads
  PHP-FPM, checks the public site and renames the link back if a check fails. It logs in with the agent's own SSH key.
- `web/share-notes/deploy`, `web/readerplay/deploy`, `web/typing-practice/deploy` and `web/maksonlee-docs/deploy`
  use `staticSiteDeploy` to deploy a directory of static files. Each Jenkinsfile passes the site name, repository,
  public URL, file location and public checks. The pipeline uses `vars/staticSiteDeploy.groovy` and
  `resources/web/static-site-deploy.sh`. The origin helper `resources/web/static_site_release.py` looks up the
  directories by site name. `verify-only` builds the release from a commit on the branch and
  reports what is live; `stage-only` also unpacks it beside the site; `activate-production` asks for approval,
  copies the live files aside, syncs the release in by content, checks the public site (`statusChecks`: HTTP status
  per path; `sameFiles`: public bytes equal to the built file) and syncs the copy back if a check fails. A site that
  nginx serves through a link (`link` in `SITES`) is switched instead by pointing the link at the staged release in
  one rename, and a failed check points it back. nginx is not managed.
  - share-notes (`flutterWeb: true`, branch `master`): `resources/web/flutter-web-build.sh` runs the Flutter tests
    and builds the web app in the Flutter image, with the Flutter version from `.fvmrc` and the build identity from
    the repository's `tool/build_flutter.py`. The browser tests in `tool/device/` are not run. The Android app
    keeps `flutter/share-notes/{ci,release}`. Flutter writes a random `serviceWorkerVersion` into
    `flutter_bootstrap.js` on every build; `package` replaces it with a number derived from the other files, so every
    build of a commit has the same release ID and `stage-only` and `activate-production` accept the one `verify-only`
    named.
  - readerplay (`directory: 'public'`): no build; it packages `public/` (the tests run in `web/readerplay/ci`).
    Staged releases are kept in `/var/www/html/readerplay-releases`, and the deployed files become `root:root`.
  - typing-practice (`npmScripts: ['typecheck', 'test', 'build']`): `resources/web/npm-web-build.sh` runs `npm ci`
    in `buildImages.node()` with network access, then the typecheck, the Vitest tests and the Vite build in a
    container without it, and packages `dist/`. The browser tests run in `web/typing-practice/ci`. nginx serves the
    link `/var/www/typing-practice/current`; staged releases are `/var/www/typing-practice/releases/<id>/site`, and
    activation points the link there. The first release was deployed by hand on 2026-12-07 as
    `releases/d946db018545b0004a38`, whose files and receipts (`/var/www/typing-practice/recovery/`) the job leaves
    alone; it is the rollback target of the first activation and is never pruned.
  - Both maksonlee-docs jobs require a commit on `main` and read access for the Jenkins checkout credential.
    After the first checkout and webhook setup, pushes to `main` trigger `web/maksonlee-docs/ci`, which runs
    `python3 -I -B check_site.py` in the pinned Python container with networking disabled. The manual deploy job
    packages `public/` for `docs.maksonlee.com` on the shared app origin. Before running it, configure the nginx
    virtual host to serve `/var/www/maksonlee-docs/current` and point `current` at an existing, readable site
    directory under `/var/www/maksonlee-docs/releases/` for the initial rollback target. `verify-only` packages
    the candidate and reads the live state from the origin. Use the same commit and the reported release ID
    as `EXPECTED_RELEASE` for `stage-only` and `activate-production`. Staging stores the candidate in
    `/var/www/maksonlee-docs/releases/<id>/site`. Activation requires manual approval, switches `current` to the
    release, and restores the previous target if the public status or file checks fail. Candidates must contain
    the English and Traditional Chinese Cloud Spend for AWS guides, their shared stylesheet, the app icon, the
    clipboard script, and the downloadable setup script. Packaging and candidate verification check the reviewed
    SHA-256 of the setup script's original LF bytes. When reviewing a new version of that script, update the site
    CI and deployment digests together. After activation, the job checks HTTP status and compares each public file
    with its release manifest digest, alongside the Veil checks.
  A new static site needs an entry in `SITES` of the origin helper and a Jenkinsfile.
- `web/veil-backend/deploy`: its own Jenkinsfile, image (the CI toolchain plus the aarch64 cross-compiler) and
  origin helper. Like the CI's, the image installs Debian packages from the archive snapshot its base image was built
  from, and Veil's Android CI image Ubuntu's from a dated snapshot, so the base digest and the date change together. `verify-only` cross-builds the release binary from a commit on `main`, checks the glibc version
  it needs and reports what is live. `stage-only` also copies it to the origin as a non-executable file; a staged
  binary is never started, because the server applies its migrations when it starts. `activate-production` takes
  the staged release named by `EXPECTED_RELEASE` without rebuilding, asks for approval (the message says which
  migrations it adds), then runs the database backup unit, installs the binary, restarts the service and checks
  health on loopback and in public. An unhealthy start puts the previous binary back; migrations are not undone.
  nginx, the public pages, the configuration and Vault are not managed. Every run first runs the origin helper's
  tests, and `stage-only` and `activate-production` run the CI's gate (`Jenkinsfile/web/veil-backend/ci/gate.sh`:
  the build, Clippy and the tests) on the commit before they stage it or ask for approval, so a commit whose CI
  failed, is still running or never ran cannot be staged or switched to; the approval message says the gate passed.
- `android/taiwandrive/publisher-health`: runs daily at about 11:00 Taipei time, in the hour after the update
  server's own health check, because that server can send no alert. It runs the repository's
  `deploy/publisher_health.py check-remote` from a shallow clone of `main` on the agent. That reads the public signed
  index as phones do (its age, its source checks, and the current pack's manifest and archive) and a copy of the
  server's health record, `cat` over SSH with the agent's key. It reads no secret and changes nothing; any problem
  fails the build. The thresholds live in that script, beside the server's own check; see the repository's
  `docs/data-update-operations.md` (Failure detection).
- `flutter/taiwan-bus-app/backend-deploy`: runs the repository's own `deploy/home-osm/deploy.sh` from a clean
  checkout of a commit on `main`, with the agent's SSH key. `verify-only` checks the proxy's edge contract (the
  repository's `deploy/home-proxy/read-active-config.sh` and `verify-active-config.sh`: nginx since 2026-11-28), runs
  the backend tests in a fresh virtual environment and compares the commit with the host's `DEPLOYED_REVISION`.
  `deploy-production` then asks for approval and runs the script, which stops the backend for about a minute,
  applies migrations and rolls back by itself. The backend's PyPI packages are installed and its tests run only in
  the container built from the job's Dockerfile (Ubuntu 26.04's Python, as on the host), the tests without a
  network; for the tests `deploy.sh` runs itself, its `python` is a wrapper that runs them in that container. Only
  the SSH, rsync and Git steps run on the agent. There is no stage-only mode, because the script has none.
  `EXISTING_TRAVEL_TIME_FAILURE_AT` (usually empty) passes the exact `lastFinishedAt` of a diagnosed TDX weekly
  travel-time failure to the script as `TAIWAN_BUS_EXISTING_TRAVEL_TIME_FAILURE_AT`. The script then requires the
  retained data to be fresh and complete and travel-time health to stay exactly that failure or recover; anything
  else still rolls back (the repository's `docs/SQL_DATABASE_OPERATIONS.md`). The approval message names it.
- **Old staged releases.** `web/hongyu-portal/deploy`, `web/share-notes/deploy`, `web/readerplay/deploy`,
  `web/typing-practice/deploy`, `web/maksonlee-docs/deploy` and `web/veil-backend/deploy` prune after every staging
  and activation. Besides the live release and the one just staged or activated, hongyu, typing-practice and
  maksonlee-docs keep the rollback target. Hongyu also keeps the release that holds `.env`. The newest five
  stay and older ones are removed. The result lists them as `pruned`. piano-practice and taiwan-bus keep their own
  rules.
- `backstage/homelab-backstage-main-ci`: builds the homelab-backstage image and pushes it to Harbor.

These jobs are listed in `jobs/jenkins_jobs.groovy` too, so the seed can recreate them.

### Calvinlee Portal

`web/calvinlee-portal/ci` runs the portal's Python preview tests and Node browser tests against
its preview server on loopback. It checks the tip of `main` on push and accepts a full SHA on
`main` for manual verification. The test image installs the locked Playwright package to match
the Chromium in the pinned Playwright base. The tests run without container networking. CI
archives the source and pipeline commits, tool versions and test logs. Start CI once after
creating the jobs so the GitHub plugin can match push events to the repository.

`web/calvinlee-portal/deploy` uses `staticSiteDeploy` to package tracked public pages and assets
from the commit selected by `GIT_REF`. `verify-only` reports the release ID and origin state.
Set `EXPECTED_RELEASE` to that ID for `stage-only` or `activate-production`. Activation requires
approval, syncs the staged files to the web root, checks public response statuses and file contents,
and restores the previous web root if a check fails. Changes to the nginx site configuration are installed by hand.

### IP Location

The `web/ip-location/ci` job checks the locked Rust workspace and runs the frontend browser
fixtures. It fetches dependencies in its project container before running checks with container
networking disabled. The `web/ip-location/release` job is manual. It runs the app's
`scripts/build-release.sh`, archives and fingerprints the Linux arm64 bundle and its checksum,
and grants archive access to the matching deploy job. `GIT_REF` accepts `main` or a full commit
SHA already on `main`.

Both jobs check out `maksonlee/ip-location` with the existing `vault-github-ssh` credential and
Git host-key verification. Prime CI once after seeding, then route the private app's push webhook
to Jenkins using the normal GitHub plugin setup. The jobs use the `ssh-agent-with-docker` agent,
a dedicated pinned build image, and dependency registries for setup.

`web/ip-location/deploy` takes `RELEASE_BUILD`, `COMMIT`, `ARCHIVE_SHA256` and `VERSION` from the
reviewed successful release. It checks the ARM64 package, its checksum sidecar and release
metadata in every mode. It archives the candidate identity and pipeline commit. The two
origin modes prompt for approval without using an executor. The approval shows the target
hostname and exact bundle identity. See the [IP Location origin runbook](../Jenkinsfile/web/ip-location/deploy/README.md).

### Taiwan Weather

`web/taiwan-weather/ci` builds the Rust publisher from a commit on `main`. The Rust
format, lint and native tests and the static Linux ARM64 build run with container
networking disabled after fetching locked dependencies. QEMU exercises the ARM64
library tests and the stripped publisher's sample replay before CI archives and
fingerprints the package and its checksum.
After creating the jobs, start CI once to prime the repository checkout and
connect the private repository to the signed push webhook.

`web/taiwan-weather/deploy` verifies a successful CI build using its number, full
source commit and archive SHA-256. The Jenkins input for origin changes shows the
same identifiers and the destination. The weather collector reads its CWA
credential from the protected origin configuration. See the [Taiwan Weather origin
runbook](../Jenkinsfile/web/taiwan-weather/deploy/README.md).

### ThingsBoard

`web/thingsboard/release` is a manual build of upstream ThingsBoard 4.4.2 with the
reviewed LwM2M certificate provisioning and native version patch. It uses the
official tag's pinned commit, a patch named `<sha256>.patch` from the build
agent's private ThingsBoard inputs, and the independently reviewed Git tree.
It compiles the backend, runs the affected transport suites and selected DAO,
application, and migration tests, and builds the UI and Debian package. It
archives the patch, checksums, package, and release metadata. The native Git
metadata records the upstream commit and a dirty worktree. The release metadata
identifies the exact patched tree and the resolved ThingsBoard AI snapshot.

`web/thingsboard/deploy` verifies an exact successful release build using the
package and source patch SHA-256 digests. Its default mode verifies offline.
Activation also takes the digests of the reviewed private site JSON and the
current production package, named `<sha256>.json` and `<sha256>.deb` in the same
agent inputs. The manual input identifies the target and digests and releases the
executor while it waits. After approval, the job uses the agent's SSH key and
host-key verification, verifies the staged files as root, and runs the
deployment helper. The helper checks the origin, preserves the current package,
configuration and database, and verifies migration and steady operation.
Production state and backup contents stay on the origin.

### Dependency reports

Every Android and Flutter app has `<type>/<repo>/dependencies`, which runs early on Saturday morning (`H H(1-5) * * 6`)
and can be started by hand. The `dependencyUpdates` step (`vars/dependencyUpdates.groovy`, scripts in
`resources/dependencies/`) checks out the branch the project's CI builds and lists what is newer than the versions the
project uses. Without `upgrade` it changes no file of the project, commits nothing, builds and uploads nothing, and
reads no credential besides the checkout key; with it, see **Upgrade** below.

- **Gradle.** `versions.init.gradle.kts`, passed with `-I` for that run only, applies the Gradle Versions Plugin
  (0.67.0; change the version there) and leaves pre-releases out. It does that in the init script and not with
  `--reject-pre-releases`, because Gradle counts task options as task names, and share-notes and taiwan-bus-app require
  release signing whenever a task name contains "release". The report settings are system properties for the same
  reason. A project with `gradle/verification-metadata.xml` (gst-stream-wall, termstay, veil-android) runs with
  `--dependency-verification lenient`, since the plugin and the versions it looks up are not in its metadata.
- **Native Android** projects run in `buildImages.android()` with the Gradle cache and the worker's SDK read-only, as
  `androidCi` mounts them, from `gradleDir` (termstay: `apps/termstay-android`; its own toolchains are not needed to
  configure the build). gst-stream-wall runs in its CI image with the Rust toolchain and cargo cache, because its
  settings script runs `cargo metadata`.
- **Flutter** apps use the image, caches and Flutter version (`.fvmrc`) of `flutterCi`: `flutter pub get`,
  `flutter pub outdated` (text and JSON), then `flutter build apk --config-only --debug`, which writes
  `android/local.properties` without building, and the Gradle report from `android/`.
- **Result.** `summarize.py` writes `reports/summary.md` and the build description (`Updates: 2 Dart, 4 Gradle,
  AGP 9.0.1 -> 9.5.3, Gradle 9.1.0 -> 9.6.0` or `Up to date`). Each item is one decision, and artifacts that change
  together count once: everything AGP resolves (`com.android.tools*`, the `com.android.*` plugin markers,
  `com.google.testing.platform`), the Kotlin artifacts and plugins (`org.jetbrains.kotlin*`), KSP, and the artifacts
  of one group that have the same version and the same newer version. A newer library or plugin, or a newer direct or
  dev Dart package, makes the build unstable; a run that fails or leaves no report fails it. Versions the plugin could
  not look up are listed and count for nothing; transitive Dart packages are only in `pub-outdated.txt`. In a Flutter
  app only the root project and `:app` count: the other Gradle projects are the Android parts of Flutter plugins,
  whose dependencies change with the plugin's Dart package, so they are listed apart, and the Flutter engine artifacts
  are one line. `reports/` (the plugin's `report.txt` and `report.json`, `gradle.log`, the `pub outdated` output,
  `summary.md` and `source.txt` with the commit) is archived, and 26 builds are kept.
- **Gradle follows AGP**, as Android Studio's AGP Upgrade Assistant does: a newer Gradle release alone is not an
  update (it stays in `gradle/report.txt`). When AGP has a newer version, its item names the Gradle version that AGP
  version needs and says to raise the wrapper only when the wrapper is older; a newer one is left alone. The version is
  `SdkConstants.GRADLE_LATEST_VERSION` in `com.android.tools:common` from Google's Maven repository, whose version is
  AGP's plus 23.0.0 (AGP 9.5.3: 32.5.3, Gradle 9.6.0). If it cannot be read, the item says so and still counts.
- **Upgrade.** A native Android app whose Jenkinsfile sets `upgrade: [gradleTasks: ..., maxWorkers: ...,
  kotlinInProcess: ..., memoryGb: ...]` (the values of its `ci` Jenkinsfile; `tests/test_jobs.py` keeps them equal) also applies the
  report: beepbeep, bluetoothfinder, chinese-almanac, cloud-cost-widgets, float-level, headshot-maker-android,
  ijing-learning, learn-chess and learn-go-board-game. `summarize.py` writes the counted items to
  `reports/updates.json`, and `upgrade.py` changes their versions in `gradle/libs.versions.toml`: the `[versions]`
  entry a library or plugin refers to, or its own version. For AGP, Kotlin and KSP it changes the declared plugin or
  library, and the rest of the family follows. A `version.ref` that another library in the report uses with another
  version, or that an up-to-date library uses, stays. When AGP's new version needs a newer Gradle, the wrapper's
  `distributionUrl` and, where present, `distributionSha256Sum` (from services.gradle.org) follow, as Android Studio
  does; if that is not possible, AGP stays too. Documentation is not changed. The job then runs the CI Gradle tasks
  (`resources/android/ci/gradle.sh`, in the image and mounts of `androidCi`, with the network). When they fail, it
  tries the items one at a time, in the order of the report (AGP, Kotlin, KSP, then the others), each on top of the
  items that passed, so one update that needs other work (a higher `compileSdk`, for example) does not hold back the
  rest; `upgrade-units.txt` numbers the items and `verify-<attempt>.log` keeps each attempt. Only a set of items the
  tasks passed with is committed: `commit.sh` commits exactly the changed files as `Jenkins
  <jenkins@jenkins.maksonlee.com>` with a `build: update dependencies from the weekly report` message listing the
  items, and the job pushes it to the branch with `vault-github-ssh`. The push is a plain fast-forward: if the branch
  moved during the run it is refused and the next run tries again. The push starts the project's CI job, which runs
  the same Gradle tasks again. No app gets a device test before or after the push. Result: up to date or everything
  applied and pushed is a success; items that could not be applied (`reports/upgrade.md` says why) leave the build
  unstable, also after a push, and so do items the tasks failed with; when they fail with every item, or the commit or push fails, the build
  fails and nothing is pushed. The diff is in `upgrade.diff`. The timeout is 180 minutes. Apps without a catalog
  (taiwan-weather, taiwandrive), with dependency verification metadata (gst-stream-wall, termstay, veil-android),
  phone-activity-observer, and the Flutter apps only report.
- **Overview.** The list view `dependencies` (`/view/dependencies/`) shows every report job on one page, with its
  state, last success, last failure and duration. It takes in the jobs whose full name matches
  `(android|flutter)/<repo>/dependencies`, so a new app's job appears there without a change to the view.

### homelab-ansible

`infra/homelab-ansible/ci` polls `maksonlee/homelab-ansible` every ten minutes (the repository has no webhook) and
runs `checks.sh` in a container built from its Dockerfile: Ubuntu 26.04 by digest with ansible-core and the tools the
repository's tests run, all from the Ubuntu archive as on that repository's control node. The unit tests may not
skip any test, since a skip means the image lacks a tool; then every playbook gets a syntax check. The container has
no network, and jenkins-pipelines is checked out beside the repository (not polled) for the sudo role's pin test.
The job reads no secret and connects to no host.

`infra/homelab-ansible/check` runs every Monday morning: `--check` of `nginx.yml`, `certbot.yml`, `php.yml`,
`sudo.yml`, `ssh.yml`, `time.yml`, `updates.yml`, `zabbix_agent.yml`, `services.yml` and `certbot_check.yml` for every
host, on the agent, which is that repository's control node, with its admin account and SSH key; these playbooks need
no vault password. There is no `--diff`, so the content of a hand-made change stays out of Jenkins: `summarize.py`
lists each host that differs with the files its role named, and the archived logs hold the rest. `certbot_check.yml`
changes nothing in any mode: it reads certbot's renewals and ends with a list of what to look at (a certificate with
less than a quarter of its lifetime left, `certbot.timer` not active and enabled, `certbot.service` without a
successful run in two days, or a renewal or the Cloudflare credentials' owner and mode not as the inventory says),
which `summarize.py` shows. Nothing to change and nothing to look at is a success, a difference or something to look
at makes the build unstable, and a run that fails or cannot reach a host fails it, as `time.yml` does when a
host's clock is not kept in step as homelab-ansible expects (not synchronized, or its time program's settings changed
by hand), `updates.yml` when a host does not update itself as it expects (unattended-upgrades or needrestart changed
by hand, or a file of its own added to their settings), `zabbix_agent.yml` when a host's Zabbix agent does not run as
it expects (its package not from Zabbix's repository of the server's release, its service changed or stopped, or a
file of its own added to its settings) and `services.yml` when a host service without an application repository does
not run as it expects (a unit stopped or a timer's job failed, data missing, stale or with another owner or mode, a
certificate near its end, or a crontab line gone). A check that runs while someone applies a playbook by hand may
report that change as a difference.

## Helpers for jobs with their own Jenkinsfile

A job that cannot use one of the pipeline steps still takes the common parts from the library instead of copying
them (`@Library('jenkins-shared-lib') _` at the top):

| Step | Use |
| --- | --- |
| `checkoutReleaseCommit(repo:, branch:, gitRef:)` | Clones the project into `source` and checks out the branch tip or a full SHA already on the branch; returns the commit. `checkoutReleaseCommit.gitRef(value, branch)` is its `GIT_REF` rule alone (the branch, or a full 40-character SHA in either case, returned in lowercase), which `androidRelease`, `flutterRelease` and the release jobs that check out in their own way also use. Every manual release and deploy job with its own Jenkinsfile uses it. |
| `jsonField(file, key)` | One field of a JSON file as text (this Jenkins has no `readJSON`). Check the value with a regex before using it. |
| `androidBundle.verify(aab:, packageName:, ...)` | `verify-aab.sh` with the pinned bundletool; returns the version, signer and SHA-256 of the bundle. Used by `androidRelease`, veil-android and termstay. |
| `playUpload(...)` | The version preflight and the one-edit upload with the tools in `resources/play`; the only place those jobs read the Play service account, always after the approval. Used by `flutterRelease`, `androidRelease` and veil-android. Its `planStoreListing`, `storeListingSummary` and `storeListing` (`play_store_listing.py`) serve the `store-listing` operation of `androidRelease` and `flutterRelease` and veil-android's listing mode. The release rules that `androidRelease` and `flutterRelease` share are in `playRelease` ([play.md](play.md)). |
| `gradleRelease(task, cfg)` | Gradle in a build image with the Android cache; also used without signing by the gst-stream-wall and veil-android jobs. |

Left separate on purpose: the `web/<repo>/ci` jobs and the gst-stream-wall, veil-android and termstay CI jobs
share only their options block, and the hongyu-portal, veil-backend and piano-practice deployments have their own
release formats and origin helpers.
- `aosp/aosp-build-in-docker`, `build-prj-0001`, `k8s-dynamic-agent-test` and
  `monitoring/taiwan-bus-production-health` were deleted on 2026-11-25, together with the Gerrit and Kubernetes
  credentials, cloud and plugins they alone used.

## Standards

- Job definition: Pipeline from SCM, `git@github.com:maksonlee/jenkins-pipelines.git` with `vault-github-ssh`,
  branch `*/main`, lightweight checkout. Product checkouts also use `vault-github-ssh`.
- Push trigger: the GitHub plugin (`githubPush()`). Point the repository webhook at
  `https://jenkins.maksonlee.com/github-webhook/` for push events, content type `application/json`, and set its
  secret to the shared webhook secret. Since 2026-12-01 Jenkins checks the `X-Hub-Signature-256` signature against
  the Secret text credential `github-webhook-secret` and answers 400 to an unsigned or wrongly signed delivery. A
  job is matched once one of its builds has checked out that repository.
- Options set by the library steps:
  - every job: `timestamps`, `disableConcurrentBuilds`, `skipDefaultCheckout`;
  - ci: one timeout per build, and keeps 30 builds with artifacts for 10;
  - release: stage timeouts plus a 60-minute approval timeout, so that a forgotten input does not hold the
    agent's only executor; keeps 50 builds with artifacts for 20.
- Release: `GIT_REF` is the release branch or a full commit SHA contained in it. Every Google Play write waits for a
  manual input that names the commit, version, AAB SHA-256, track and status (and the fraction of a staged
  rollout); a listing-only operation names the commit and the SHA-256 of its listing plan instead. Play credentials
  are read only after that input.

## Creating jobs

`jobs/jenkins_jobs.groovy` is applied by `admin/seed-jobs` with `ignoreExisting: true`:

- The seed creates only missing folders and jobs and never updates or deletes existing ones. A Job DSL update
  replaces `config.xml`. That would drop the parameters and triggers a Jenkinsfile applied, until the next build, and
  would delete folder-scoped credentials if a top-level folder were regenerated.
- Declarative parameters and triggers appear after a job's first build. Start each new job once by hand. A release
  job's first build uses `PUBLISH_TO_PLAY=false`, so it only verifies.
- After changing `jobs/jenkins_jobs.groovy`, run the seed once: it stops with "script not yet approved".
  Compare the pending script with the reviewed file, approve exactly that hash under **Manage Jenkins →
  In-process Script Approval**, and run the seed again.
  - The page's Approve button uses a session-bound Stapler proxy, which rejects API-token requests. From the API,
    approve through the script console:
    `ScriptApproval.get().approveScript('<SHA512:...>')`.
- `Jenkinsfile/admin/seed-jobs/job-config.xml` is the configuration the seed job was created with. To recreate
  it: create the `admin` folder, then post this file to `/job/admin/createItem?name=seed-jobs`.
- To change an existing job's definition, edit it in Jenkins and keep `jobs/jenkins_jobs.groovy` in step.
- The file also declares the `dependencies` list view at the Jenkins root. `ignoreExisting` applies to views too: the
  seed creates it when it is missing and never updates it, so a change to it is made the same way as a job's.
- **Rebuilding Jenkins.** Create the top-level folders (`admin`, `android`, `flutter`, `unity`, `web`, `backstage`,
  `artifactory`, `infra`) and the credentials, recreate the seed job as above, and run it: it creates every other job.
  Each job gets its parameters and triggers from its first build. `admin/pipelines-ci` polls instead of using a
  webhook, because a push event for this repository would reach every `githubPush()` job that loads from it.
  `python3 tools/jenkins_inventory.py --check` reports any job whose SCM, branch, script path or lightweight flag
  differs from the file, and any job that is missing.

## Adding a project

1. Add `Jenkinsfile/<type>/<repo>/<role>/Jenkinsfile` calling the step for that type.
2. Add the project to `jobs/jenkins_jobs.groovy`, then run `python3 -B -m unittest discover -s tests -t .`.
3. Merge to `main`, approve the script if asked, run `admin/seed-jobs`, then build each new job once.
4. Add the GitHub webhook. For a release:
   - A native app is signed with the shared `secret/jenkins/mobile/shared/upload-key`, so register that upload key in Play. To
     also compare its signer with the `certificate_sha256` there, set `verifyUploadCertificate: true`.
   - A Flutter app needs its own `secret/jenkins/mobile/app/<applicationId>`.

## Migrating a project from an old job

Run the new jobs next to the old ones:

1. Build the new `ci` once, and the new `release` with `PUBLISH_TO_PLAY=false`.
2. Disable the old jobs as soon as the new `ci` has succeeded, so that one push does not build twice. Point
   webhooks that used the Generic Webhook Trigger at `/github-webhook/`.
3. Disabled jobs keep their history and URLs. Re-enable one to roll back. Delete them only after an agreed
   observation period and with the owner's approval. The jobs replaced in 2026-11 were deleted on 2026-11-24, and
   their Jenkinsfiles were removed from `Jenkinsfile/`; they remain in git history.
