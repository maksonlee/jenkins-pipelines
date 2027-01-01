"""Keep jobs/jenkins_jobs.groovy, the per-project Jenkinsfiles and the seed job consistent."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DSL = (ROOT / "jobs/jenkins_jobs.groovy").read_text(encoding="utf-8")
SEED = (ROOT / "Jenkinsfile/admin/seed-jobs/Jenkinsfile").read_text(encoding="utf-8")
ENTRY = re.compile(r"\[folder: '([^']+)', roles: \[([^\]]*)\], repo: '([^']+)', type: '([^']+)'\]")
STANDALONE = re.compile(r"\[job: '([^']+)', description: '[^']+'\]")
PER_PROJECT_ROLES = ("ci", "release", "dependencies")
BRANCH = re.compile(r"branch: '([^']+)'")


def entries():
    return [
        (folder, [r.strip().strip("'") for r in roles.split(",") if r.strip()], repo, kind)
        for folder, roles, repo, kind in ENTRY.findall(DSL)
    ]


class JobDefinitionTest(unittest.TestCase):
    def test_every_entry_has_its_jenkinsfile_and_description(self):
        self.assertGreater(len(entries()), 0)
        for folder, roles, repo, kind in entries():
            for role in roles:
                with self.subTest(job=f"{folder}/{role}"):
                    jenkinsfile = ROOT / "Jenkinsfile" / folder / role / "Jenkinsfile"
                    self.assertTrue(jenkinsfile.is_file(), jenkinsfile)
                    self.assertIn(f"'{kind}/{role}'", DSL)
                    text = jenkinsfile.read_text(encoding="utf-8")
                    self.assertTrue(f"repo: '{repo}'" in text or f"maksonlee/{repo}.git" in text, text[:200])

    def test_every_per_project_jenkinsfile_is_listed(self):
        listed = {f"{folder}/{role}" for folder, roles, _, _ in entries() for role in roles}
        found = {
            path.parent.relative_to(ROOT / "Jenkinsfile").as_posix()
            for path in (ROOT / "Jenkinsfile").glob("*/*/*/Jenkinsfile")
            if path.parent.name in PER_PROJECT_ROLES
        }
        self.assertEqual(found - listed, set())

    def test_every_job_outside_the_layout_is_listed_with_its_jenkinsfile(self):
        listed = set(STANDALONE.findall(DSL))
        self.assertIn("admin/pipelines-ci", listed)
        for job in listed:
            with self.subTest(job=job):
                self.assertTrue((ROOT / "Jenkinsfile" / job / "Jenkinsfile").is_file())
        per_project = {f"{folder}/{role}" for folder, roles, _, _ in entries() for role in roles}
        found = {path.parent.relative_to(ROOT / "Jenkinsfile").as_posix() for path in (ROOT / "Jenkinsfile").rglob("Jenkinsfile")}
        # The seed job creates the others, so it is the only job that has to be created by hand.
        self.assertEqual(found - per_project - listed, {"admin/seed-jobs"})

    def test_calvinlee_portal_has_separate_ci_and_deploy_jobs(self):
        self.assertIn(("web/calvinlee-portal", ["ci"], "calvinlee-portal", "web"), entries())
        self.assertIn("web/calvinlee-portal/deploy", STANDALONE.findall(DSL))

    def test_maksonlee_docs_has_offline_push_ci_and_manual_deploy(self):
        folder = "web/maksonlee-docs"
        self.assertIn((folder, ["ci"], "maksonlee-docs", "web"), entries())
        self.assertIn(f"{folder}/deploy", STANDALONE.findall(DSL))
        project = ROOT / "Jenkinsfile" / folder
        ci = (project / "ci" / "Jenkinsfile").read_text(encoding="utf-8")
        deploy = (project / "deploy" / "Jenkinsfile").read_text(encoding="utf-8")
        self.assertIn("githubPush()", ci)
        self.assertIn("branch: 'main'", ci)
        self.assertIn("git@github.com:maksonlee/maksonlee-docs.git", ci)
        self.assertIn("buildContainer.resourceArgs()", ci)
        self.assertIn("--network none", ci)
        self.assertIn("docker.image(buildImages.python()).inside", ci)
        self.assertIn("cd source && python3 -I -B check_site.py", ci)
        self.assertNotIn("staticSiteDeploy(", ci)
        self.assertIn("staticSiteDeploy(", deploy)
        self.assertNotRegex(deploy, r"\b(?:triggers\s*\{|(?:githubPush|pollSCM|cron)\s*\()")

    def test_a_eye_ci_and_alpha_release_keep_the_existing_internal_workflow(self):
        folder = "android/phone-activity-observer"
        repo = "phone-activity-observer"
        self.assertIn((folder, ["ci", "release", "dependencies"], repo, "android"), entries())
        self.assertIn(f"{folder}/alpha-release", STANDALONE.findall(DSL))
        project = ROOT / "Jenkinsfile" / folder
        ci = (project / "ci" / "Jenkinsfile").read_text(encoding="utf-8")
        alpha = (project / "alpha-release" / "Jenkinsfile").read_text(encoding="utf-8")
        internal = (project / "release" / "Jenkinsfile").read_text(encoding="utf-8")
        dependencies = (project / "dependencies" / "Jenkinsfile").read_text(encoding="utf-8")
        self.assertIn("androidCi(", ci)
        self.assertIn("branch: 'main'", ci)
        tasks = re.search(r"gradleTasks:\s*\[([^\]]+)\]", ci)
        self.assertIsNotNone(tasks)
        self.assertEqual(re.findall(r"'([^']+)'", tasks.group(1)), [
            ":app:testDebugUnitTest", ":app:lintDebug", ":app:assembleDebug",
            ":app:assembleDebugAndroidTest", ":app:processReleaseMainManifest",
        ])
        self.assertNotIn("deviceRunner", ci)
        self.assertIn("androidRelease(", alpha)
        self.assertIn(f"repo: '{repo}'", alpha)
        self.assertIn("branch: 'main'", alpha)
        self.assertIn("packageName: 'com.maksonlee.phoneactivityobserver'", alpha)
        self.assertIn("tracks: ['alpha']", alpha)
        self.assertIn("releaseStatuses: ['completed']", alpha)
        self.assertIn("verifyUploadCertificate: true", alpha)
        self.assertIn("publishListingsWithRelease: true", alpha)
        self.assertIn("verifyInternalDraft: true", internal)
        self.assertIn("updateDraftListing: true", internal)
        self.assertNotIn("upgrade: true", dependencies)

    def test_phone_recap_internal_release_offers_only_completed_internal_testing(self):
        job = "android/phone-activity-observer/internal-release"
        self.assertIn(job, STANDALONE.findall(DSL))
        pipeline = (ROOT / "Jenkinsfile" / job / "Jenkinsfile").read_text(encoding="utf-8")
        self.assertIn("androidRelease(", pipeline)
        settings = dict(re.findall(r"^[ \t]+(\w+): (.+?),?$", pipeline, re.MULTILINE))
        self.assertEqual(settings, {
            "repo": "'phone-activity-observer'",
            "branch": "'main'",
            "packageName": "'com.maksonlee.phoneactivityobserver'",
            "tracks": "['internal']",
            "releaseStatuses": "['completed']",
            "verifyUploadCertificate": "true",
            "verifyInternalBundleOnly": "true",
        })
        self.assertNotRegex(pipeline, r"\b(?:triggers\s*\{|(?:githubPush|pollSCM|cron)\s*\()")

    def test_ijing_learning_uses_debug_ci_and_publishes_its_listing_with_each_release(self):
        folder = "android/ijing-learning"
        self.assertIn((folder, ["ci", "release", "dependencies"], "ijing-learning", "android"), entries())
        project = ROOT / "Jenkinsfile" / folder
        ci = (project / "ci" / "Jenkinsfile").read_text(encoding="utf-8")
        release = (project / "release" / "Jenkinsfile").read_text(encoding="utf-8")
        self.assertIn("branch: 'main'", ci)
        self.assertIn("branch: 'main'", release)
        self.assertIn("androidCi(", ci)
        tasks = re.search(r"gradleTasks:\s*\[([^\]]+)\]", ci)
        self.assertIsNotNone(tasks)
        self.assertEqual(re.findall(r"'([^']+)'", tasks.group(1)), [
            ":app:testDebugUnitTest", ":app:testDebugPages", ":app:lintDebug", ":app:assembleDebug",
            ":app:assembleDebugAndroidTest",
        ])
        for evidence in (
            "debugApkModules: ['app']", "androidTestModules: ['app']",
            "lintModules: ['app']", "unitTestTasks: ['app': ['testDebugUnitTest', 'testDebugPages']]",
        ):
            self.assertIn(evidence, ci)
        self.assertIn("androidRelease(", release)
        self.assertIn("packageName: 'com.maksonlee.ijinglearning'", release)
        self.assertIn("tracks: ['internal', 'alpha']", release)
        self.assertIn("releaseStatuses: ['completed']", release)
        self.assertIn("verifyUploadCertificate: true", release)
        self.assertIn("publishListingsWithRelease: true", release)
        self.assertNotIn("verifyInternalUpdate", release)

    def test_bluetoothfinder_releases_to_internal_by_default_alpha_or_production(self):
        release = (ROOT / "Jenkinsfile/android/bluetoothfinder/release/Jenkinsfile").read_text(encoding="utf-8")
        self.assertIn("branch: '2.x'", release)
        self.assertIn("tracks: ['internal', 'alpha', 'production']", release)
        self.assertIn("publishListingsWithRelease: true", release)

    def test_taiwan_weather_releases_to_internal_by_default_alpha_or_production(self):
        release = (ROOT / "Jenkinsfile/android/taiwan-weather/release/Jenkinsfile").read_text(encoding="utf-8")
        self.assertIn("packageName: 'com.maksonlee.taiwanweather'", release)
        self.assertIn("tracks: ['internal', 'alpha', 'production']", release)
        self.assertIn("releaseStatuses: ['draft', 'completed', 'inProgress']", release)
        self.assertIn("verifyUploadCertificate: true", release)
        self.assertIn("publishListingsWithRelease: true", release)
        self.assertIn("forbiddenAabEntry: '^base/assets/v1/'", release)
        self.assertNotIn("verifyInternalUpdate", release)
        self.assertNotIn("updateInternalDescriptions", release)

    def test_float_level_releases_to_internal_by_default_alpha_or_production(self):
        release = (ROOT / "Jenkinsfile/android/float-level/release/Jenkinsfile").read_text(encoding="utf-8")
        self.assertIn("packageName: 'com.maksonlee.floatinglevel'", release)
        self.assertIn("tracks: ['internal', 'alpha', 'production']", release)
        self.assertIn("publishListingsWithRelease: true", release)

    def test_headshot_maker_releases_to_internal_by_default_alpha_or_production(self):
        release = (ROOT / "Jenkinsfile/android/headshot-maker-android/release/Jenkinsfile").read_text(encoding="utf-8")
        self.assertIn("packageName: 'com.maksonlee.headshotmaker'", release)
        self.assertIn("tracks: ['internal', 'alpha', 'production']", release)
        self.assertIn("publishListingsWithRelease: true", release)

    def test_learn_go_publishes_its_store_listing_with_alpha_by_default_internal_or_production(self):
        release = (ROOT / "Jenkinsfile/android/learn-go-board-game/release/Jenkinsfile").read_text(encoding="utf-8")
        self.assertIn("tracks: ['alpha', 'internal', 'production']", release)
        self.assertIn("releaseStatuses: ['completed', 'draft', 'inProgress']", release)
        self.assertIn("publishListingsWithRelease: true", release)

    def test_flutter_releases_keep_sending_their_store_listing_explicitly(self):
        for jenkinsfile in sorted((ROOT / "Jenkinsfile/flutter").glob("*/release/Jenkinsfile")):
            with self.subTest(jenkinsfile.parts[-3]):
                text = jenkinsfile.read_text(encoding="utf-8")
                self.assertIn("flutterRelease(", text)
                self.assertIn("publishListingsWithRelease: true", text)

    def test_a_jenkinsfile_that_uses_the_library_loads_it(self):
        # groovyc cannot see this: an unloaded step only fails in Jenkins, as "No such property".
        steps = {path.stem for path in (ROOT / "vars").glob("*.groovy")}
        uses = re.compile(r"\b(" + "|".join(sorted(steps)) + r")\s*[.(]")
        for jenkinsfile in sorted((ROOT / "Jenkinsfile").rglob("Jenkinsfile")):
            text = jenkinsfile.read_text(encoding="utf-8")
            code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("//"))
            if uses.search(code):
                with self.subTest(jenkinsfile=jenkinsfile.relative_to(ROOT).as_posix()):
                    self.assertIn("@Library('jenkins-shared-lib') _", text)

    def test_every_android_and_flutter_app_has_a_dependency_report_on_its_branch(self):
        apps = [entry for entry in entries() if entry[3] in ("android", "flutter")]
        self.assertEqual(len(apps), 19)
        for folder, roles, repo, kind in apps:
            with self.subTest(folder=folder):
                self.assertIn("dependencies", roles)
                text = (ROOT / "Jenkinsfile" / folder / "dependencies" / "Jenkinsfile").read_text(encoding="utf-8")
                self.assertIn("dependencyUpdates(", text)
                self.assertIn(f"repo: '{repo}'", text)
                self.assertEqual("flutter: true" in text, kind == "flutter")
                branch = (BRANCH.findall(text) or ["main"])[0]
                # The report reads the branch the project's CI and release jobs build.
                for role in ("ci", "release"):
                    other = ROOT / "Jenkinsfile" / folder / role / "Jenkinsfile"
                    if other.is_file():
                        named = set(BRANCH.findall(other.read_text(encoding="utf-8")))
                        self.assertLessEqual(named, {branch}, f"{role} builds {named}")

    def test_an_upgrading_dependency_job_runs_the_gradle_tasks_of_its_ci_job(self):
        def settings(text):
            tasks = re.search(r"gradleTasks: \[(.*?)\]", text, re.S)
            workers = re.search(r"maxWorkers: (\d+)", text)
            return (re.findall(r"'([^']+)'", tasks.group(1)) if tasks else None,
                    workers.group(1) if workers else None, "kotlinInProcess: true" in text, re.findall(r"memoryGb: (\d+)", text))

        upgrading = set()
        for folder, roles, repo, kind in entries():
            if "dependencies" not in roles:
                continue
            text = (ROOT / "Jenkinsfile" / folder / "dependencies" / "Jenkinsfile").read_text(encoding="utf-8")
            if "upgrade:" not in text:
                continue
            upgrading.add(repo)
            with self.subTest(folder=folder):
                # Upgrades are pushed to the branch, where the CI job checks them again.
                self.assertEqual(kind, "android")
                self.assertIn("ci", roles)
                ci = (ROOT / "Jenkinsfile" / folder / "ci" / "Jenkinsfile").read_text(encoding="utf-8")
                self.assertIsNotNone(settings(ci)[0])
                self.assertEqual(settings(text[text.index("upgrade:"):]), settings(ci))
        # The apps with a version catalog and no dependency verification metadata.
        self.assertEqual(upgrading, {
            "beepbeep", "bluetoothfinder", "chinese-almanac", "cloud-cost-widgets", "float-level",
            "headshot-maker-android", "ijing-learning", "learn-chess", "learn-go-board-game"})

    def test_the_dependencies_view_shows_exactly_the_dependency_reports(self):
        view = re.search(r"^listView\('dependencies'\) \{\n(.*?)^\}", DSL, re.M | re.S)
        self.assertIsNotNone(view)
        self.assertIn("recurse(true)", view.group(1))
        pattern = re.compile(re.search(r"regex\('([^']+)'\)", view.group(1)).group(1))
        jobs = {f"{folder}/{role}" for folder, roles, _, _ in entries() for role in roles} | set(STANDALONE.findall(DSL))
        reports = {f"{folder}/dependencies" for folder, _, _, kind in entries() if kind in ("android", "flutter")}
        self.assertEqual(len(reports), 19)
        self.assertEqual({job for job in jobs if pattern.fullmatch(job)}, reports)

    def test_top_level_folders_are_never_declared(self):
        for folder in re.findall(r"folder\(([^)]*)\)", DSL):
            self.assertEqual(folder.strip(), "project.folder")
        for folder, _, _, _ in entries():
            self.assertEqual(folder.count("/"), 1, folder)

    def test_seed_only_creates_and_never_removes(self):
        for setting in ("ignoreExisting: true", "removedJobAction: 'IGNORE'", "removedViewAction: 'IGNORE'",
                        "targets: 'jobs/jenkins_jobs.groovy'"):
            self.assertIn(setting, SEED)
        self.assertNotIn("DELETE", SEED)


if __name__ == "__main__":
    unittest.main()
