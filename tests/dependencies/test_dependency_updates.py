"""The dependencyUpdates resources: the init script, the Gradle runner with a fake gradlew, and the summary."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RESOURCES = ROOT / "resources/dependencies"
BASH = os.environ.get("BASH", "bash")


def gradle_report(outdated=(), gradle_update=None, unresolved=(), exceeded=()):
    return {
        "count": len(outdated),
        "current": {"count": 0, "dependencies": []},
        "outdated": {"count": len(outdated), "dependencies": [
            {"group": group, "name": name, "version": version, "available": {"release": None, "milestone": newest},
             "declaringProjects": list(declaring)}
            for group, name, version, newest, *declaring in outdated
        ]},
        "exceeded": {"count": len(exceeded), "dependencies": [
            {"group": group, "name": name, "version": version, "latest": latest} for group, name, version, latest in exceeded
        ]},
        "undeclared": {"count": 0, "dependencies": []},
        "unresolved": {"count": len(unresolved), "dependencies": [
            {"group": group, "name": name, "version": version, "reason": "not found"} for group, name, version in unresolved
        ]},
        "gradle": {
            "enabled": True,
            "running": {"version": "9.6.0", "isUpdateAvailable": False, "isFailure": False, "reason": ""},
            "current": {"version": gradle_update or "9.6.0", "isUpdateAvailable": bool(gradle_update),
                        "isFailure": False, "reason": ""},
        },
    }


def pub_package(name, kind, current, latest, resolvable=None, **flags):
    package = {"package": name, "kind": kind, "current": {"version": current}, "latest": {"version": latest},
               "resolvable": {"version": resolvable or latest}, "upgradable": {"version": resolvable or latest}}
    package.update(flags)
    return package


class InitScriptTest(unittest.TestCase):
    def test_pins_the_plugin_and_leaves_pre_releases_out_without_a_task_option(self):
        text = (RESOURCES / "versions.init.gradle.kts").read_text(encoding="utf-8")
        self.assertIn('classpath("io.github.ben-manes:gradle-versions-plugin:0.67.0")', text)
        self.assertIn("apply<VersionsPlugin>()", text)
        self.assertIn("rejectPreReleases = true", text)


class GradleRunnerTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.project = Path(work.name) / "project"
        self.reports = Path(work.name) / "reports"
        self.project.mkdir()
        self.args = Path(work.name) / "args"

    def run_gradle(self, status=0):
        gradlew = self.project / "gradlew"
        gradlew.write_text(f'#!/bin/bash\nprintf "%s\\n" "$@" > "{self.args.as_posix()}"\necho BUILD SUCCESSFUL\nexit {status}\n')
        gradlew.chmod(0o755)
        env = dict(os.environ, DEPENDENCY_REPORT_DIR=str(self.reports), DEPENDENCY_INIT_SCRIPT="/tools/init.gradle.kts")
        return subprocess.run([BASH, str(RESOURCES / "gradle-updates.sh")], cwd=self.project, env=env,
                              capture_output=True, text=True)

    def test_no_task_name_or_option_contains_release(self):
        # A project may require signing material when any task name contains "release" (share-notes), and Gradle
        # counts task options as task names. System properties are not task names.
        result = self.run_gradle()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        args = self.args.read_text().splitlines()
        self.assertIn("dependencyUpdates", args)
        self.assertEqual(args[:2], ["-I", "/tools/init.gradle.kts"])
        self.assertIn(f"-DoutputDir={self.reports}/gradle", args)
        self.assertIn("-DoutputFormatter=plain,json", args)
        for arg in args:
            if not arg.startswith("-D"):
                self.assertNotIn("release", arg.lower())
        self.assertNotIn("lenient", args)
        self.assertTrue((self.reports / "gradle.log").is_file())

    def test_a_project_that_verifies_dependencies_runs_lenient(self):
        (self.project / "gradle").mkdir()
        (self.project / "gradle/verification-metadata.xml").write_text("<verification-metadata/>\n")
        result = self.run_gradle()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        args = self.args.read_text().splitlines()
        self.assertEqual(args[args.index("--dependency-verification") + 1], "lenient")

    def test_a_failure_shows_the_log_and_keeps_the_status(self):
        result = self.run_gradle(status=3)
        self.assertEqual(result.returncode, 3)
        self.assertIn("dependencyUpdates exited with status 3", result.stdout)
        self.assertIn("BUILD SUCCESSFUL", result.stdout)


class SummaryTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.reports = Path(work.name)
        (self.reports / "gradle").mkdir()

    def summarize(self, gradle, pub=None):
        (self.reports / "gradle/report.json").write_text(json.dumps(gradle))
        args = [sys.executable, "-I", str(RESOURCES / "summarize.py"), str(self.reports)]
        if pub is not None:
            (self.reports / "pub-outdated.json").write_text(json.dumps({"packages": pub}))
            args.append("--flutter")
        result = subprocess.run(args, capture_output=True, text=True, encoding="utf-8")
        description = (self.reports / "description.txt").read_text(encoding="utf-8").strip() \
            if (self.reports / "description.txt").exists() else None
        return result, description

    def test_nothing_out_of_date_is_a_success(self):
        result, description = self.summarize(gradle_report())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(description, "Up to date")
        self.assertIn("All up to date.", result.stdout)

    def test_a_newer_library_or_gradle_marks_the_build(self):
        result, description = self.summarize(gradle_report(
            outdated=[("com.android.application", "com.android.application.gradle.plugin", "9.4.1", "9.5.3")],
            gradle_update="9.9.4"))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(description, "Updates: 1 Gradle, Gradle 9.6.0 -> 9.9.4")
        self.assertIn("- com.android.application:com.android.application.gradle.plugin 9.4.1 -> 9.5.3", result.stdout)
        self.assertIn("- Gradle 9.6.0 -> 9.9.4", result.stdout)

    def test_versions_that_could_not_be_looked_up_are_listed_but_do_not_count(self):
        result, description = self.summarize(gradle_report(unresolved=[("io.flutter", "flutter_embedding_debug", "1.0")]))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(description, "Up to date")
        self.assertIn("io.flutter:flutter_embedding_debug 1.0: the newest version could not be looked up", result.stdout)

    def test_flutter_counts_direct_and_dev_packages_only(self):
        result, description = self.summarize(gradle_report(), pub=[
            pub_package("http", "direct", "1.6.0", "1.7.0"),
            pub_package("cupertino_icons", "direct", "1.0.9", "2.0.0", resolvable="1.0.9"),
            pub_package("lints", "dev", "5.0.0", "6.0.0", isCurrentAffectedByAdvisory=True),
            pub_package("crypto", "transitive", "3.0.7", "3.0.8"),
            pub_package("path", "direct", "1.9.1", "1.9.1"),
        ])
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(description, "Updates: 3 Dart")
        self.assertIn("- http 1.6.0 -> 1.7.0\n", result.stdout)
        self.assertIn("- cupertino_icons 1.0.9 -> 2.0.0 (the constraints allow up to 1.0.9)", result.stdout)
        self.assertIn("- lints (dev) 5.0.0 -> 6.0.0; current version has a security advisory", result.stdout)
        self.assertNotIn("crypto", result.stdout)
        self.assertNotIn("- path", result.stdout)

    def test_flutter_plugin_dependencies_and_engine_artifacts_do_not_count(self):
        result, description = self.summarize(gradle_report(
            outdated=[("androidx.core", "core-ktx", "1.16.0", "1.19.1", ":app", ":url_launcher_android"),
                      ("androidx.browser", "browser", "1.9.0", "1.10.0", ":url_launcher_android"),
                      ("com.android.application", "com.android.application.gradle.plugin", "9.0.1", "9.5.3", ":")],
            unresolved=[("io.flutter", "flutter_embedding_debug", "1.0.0-abc"), ("io.flutter", "x86_64_debug", "1.0.0-abc")]),
            pub=[])
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(description, "Updates: 2 Gradle")
        self.assertIn("- androidx.core:core-ktx 1.16.0 -> 1.19.1\n", result.stdout)
        self.assertIn("Declared by Flutter plugins", result.stdout)
        self.assertIn("- androidx.browser:browser 1.9.0 -> 1.10.0 (:url_launcher_android)", result.stdout)
        self.assertIn("- 2 Flutter engine artifacts (io.flutter): versioned by the Flutter SDK", result.stdout)
        self.assertNotIn("flutter_embedding_debug", result.stdout)

    def test_native_android_counts_every_module(self):
        result, description = self.summarize(gradle_report(
            outdated=[("androidx.browser", "browser", "1.9.0", "1.10.0", ":feature")]))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(description, "Updates: 1 Gradle")
        self.assertNotIn("Declared by Flutter plugins", result.stdout)

    def test_a_missing_report_fails(self):
        result = subprocess.run([sys.executable, "-I", str(RESOURCES / "summarize.py"), str(self.reports)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("missing or unreadable", result.stderr)


if __name__ == "__main__":
    unittest.main()
