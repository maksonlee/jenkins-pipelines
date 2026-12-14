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


CATALOG = """# Versions shared by the app modules.
[versions]
agp = "9.3.1"
kotlin = "2.4.21"   # Kotlin and its Compose compiler plugin
ksp = "2.3.12"
compose-bom = "2026.09.00"
lifecycle = "2.11.0"
okhttp = "5.1.0"

[libraries]
compose-bom = { group = "androidx.compose", name = "compose-bom", version.ref = "compose-bom" }
lifecycle-runtime = { module = "androidx.lifecycle:lifecycle-runtime-compose", version.ref = "lifecycle" }
lifecycle-viewmodel = { module = "androidx.lifecycle:lifecycle-viewmodel-compose", version.ref = "lifecycle" }
okhttp = { module = "com.squareup.okhttp3:okhttp", version.ref = "okhttp" }
okhttp-logging = { module = "com.squareup.okhttp3:logging-interceptor", version.ref = "okhttp" }
junit = "junit:junit:4.13.1"
truth = { module = "com.google.truth:truth", version = "1.4.4" }
compose-ui = { module = "androidx.compose.ui:ui" }

[plugins]
android-application = { id = "com.android.application", version.ref = "agp" }
kotlin-compose = { id = "org.jetbrains.kotlin.plugin.compose", version.ref = "kotlin" }
ksp = { id = "com.google.devtools.ksp", version.ref = "ksp" }
"""

WRAPPER = """distributionBase=GRADLE_USER_HOME
distributionPath=wrapper/dists
distributionSha256Sum=0000000000000000000000000000000000000000000000000000000000000000
distributionUrl=https\\://services.gradle.org/distributions/gradle-9.1.0-bin.zip
networkTimeout=10000
"""

KOTLIN_MARKER = ("org.jetbrains.kotlin.plugin.compose", "org.jetbrains.kotlin.plugin.compose.gradle.plugin")


