"""The dependencyUpdates resources: the init script, the Gradle runner with a fake gradlew, and the summary."""

import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RESOURCES = ROOT / "resources/dependencies"
BASH = os.environ.get("BASH", "bash")


def gradle_report(outdated=(), gradle_update=None, unresolved=(), exceeded=(), current=(), running="9.6.0"):
    return {
        "count": len(outdated),
        "current": {"count": len(current), "dependencies": [
            {"group": group, "name": name, "version": version, "declaringProjects": [":"]}
            for group, name, version in current
        ]},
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
            "running": {"version": running, "isUpdateAvailable": False, "isFailure": False, "reason": ""},
            "current": {"version": gradle_update or running, "isUpdateAvailable": bool(gradle_update),
                        "isFailure": False, "reason": ""},
        },
    }


def class_file(fields):
    """A minimal com/android/SdkConstants class file with one static final String field per (name, value)."""
    pool, slots = [], [0]

    def add(tag, payload, size=1):
        pool.append(bytes([tag]) + payload)
        slots[0] += size
        return slots[0] - size + 1

    def utf8(text):
        data = text.encode()
        return add(1, struct.pack(">H", len(data)) + data)

    this = add(7, struct.pack(">H", utf8("com/android/SdkConstants")))
    parent = add(7, struct.pack(">H", utf8("java/lang/Object")))
    add(5, struct.pack(">q", 42), size=2)  # a long takes two constant pool slots
    constant_value, descriptor = utf8("ConstantValue"), utf8("Ljava/lang/String;")
    body = b""
    for name, value in fields:
        value_index = add(8, struct.pack(">H", utf8(value)))
        body += struct.pack(">HHHH", 0x19, utf8(name), descriptor, 1)
        body += struct.pack(">HIH", constant_value, 2, value_index)
    return (b"\xca\xfe\xba\xbe" + struct.pack(">HHH", 0, 52, slots[0] + 1) + b"".join(pool)
            + struct.pack(">HHHHH", 0x21, this, parent, 0, len(fields)) + body + struct.pack(">HH", 0, 0))


def write_common_jar(maven, tools_version, gradle):
    """Publish com.android.tools:common:<tools_version> to a file-based Maven repository."""
    folder = maven / "com/android/tools/common" / tools_version
    folder.mkdir(parents=True)
    with zipfile.ZipFile(folder / f"common-{tools_version}.jar", "w") as jar:
        jar.writestr("com/android/SdkConstants.class",
                     class_file([("GRADLE_PLUGIN_MINIMUM_VERSION", "7.3.0"), ("GRADLE_LATEST_VERSION", gradle)]))


