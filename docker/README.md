# Build images

Jobs reference images through `vars/buildImages.groovy`, pinned by digest, so a rebuilt or re-pulled tag cannot
change CI without a commit. To move jobs to a rebuilt image:

1. Change the Dockerfile here.
2. Build it on the Linux amd64 agent and push it to `harbor.maksonlee.com/library/`.
3. Read the digest back from Harbor and update `buildImages.groovy`.

Never point a job at a mutable tag.

| `buildImages` | Image | Source | Base | Used by |
| --- | --- | --- | --- | --- |
| `android()` | `android-build-env:jdk25-20261029` | `android-build-env/` | `ubuntu:24.04` by digest; Temurin 25 and 21, cmdline-tools by checksum | `androidCi`, `androidRelease` (through `gradleRelease`) |
| `flutter()` | `flutter-android-build-env:jdk25-20261029` | `flutter-android-build-env/` | `android()` digest + Dart, FVM | `flutterCi`, `flutterRelease` |
| `gstStreamWall()` | `gst-stream-wall-android-build-env:1.98.0-3` | `gst-stream-wall-android-build-env/` | `android()` digest + Rust 1.98.0 with the Android target, native build tools, bundletool by checksum | `android/gst-stream-wall/{ci,release}` |
| `unityAndroid()` | `unity-android-build-env:6000.6.7f1-android-1` | `unity-android-build-env/` | GameCI editor by digest | `unity/math-runner-*` (the digest is also bound into the Unity worker seal) |
| `playwright()` | `mcr.microsoft.com/playwright:v1.65.1-noble` by digest | Microsoft | — | `web/readerplay/ci`; the Flutter `scripts/repository_checks.sh` hook (share-notes) |
| `node()` | `node:24.4.0-bookworm-slim` by digest | Docker Hub | — | `staticSiteDeploy` with `npmScripts` (`web/typing-practice/deploy`) |
| `python()` | `python:3.13-bookworm` by digest | Docker Hub | — | Flutter backend tests and Play metadata validators; `androidCi` Python suites (taiwandrive) |
| `postgis()` | `postgis/postgis:18-3.6` by digest | Docker Hub | — | Flutter backend tests with `postgresDatabase` |

**Images that do not come from `buildImages`:**

- `Jenkinsfile/web/piano-practice/ci/Dockerfile` (Node 24 + Playwright, both bases by digest) is built on every
  run by the piano CI and deploy jobs.
- `Jenkinsfile/web/typing-practice/ci/Dockerfile` (the same two bases: the `node()` Node 24 on Playwright's system
  libraries) is built on every run by the typing-practice CI. The Chromium of the project's own Playwright version
  is installed into `/home/administrator/jenkins/web-cache/ms-playwright`, which hongyu-portal's CI uses too.
- `Jenkinsfile/web/hongyu-portal/ci/Dockerfile` (the Playwright resolute base plus PHP 8.5, the production PHP, and Composer, bases by digest) is
  built on every run by the hongyu-portal CI. Its Playwright browsers are cached in
  `/home/administrator/jenkins/web-cache/ms-playwright`.
- `Jenkinsfile/web/veil-backend/ci/Dockerfile` (Rust 1.98.0 by digest plus Clippy and the libraries MariaDB needs)
  is built by `gate.sh` beside it, on every veil-backend CI run and before each staging or activation by
  `web/veil-backend/deploy`. Its cargo registry is cached in
  `/home/administrator/jenkins/rust-cache/veil-backend`, and its pinned MariaDB and Vault test inputs are in
  `/home/administrator/jenkins/veil-test-inputs`.
- `Jenkinsfile/android/veil-android/ci/Dockerfile` (`android()` by digest plus Rust 1.98.0, four Android targets,
  Clippy and a host C toolchain) is built on every run by the veil-android CI and release jobs. Its cargo cache is
  `/home/administrator/jenkins/android-cache/rust/veil-android`.
- `Jenkinsfile/infra/homelab-ansible/ci/Dockerfile` (the same Ubuntu 26.04 digest plus ansible-core and the tools
  homelab-ansible's tests run, from the Ubuntu archive) is built on every run by `infra/homelab-ansible/ci`.
- `Jenkinsfile/flutter/taiwan-bus-app/backend-deploy/Dockerfile` (the same Ubuntu 26.04 digest plus its Python,
  venv and Git) is built on every run by the taiwan-bus-app backend deploy, which installs the backend's packages
  and runs its tests in it instead of on the agent.
- `Jenkinsfile/android/termstay/ci/Dockerfile` (Ubuntu 26.04 by digest plus the host packages termstay documents) is
  built on every run by the termstay CI. The repository's own toolchains are cached in
  `/home/administrator/jenkins/termstay-cache/toolchains`.
- The `aosp-builder` images were removed from the agent with the AOSP jobs on 2026-11-25.

The gst image moved from the legacy 2025 base (SDKMAN JDKs, Gradle on Java 21) to `android()` on 2026-11-25, so
every Android image now shares one base and Gradle runs on Temurin 25. Qualified the same day: `ci` #3 passed
(139 tests), and `release` #6, without publishing, rebuilt the tagged `android-v0.1.0-alpha.23` commit into an AAB
byte-identical to the one `release` #4 built on the old image. `1.98.0-2` stays in Harbor for a rollback.

**What `docker system df` calls reclaimable.** It counts every image without a container, which includes every
image the jobs use between runs: the four build images above and the images built from the Dockerfiles under
`Jenkinsfile/` (untagged, so they are listed as dangling, as is the Playwright image pulled by digest). Do not run
`docker image prune` or `docker builder prune -a` to get that space back; the jobs would rebuild or pull
everything. On 2026-11-25 only old images that no project referenced and the unused build cache were removed
(about 6 GB). The large volumes belong to other projects (a taiwan-bus TDX corpus database and the termstay Windows
test VM).

**Agent disk.** Old tags that no job referenced (`flutter-android-build-env:3.44.0`, `:3.44.0-fvm` and
`gst-stream-wall-android-build-env:1.98.0-1`) and unused dangling images were removed on 2026-11-24. Before removing
an image, check `docker system df` and `docker ps -a`: other projects share this Docker daemon, and
`docker image prune` keeps a dangling image that a stopped container still uses. The legacy
`cdlee/android-build-env` / `android-build-env:latest` and `gst-stream-wall-android-build-env:1.98.0-2` were removed
from the agent on 2026-11-25, after the gst image moved; `1.98.0-2` is still in Harbor.