class UpgradeTest(unittest.TestCase):
    """summarize.py, then upgrade.py, on a project's catalog and wrapper; AGP and Gradle lookups are local files."""

    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        self.reports = self.work / "reports"
        (self.reports / "gradle").mkdir(parents=True)
        self.maven = self.work / "maven"
        self.maven.mkdir()
        self.distributions = self.work / "distributions"
        self.distributions.mkdir()
        self.project = self.work / "source"
        (self.project / "gradle/wrapper").mkdir(parents=True)
        self.catalog = self.project / "gradle/libs.versions.toml"
        self.wrapper = self.project / "gradle/wrapper/gradle-wrapper.properties"
        self.catalog.write_bytes(CATALOG.encode())
        self.wrapper.write_bytes(WRAPPER.encode())

    def upgrade(self, report):
        (self.reports / "gradle/report.json").write_text(json.dumps(report))
        summary = subprocess.run([sys.executable, "-I", str(RESOURCES / "summarize.py"), str(self.reports),
                                  "--android-maven", self.maven.as_uri()], capture_output=True, text=True,
                                 encoding="utf-8")
        self.assertIn(summary.returncode, (0, 1), summary.stderr)
        self.originals = {path: path.read_bytes() for path in (self.catalog, self.wrapper) if path.exists()}
        return self.rerun()

    def rerun(self, *options):
        """upgrade.py alone, on the files as they were before the first run (as the job resets them)."""
        for path, data in getattr(self, "originals", {}).items():
            path.write_bytes(data)
        result = subprocess.run([sys.executable, "-I", str(RESOURCES / "upgrade.py"), str(self.reports),
                                 str(self.project), "--repo-root", str(self.project),
                                 "--gradle-distributions", self.distributions.as_uri(), *options],
                                capture_output=True, text=True, encoding="utf-8")
        changed = (self.reports / "changed-files.txt").read_text(encoding="utf-8").split() \
            if (self.reports / "changed-files.txt").exists() else None
        return result, changed

    def catalog_lines(self):
        return self.catalog.read_bytes().decode().splitlines()

    def test_applies_each_item_to_its_version_declaration_and_changes_nothing_else(self):
        write_common_jar(self.maven, "32.5.3", "9.6.0")
        self.wrapper.write_bytes(WRAPPER.replace("9.1.0", "9.6.0").encode())
        result, changed = self.upgrade(gradle_report(outdated=[
            (*AGP_MARKER, "9.3.1", "9.5.3"),
            ("com.android.tools.lint", "lint-gradle", "32.3.1", "32.5.3"),
            (*KOTLIN_MARKER, "2.4.21", "2.5.0"),
            ("org.jetbrains.kotlin", "kotlin-stdlib", "2.4.21", "2.5.0"),
            ("com.google.devtools.ksp", "com.google.devtools.ksp.gradle.plugin", "2.3.12", "2.3.15"),
            ("androidx.compose", "compose-bom", "2026.09.00", "2026.12.00"),
            ("androidx.lifecycle", "lifecycle-runtime-compose", "2.11.0", "2.11.1"),
            ("androidx.lifecycle", "lifecycle-viewmodel-compose", "2.11.0", "2.11.1"),
            ("junit", "junit", "4.13.1", "4.13.2"),
            ("com.google.truth", "truth", "1.4.4", "1.4.5"),
        ], running="9.6.0"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(changed, ["gradle/libs.versions.toml"])
        expected = (CATALOG.replace('agp = "9.3.1"', 'agp = "9.5.3"')
                    .replace('kotlin = "2.4.21"   #', 'kotlin = "2.5.0"   #')
                    .replace('ksp = "2.3.12"', 'ksp = "2.3.15"')
                    .replace('compose-bom = "2026.09.00"', 'compose-bom = "2026.12.00"')
                    .replace('lifecycle = "2.11.0"', 'lifecycle = "2.11.1"')
                    .replace('"junit:junit:4.13.1"', '"junit:junit:4.13.2"')
                    .replace('version = "1.4.4"', 'version = "1.4.5"'))
        self.assertEqual(self.catalog.read_bytes().decode(), expected)
        self.assertEqual(self.wrapper.read_bytes().decode(), WRAPPER.replace("9.1.0", "9.6.0"))
        self.assertNotIn("Not applied", result.stdout)
        self.assertIn("- AGP 9.3.1 -> 9.5.3\n", result.stdout)
        message = (self.reports / "commit-message.txt").read_text(encoding="utf-8")
        self.assertTrue(message.startswith("build: update dependencies from the weekly report\n\n- AGP 9.3.1 -> 9.5.3\n"))

    def test_a_version_ref_shared_with_an_up_to_date_library_is_not_changed(self):
        result, changed = self.upgrade(gradle_report(
            outdated=[("com.squareup.okhttp3", "okhttp", "5.1.0", "5.2.0")],
            current=[("com.squareup.okhttp3", "logging-interceptor", "5.1.0")]))
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertEqual(changed, [])
        self.assertEqual(self.catalog.read_bytes().decode(), CATALOG)
        self.assertIn("version.ref okhttp is shared with com.squareup.okhttp3:logging-interceptor", result.stdout)
        self.assertIn("Applied:\n\n- Nothing.", result.stdout)

    def test_a_dependency_without_a_version_in_the_catalog_is_left_in_the_report(self):
        result, changed = self.upgrade(gradle_report(outdated=[
            ("com.github.triplet.play", "com.github.triplet.play.gradle.plugin", "4.0.0", "4.1.2"),
            ("androidx.compose.ui", "ui", "1.10.0", "1.11.0"),
            ("com.google.truth", "truth", "1.4.4", "1.4.5"),
        ]))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(changed, ["gradle/libs.versions.toml"])
        self.assertIn('truth = { module = "com.google.truth:truth", version = "1.4.5" }', self.catalog_lines())
        self.assertIn("com.github.triplet.play.gradle.plugin has no version to change in the catalog", result.stdout)
        self.assertIn("androidx.compose.ui:ui has no version to change in the catalog", result.stdout)

    def test_the_wrapper_follows_agp_with_its_checksum(self):
        write_common_jar(self.maven, "32.5.3", "9.6.0")
        (self.distributions / "gradle-9.6.0-bin.zip.sha256").write_text("ab" * 32 + "\n")
        result, changed = self.upgrade(gradle_report(outdated=[(*AGP_MARKER, "9.3.1", "9.5.3")],
                                                     running="9.1.0", gradle_update="9.9.4"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(changed, ["gradle/libs.versions.toml", "gradle/wrapper/gradle-wrapper.properties"])
        self.assertEqual(self.wrapper.read_bytes().decode(), WRAPPER
                         .replace("gradle-9.1.0-bin.zip", "gradle-9.6.0-bin.zip").replace("0" * 64, "ab" * 32))
        self.assertIn("- Gradle wrapper 9.1.0 -> 9.6.0 (needed by AGP 9.5.3)", result.stdout)

    def test_agp_stays_when_the_wrapper_checksum_cannot_be_read(self):
        write_common_jar(self.maven, "32.5.3", "9.6.0")
        result, changed = self.upgrade(gradle_report(outdated=[
            (*AGP_MARKER, "9.3.1", "9.5.3"),
            ("com.google.truth", "truth", "1.4.4", "1.4.5"),
        ], running="9.1.0"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(changed, ["gradle/libs.versions.toml"])
        self.assertIn('agp = "9.3.1"', self.catalog_lines())
        self.assertEqual(self.wrapper.read_bytes().decode(), WRAPPER)
        self.assertIn("AGP 9.3.1 -> 9.5.3: the checksum of Gradle 9.6.0 could not be read", result.stdout)

    def test_agp_stays_when_the_gradle_it_needs_is_unknown(self):
        result, changed = self.upgrade(gradle_report(outdated=[(*AGP_MARKER, "9.3.1", "9.5.3")]))
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertEqual(self.catalog.read_bytes().decode(), CATALOG)
        self.assertIn("AGP 9.3.1 -> 9.5.3: the Gradle version it needs is unknown", result.stdout)

    def test_the_job_can_apply_some_items_and_list_the_ones_that_failed(self):
        write_common_jar(self.maven, "32.5.3", "9.6.0")
        (self.distributions / "gradle-9.6.0-bin.zip.sha256").write_text("ab" * 32 + "\n")
        result, changed = self.upgrade(gradle_report(outdated=[
            (*AGP_MARKER, "9.3.1", "9.5.3"),
            ("androidx.compose", "compose-bom", "2026.09.00", "2026.12.00"),
            ("com.google.truth", "truth", "1.4.4", "1.4.5"),
        ], running="9.1.0"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.reports / "upgrade-units.txt").read_text(encoding="utf-8"),
                         "0\tAGP 9.3.1 -> 9.5.3\n1\tandroidx.compose:compose-bom 2026.09.00 -> 2026.12.00\n"
                         "2\tcom.google.truth:truth 1.4.4 -> 1.4.5\n")

        # An attempt with item 0 alone: its wrapper change comes with it, the others are listed as not tried.
        result, changed = self.rerun("--units", "0")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(changed, ["gradle/libs.versions.toml", "gradle/wrapper/gradle-wrapper.properties"])
        self.assertIn('agp = "9.5.3"', self.catalog_lines())
        self.assertIn('compose-bom = "2026.09.00"', self.catalog_lines())
        self.assertIn("Not in this attempt:\n\n- androidx.compose:compose-bom", result.stdout)

        # The final call: items 0 and 2 passed, item 1 failed.
        result, changed = self.rerun("--units", "0,2", "--failed", "1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.catalog.read_bytes().decode(), CATALOG.replace('agp = "9.3.1"', 'agp = "9.5.3"')
                         .replace('version = "1.4.4"', 'version = "1.4.5"'))
        self.assertIn("gradle-9.6.0-bin.zip", self.wrapper.read_bytes().decode())
        self.assertIn("- androidx.compose:compose-bom 2026.09.00 -> 2026.12.00: the build or tests failed with it",
                      result.stdout)
        self.assertNotIn("Not in this attempt", result.stdout)
        message = (self.reports / "commit-message.txt").read_text(encoding="utf-8")
        self.assertEqual(message, "build: update dependencies from the weekly report\n\n- AGP 9.3.1 -> 9.5.3\n"
                                  "- Gradle wrapper 9.1.0 -> 9.6.0 (needed by AGP 9.5.3)\n"
                                  "- com.google.truth:truth 1.4.4 -> 1.4.5\n")

        # Without the AGP item, the wrapper stays.
        result, changed = self.rerun("--units", "2", "--failed", "0,1")
        self.assertEqual(changed, ["gradle/libs.versions.toml"])
        self.assertIn("gradle-9.1.0-bin.zip", self.wrapper.read_bytes().decode())

    def test_an_unknown_or_repeated_item_number_is_an_error(self):
        result, changed = self.upgrade(gradle_report(outdated=[("com.google.truth", "truth", "1.4.4", "1.4.5")]))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for options in (("--units", "1"), ("--units", "0", "--failed", "0"), ("--units", "x")):
            with self.subTest(options=options):
                result, _ = self.rerun(*options)
                self.assertEqual(result.returncode, 2, result.stdout)

    def test_windows_line_endings_are_kept(self):
        self.catalog.write_bytes(CATALOG.replace("\n", "\r\n").encode())
        result, changed = self.upgrade(gradle_report(outdated=[("com.google.truth", "truth", "1.4.4", "1.4.5")]))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        text = self.catalog.read_bytes().decode()
        self.assertEqual(text, CATALOG.replace('version = "1.4.4"', 'version = "1.4.5"').replace("\n", "\r\n"))

    def test_a_project_without_a_catalog_changes_nothing(self):
        self.catalog.unlink()
        result, changed = self.upgrade(gradle_report(outdated=[("com.google.truth", "truth", "1.4.4", "1.4.5")]))
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertEqual(changed, [])
        self.assertIn("the project has no gradle/libs.versions.toml", result.stdout)


class CommitTest(unittest.TestCase):
    """commit.sh commits exactly the files upgrade.py changed, as Jenkins, or nothing."""

    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.repo = Path(work.name) / "source"
        self.reports = Path(work.name) / "reports"
        self.reports.mkdir()
        (self.repo / "gradle").mkdir(parents=True)
        (self.repo / "gradle/libs.versions.toml").write_text('[versions]\nagp = "9.3.1"\n')
        (self.repo / "README.md").write_text("App\n")
        self.git("init", "-q", "-b", "main")
        self.git("add", ".")
        self.git("-c", "user.name=Someone", "-c", "user.email=someone@example.com", "commit", "-q", "-m", "init")
        (self.reports / "commit-message.txt").write_text("build: update dependencies from the weekly report\n\n"
                                                         "- AGP 9.3.1 -> 9.5.3\n")
        (self.reports / "changed-files.txt").write_text("gradle/libs.versions.toml\n")
        (self.repo / "gradle/libs.versions.toml").write_text('[versions]\nagp = "9.5.3"\n')

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True, text=True, check=True).stdout

    def commit(self):
        env = dict(os.environ, DEPENDENCY_REPORT_DIR=str(self.reports))
        return subprocess.run([BASH, str(RESOURCES / "commit.sh")], cwd=self.repo, env=env, capture_output=True,
                              text=True)

    def test_commits_the_changed_files_as_jenkins(self):
        result = self.commit()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git("log", "-1", "--format=%an <%ae>%n%B").strip(),
                         "Jenkins <jenkins@jenkins.maksonlee.com>\n"
                         "build: update dependencies from the weekly report\n\n- AGP 9.3.1 -> 9.5.3")
        self.assertEqual(self.git("show", "--name-only", "--format=", "HEAD").split(), ["gradle/libs.versions.toml"])
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertIn("agp", (self.reports / "upgrade.diff").read_text())

    def test_another_tracked_change_stops_the_commit(self):
        (self.repo / "README.md").write_text("Changed by a build step\n")
        result = self.commit()
        self.assertEqual(result.returncode, 4)
        self.assertIn("differ from the files the upgrade changed", result.stderr)
        self.assertEqual(self.git("rev-list", "--count", "HEAD").strip(), "1")


class UpgradeStepTest(unittest.TestCase):
    """The order in vars/dependencyUpdates.groovy: verify, then commit, then a plain push."""

    STEP = (ROOT / "vars/dependencyUpdates.groovy").read_text(encoding="utf-8")

    def test_pushes_only_after_the_tests_and_the_commit_and_never_forces(self):
        body = self.STEP[self.STEP.index("def dependencyUpgrade(Map config)"):self.STEP.index("def dependencyUpgradeVerify(")]
        verify, commit, push = (body.index("dependencyUpgradeVerify(config, gradleDir, 'all')"),
                                body.index("tools/commit.sh"),
                                body.index("git push origin HEAD:refs/heads/${config.branch}"))
        self.assertLess(verify, commit)
        self.assertLess(commit, push)
        for forced in ("--force", "-f ", "+HEAD", "--mirror"):
            self.assertNotIn(forced, self.STEP)
        self.assertEqual(self.STEP.count("git push"), 1)

    def test_after_a_failure_only_the_items_that_passed_are_committed(self):
        body = self.STEP[self.STEP.index("def dependencyUpgrade(Map config)"):self.STEP.index("def dependencyUpgradeVerify(")]
        fallback = body[body.index("if (!dependencyUpgradeVerify(config, gradleDir, 'all'))"):body.index("tools/commit.sh")]
        # Each attempt adds one item to the kept ones; only a passing attempt keeps it.
        self.assertIn('apply("--units ${(kept + [i]).join(\',\')}")', fallback)
        self.assertIn("if (dependencyUpgradeVerify(config, gradleDir, \"item-${i}\")) {\n                kept << i", fallback)
        # The files committed are the kept items again, from the checked-out files, and nothing when none passed.
        self.assertIn('apply("--units=${kept.join(\',\')} --failed ${failed.join(\',\')}")', fallback)
        self.assertIn("error('The build or tests failed with every update", fallback)
        self.assertIn("sh 'git -C source checkout --quiet -- .'", body)

    def test_runs_the_ci_gradle_script(self):
        self.assertIn("libraryResource('android/ci/gradle.sh')", self.STEP)
        self.assertTrue((ROOT / "resources/android/ci/gradle.sh").is_file())


if __name__ == "__main__":
    unittest.main()