AGP_MARKER = ("com.android.application", "com.android.application.gradle.plugin")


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
        self.reports = Path(work.name) / "reports"
        (self.reports / "gradle").mkdir(parents=True)
        # Offline: AGP lookups go to a file-based repository; a test that publishes nothing gets a lookup failure.
        self.maven = Path(work.name) / "maven"
        self.maven.mkdir()

    def summarize(self, gradle, pub=None):
        (self.reports / "gradle/report.json").write_text(json.dumps(gradle))
        args = [sys.executable, "-I", str(RESOURCES / "summarize.py"), str(self.reports),
                "--android-maven", self.maven.as_uri()]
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

    def test_a_newer_gradle_release_alone_is_not_an_update(self):
        # Gradle follows AGP, as Android Studio's upgrade assistant does.
        result, description = self.summarize(gradle_report(gradle_update="9.9.4", current=[(*AGP_MARKER, "9.5.3")]))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(description, "Up to date")
        self.assertNotIn("9.9.4", result.stdout)

    def test_agp_and_what_it_resolves_are_one_item_that_names_the_gradle_it_needs(self):
        write_common_jar(self.maven, "32.5.3", "9.6.0")
        result, description = self.summarize(gradle_report(outdated=[
            (*AGP_MARKER, "9.3.1", "9.5.3"),
            ("com.android.tools.lint", "lint-gradle", "32.3.1", "32.5.3"),
            ("com.android.tools.utp", "gradle-work-action", "32.3.1", "32.5.3"),
            ("com.google.testing.platform", "core", "0.0.9-alpha03", "0.0.9-alpha04"),
        ], gradle_update="9.9.4"))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(description, "Updates: 1 Gradle, AGP 9.3.1 -> 9.5.3")
        self.assertIn("- AGP 9.3.1 -> 9.5.3 (needs Gradle 9.6.0; the build runs 9.6.0: no change)\n", result.stdout)
        self.assertIn("    - com.android.tools.lint:lint-gradle 32.3.1 -> 32.5.3\n", result.stdout)
        self.assertIn("    - com.google.testing.platform:core 0.0.9-alpha03 -> 0.0.9-alpha04\n", result.stdout)
        self.assertNotIn("9.9.4", result.stdout)

    def test_an_older_wrapper_is_raised_only_to_the_version_agp_needs(self):
        write_common_jar(self.maven, "32.5.3", "9.6.0")
        result, description = self.summarize(gradle_report(outdated=[(*AGP_MARKER, "9.0.1", "9.5.3")],
                                                           gradle_update="9.10.1", running="9.1.0"))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(description, "Updates: 1 Gradle, AGP 9.0.1 -> 9.5.3, Gradle 9.1.0 -> 9.6.0")
        self.assertIn("- AGP 9.0.1 -> 9.5.3 (needs Gradle 9.6.0; raise the wrapper from 9.1.0)", result.stdout)
        self.assertNotIn("9.10.1", result.stdout)

    def test_a_newer_wrapper_than_agp_needs_is_left_alone(self):
        write_common_jar(self.maven, "32.5.3", "9.6.0")
        result, description = self.summarize(gradle_report(outdated=[(*AGP_MARKER, "9.4.1", "9.5.3")], running="9.10"))
        self.assertEqual(description, "Updates: 1 Gradle, AGP 9.4.1 -> 9.5.3")
        self.assertIn("needs Gradle 9.6.0; the build runs 9.10: no change", result.stdout)

    def test_an_agp_update_still_counts_when_the_gradle_it_needs_cannot_be_read(self):
        result, description = self.summarize(gradle_report(outdated=[(*AGP_MARKER, "9.4.1", "9.5.3")]))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(description, "Updates: 1 Gradle, AGP 9.4.1 -> 9.5.3")
        self.assertIn("- AGP 9.4.1 -> 9.5.3 (the Gradle version it needs could not be read "
                      "(com.android.tools:common:32.5.3: ", result.stdout)

    def test_artifacts_resolved_by_an_up_to_date_agp_do_not_count(self):
        result, description = self.summarize(gradle_report(
            outdated=[("com.android.tools.utp", "gradle-work-action", "32.5.2", "32.5.3")],
            current=[(*AGP_MARKER, "9.5.3")]))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(description, "Up to date")
        self.assertIn("- 1 artifacts resolved by the Android Gradle plugin, which is up to date", result.stdout)

    def test_kotlin_ksp_and_one_release_of_a_group_are_one_item_each(self):
        result, description = self.summarize(gradle_report(outdated=[
            ("org.jetbrains.kotlin.jvm", "org.jetbrains.kotlin.jvm.gradle.plugin", "2.4.21", "2.5.0"),
            ("org.jetbrains.kotlin", "kotlin-stdlib", "2.4.21", "2.5.0"),
            ("com.google.devtools.ksp", "com.google.devtools.ksp.gradle.plugin", "2.3.12", "2.3.15"),
            ("com.google.devtools.ksp", "symbol-processing-api", "2.3.12", "2.3.15"),
            ("androidx.lifecycle", "lifecycle-runtime-compose", "2.11.0", "2.11.1"),
            ("androidx.lifecycle", "lifecycle-viewmodel-compose", "2.11.0", "2.11.1"),
            ("androidx.lifecycle", "lifecycle-process", "2.10.0", "2.11.1"),
            ("org.jetbrains.kotlinx", "kotlinx-serialization-json", "1.11.0", "1.13.0"),
        ]))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(description, "Updates: 5 Gradle")
        self.assertIn("- Kotlin 2.4.21 -> 2.5.0\n    - org.jetbrains.kotlin.jvm:", result.stdout)
        self.assertIn("- KSP 2.3.12 -> 2.3.15\n", result.stdout)
        self.assertIn("- androidx.lifecycle: lifecycle-runtime-compose, lifecycle-viewmodel-compose 2.11.0 -> 2.11.1\n",
                      result.stdout)
        self.assertIn("- androidx.lifecycle:lifecycle-process 2.10.0 -> 2.11.1\n", result.stdout)
        # kotlinx is a library with its own versions, not part of Kotlin.
        self.assertIn("- org.jetbrains.kotlinx:kotlinx-serialization-json 1.11.0 -> 1.13.0\n", result.stdout)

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
        write_common_jar(self.maven, "32.5.3", "9.6.0")
        result, description = self.summarize(gradle_report(
            outdated=[("androidx.core", "core-ktx", "1.16.0", "1.19.1", ":app", ":url_launcher_android"),
                      ("androidx.browser", "browser", "1.9.0", "1.10.0", ":url_launcher_android"),
                      ("com.android.tools.build", "gradle", "8.11.0", "9.5.3", ":integration_test"),
                      (*AGP_MARKER, "9.0.1", "9.5.3", ":")],
            unresolved=[("io.flutter", "flutter_embedding_debug", "1.0.0-abc"), ("io.flutter", "x86_64_debug", "1.0.0-abc")]),
            pub=[])
        self.assertEqual(result.returncode, 1, result.stderr)
        # The app's AGP is its own plugin, not the one a Flutter plugin builds with.
        self.assertEqual(description, "Updates: 2 Gradle, AGP 9.0.1 -> 9.5.3")
        self.assertIn("- com.android.tools.build:gradle 8.11.0 -> 9.5.3 (:integration_test)", result.stdout)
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
