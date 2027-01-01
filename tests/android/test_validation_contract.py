"""Exercise the scripts of androidValidation and its Jenkins contract without Gradle, devices, Docker or Jenkins."""

import hashlib
import importlib.util
import json
import os
import re
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "resources/android/validation"
STEP = (ROOT / "vars/androidValidation.groovy").read_text(encoding="utf-8")
JOB = (ROOT / "Jenkinsfile/android/bluetoothfinder/validate/Jenkinsfile").read_text(encoding="utf-8")
CI = (ROOT / "Jenkinsfile/android/bluetoothfinder/ci/Jenkinsfile").read_text(encoding="utf-8")
START = 1_800_000_000

spec = importlib.util.spec_from_file_location("validation_judge", SCRIPTS / "judge.py")
judging = importlib.util.module_from_spec(spec)
spec.loader.exec_module(judging)


def environment(settings):
    env = {name: value for name, value in os.environ.items() if not name.startswith("NATIVE_ANDROID_")}
    return {**env, **{f"NATIVE_ANDROID_{key}": str(value) for key, value in settings.items()}}


class Workspace(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.workspace = Path(folder.name)
        self.source = self.workspace / "source"
        self.evidence = self.workspace / "evidence"
        self.source.mkdir()
        self.evidence.mkdir()
        self.git("init", "--quiet", "-b", "2.x")

    def git(self, *args, **settings):
        return subprocess.run(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=ci@example.invalid", *args],
            cwd=self.source, capture_output=True, check=True, text=True, env={**os.environ, **settings},
        ).stdout.strip()

    def commit(self, minute, message="Change the app"):
        """A commit made so many minutes after START, which is on the branch from then on."""
        when = f"@{START + minute * 60} +0000"
        self.git("commit", "--quiet", "--allow-empty", "-m", f"{message} {minute}", GIT_COMMITTER_DATE=when, GIT_AUTHOR_DATE=when)
        commit = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/2.x", commit)
        return commit


class PushedRevisionTest(Workspace):
    def revision(self, minute, previous="", ref="", expect=0):
        """What a build that was started in this minute validates, now that it has the executor."""
        self.git("checkout", "--quiet", "2.x")
        result = subprocess.run(["bash", str(SCRIPTS / "pushed-revision.sh")], cwd=self.source, capture_output=True, text=True, env=environment({
            "BRANCH": "2.x", "GIT_REF": ref, "PREVIOUS_COMMIT": previous, "STARTED_MILLIS": (START + minute * 60) * 1000 + 250}))
        self.assertEqual(result.returncode, expect, result.stderr)
        if expect == 0:
            self.assertEqual(result.stdout.strip(), self.git("rev-parse", "HEAD"))
        return result.stdout.strip()

    def test_every_push_is_validated_as_it_was_however_long_its_build_waited(self):
        before = self.commit(0)
        self.commit(10)
        first = self.commit(11)     # Pushed with the one before it, in minute 12.
        second = self.commit(20)    # Pushed in minute 20, while the first build still waits.
        third = self.commit(31)
        self.assertEqual(first, self.revision(12, before))
        self.assertEqual(second, self.revision(20, first))
        self.assertEqual(third, self.revision(33, second))

    def test_a_wrong_clock_never_hides_a_new_revision(self):
        before = self.commit(0)
        late = self.commit(10)      # The computer that made it was minutes ahead of Jenkins.
        self.assertEqual(late, self.revision(5, before))
        # Nothing new at all: a build that somebody started by hand.
        self.assertEqual(late, self.revision(50, late))
        # Without a build before it, or after the branch was rewritten.
        for previous in ("", "0" * 40, "not a commit"):
            self.assertEqual(late, self.revision(50, previous))
        self.assertEqual(late, self.revision(-5))

    def test_a_named_revision_has_to_be_on_the_branch(self):
        older, tip = self.commit(0), self.commit(10)
        self.assertEqual(older, self.revision(50, tip, ref=older))
        self.git("checkout", "--quiet", "-b", "other")
        self.git("commit", "--quiet", "--allow-empty", "-m", "Not pushed to the branch")
        elsewhere = self.git("rev-parse", "HEAD")
        for ref in (elsewhere, older[:12], "2.x", "HEAD", "0" * 40, "--help"):
            with self.subTest(ref=ref):
                self.assertEqual("", self.revision(50, ref=ref, expect=1))

    def test_a_shallow_or_dirty_checkout_is_refused(self):
        self.commit(0)
        (self.source / "left-over").write_text("x")
        self.revision(50, expect=1)


class RunTest(Workspace):
    def run_script(self, mode, gradle="0", tool="exit 0", **more):
        script = self.source / "tool/test/run_all_tests.sh"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text(f'#!/bin/bash\nprintf "%s\\n" "$@" > ../arguments\n{tool}\n')
        (self.evidence / "gradle.log").write_text("log")
        settings = {"DEVICE_CONFIG": "/devices.json", "VALIDATION_MODE": mode, "GRADLE_EXIT": gradle, **more}
        # What the shell of a build has: no profile has added anything to its PATH.
        shell = {"PATH": "/usr/bin:/bin", "HOME": str(self.workspace / "home"), "ANDROID_HOME": str(self.workspace / "sdk")}
        return subprocess.Popen(["bash", str(SCRIPTS / "run.sh")], cwd=self.workspace, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                env={**environment(settings), **shell})

    def arguments(self, *args, **more):
        with self.run_script(*args, **more) as process:
            process.communicate(timeout=20)
        return process.returncode, (self.workspace / "arguments").read_text().splitlines()

    def test_the_modes_of_the_project(self):
        common = ["--gradle-log", str(self.evidence / "gradle.log"), "--gradle-exit", "0", "--output-dir", str(self.evidence / "validation")]
        self.assertEqual((0, ["--full", "--config", "/devices.json", *common]), self.arguments("full"))
        self.assertEqual((0, ["--full", "--release", "--config", "/devices.json", *common]), self.arguments("full-release"))
        # After a failed build no device is reserved or touched.
        code, arguments = self.arguments("host", gradle="1", tool="exit 1")
        self.assertEqual((1, "--host-only"), (code, arguments[0]))
        self.assertNotIn("--config", arguments)

    def test_the_project_finds_the_commands_for_the_devices(self):
        commands = [self.workspace / name for name in ("sdk/platform-tools/adb", "home/.local/bin/phone-test", "home/.local/bin/win-emulator")]
        for command in commands:
            command.parent.mkdir(parents=True, exist_ok=True)
            command.write_text("#!/bin/bash\n")
            command.chmod(0o755)
        code, _ = self.arguments("full", tool="command -v adb phone-test win-emulator > ../commands")
        self.assertEqual((0, [str(command) for command in commands]), (code, (self.workspace / "commands").read_text().splitlines()))

    def test_the_exit_status_is_that_of_the_project(self):
        for status in (1, 3, 7):
            self.assertEqual(status, self.arguments("full", tool=f"exit {status}")[0])

    def test_an_aborted_build_lets_the_project_put_the_devices_back(self):
        process = self.run_script("full", tool="trap 'echo restored > ../restored; exit 3' TERM\ntouch ../running\nwhile :; do sleep 0.05; done")
        deadline = time.monotonic() + 20
        while not (self.workspace / "running").exists():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        process.send_signal(signal.SIGTERM)
        process.communicate(timeout=20)
        self.assertEqual((3, "restored\n"), (process.returncode, (self.workspace / "restored").read_text()))

    def test_an_unknown_mode_runs_nothing(self):
        with self.run_script("sound") as process:
            process.communicate(timeout=20)
        self.assertNotEqual(0, process.returncode)
        self.assertFalse((self.workspace / "arguments").exists())


class JudgeTest(Workspace):
    def setUp(self):
        super().setUp()
        self.head = self.commit(0)
        (self.evidence / "validation/apk").mkdir(parents=True)
        lines = []
        for name in ("app", "test"):
            content = name.encode() * 10
            (self.evidence / f"validation/apk/{name}.apk").write_bytes(content)
            lines.append(f"{hashlib.sha256(content).hexdigest()}  apk/debug/app/{name}.apk")
        (self.evidence / "SHA256SUMS").write_text("\n".join(lines) + "\n")

    def summary(self, **changes):
        summary = {"mode": "full", "release": False, "complete": True, "exitStatus": 0, "finished": "2027-01-01T10:00:00+08:00", "problems": [],
                   "failed": [], "blocked": [], "source": {"revision": self.head, "changedDuringTheRun": False},
                   "stages": [{"name": "gradle", "status": "passed"}, {"name": "android-15:suite", "status": "passed"}]}
        for name, value in changes.items():
            summary[name] = {**summary[name], **value} if name == "source" else value
        (self.evidence / "validation/summary.json").write_text(json.dumps(summary))

    def judge(self, status=0, mode="full", commit=None):
        code = judging.main(["--evidence", str(self.evidence), "--source", str(self.source), "--commit", commit or self.head,
                             "--mode", mode, "--exit", str(status)])
        verdict = json.loads((self.evidence / "verdict.json").read_text())
        self.assertEqual({0: "passed", 1: "failed", 3: "blocked"}[code], verdict["verdict"])
        self.assertEqual(code == 0, not verdict["reasons"])
        return verdict["verdict"]

    def test_only_a_complete_pass_of_this_revision_passes(self):
        self.summary()
        self.assertEqual("passed", self.judge())
        self.summary(release=True)
        self.assertEqual("passed", self.judge(mode="full-release"))

    def test_what_could_not_run_is_blocked_and_not_passed(self):
        blocked = [{"name": "gradle", "status": "passed"}, {"name": "android-8:suite", "status": "blocked"}]
        self.summary(complete=False, exitStatus=3, stages=blocked, blocked=[{"stage": "android-8:suite"}])
        self.assertEqual("blocked", self.judge(3))
        self.summary(complete=False, exitStatus=3, problems=["Without any result: pages"])
        self.assertEqual("blocked", self.judge(3))

    def test_a_failure_wins_over_everything(self):
        stages = [{"name": "a", "status": "failed"}, {"name": "b", "status": "blocked"}]
        for status in (1, 3, 0):
            self.summary(complete=False, exitStatus=status, stages=stages, failed=["a"])
            self.assertEqual("failed", self.judge(status), status)

    def test_a_good_exit_status_cannot_replace_the_evidence(self):
        self.assertEqual("failed", self.judge(), "No summary")
        (self.evidence / "validation/summary.json").write_text("{")
        self.assertEqual("failed", self.judge(), "Half a summary")
        for name, changes in {
            "a part": {"mode": "host"}, "a resumed run": {"mode": "resume"}, "not for a release": {"release": True},
            "another revision": {"source": {"revision": "0" * 40}}, "changed files": {"source": {"changedDuringTheRun": True}},
            "cut off": {"finished": None}, "nothing ran": {"stages": []}, "another status": {"exitStatus": 3},
        }.items():
            with self.subTest(name):
                self.summary(**changes)
                self.assertEqual("failed", self.judge())
        # Neither do a status and a summary that leave something out together.
        for name, changes in {"not complete": {"complete": False}, "a stage that did not run": {"stages": [{"name": "a", "status": "not run"}]}}.items():
            with self.subTest(name):
                self.summary(**changes)
                self.assertEqual("blocked", self.judge())
        self.summary()
        self.assertEqual("failed", self.judge(mode="full-release"))
        self.assertEqual("failed", self.judge(status=2))

    def test_the_devices_have_tested_the_apks_of_this_build(self):
        self.summary()
        (self.evidence / "validation/apk/app.apk").write_bytes(b"another build")
        self.assertEqual("failed", self.judge())
        (self.evidence / "validation/apk/app.apk").unlink()
        self.assertEqual("failed", self.judge())
        (self.evidence / "SHA256SUMS").unlink()
        self.assertEqual("failed", self.judge())

    def test_the_checkout_is_still_the_revision(self):
        self.summary()
        (self.source / "left-over").write_text("x")
        self.assertEqual("failed", self.judge())
        (self.source / "left-over").unlink()
        self.assertEqual("passed", self.judge())
        self.commit(1)
        self.assertEqual("failed", self.judge())


class JobContractTest(unittest.TestCase):
    def test_the_step_loads_every_script(self):
        self.assertEqual({path.name for path in SCRIPTS.iterdir() if path.is_file()},
                         set(re.findall(r"libraryResource\('android/validation/([^']+)'\)", STEP)))

    def test_every_push_has_a_build_of_its_own(self):
        code = "\n".join(line for line in STEP.splitlines() if not line.strip().startswith("//"))
        self.assertIn("githubPush()", code)
        self.assertNotIn("disableConcurrentBuilds", code)
        # The executor and the stage timeouts come after the build has started, so waiting costs nothing.
        self.assertLess(code.index("agent none"), code.index("agent { label 'ssh-agent-with-docker' }"))
        self.assertNotIn("timeout(", code[:code.index("stages {")])
        self.assertIn('"NATIVE_ANDROID_STARTED_MILLIS=${currentBuild.startTimeInMillis}"', code)
        self.assertIn("env.NATIVE_ANDROID_SOURCE_COMMIT = sh(", code)
        self.assertNotIn("validate", re.sub(r"(?m)^//.*$", "", CI))

    def test_only_a_complete_pass_is_green(self):
        run = STEP[STEP.index("def androidValidationRun"):]
        self.assertRegex(run, r"if \(!built\) \{\s+error ")
        self.assertRegex(run, r"if \(exitCode == 3\) \{[^}]*unstable\([^}]*\} else if \(exitCode != 0\) \{\s+error ")
        self.assertLess(run.index("android/validation/run.sh"), run.index("android/validation/judge.py"))
        self.assertNotIn("SUCCESS", STEP)

    def test_it_reads_no_secret_and_starts_no_microphone(self):
        texts = [STEP, JOB, *(path.read_text(encoding="utf-8") for path in SCRIPTS.iterdir() if path.is_file())]
        for forbidden in ("withVault", "keystore", "play-service", "two-phones:sound", "--only", "acoustic", "scrcpy", "signing."):
            for text in texts:
                self.assertNotIn(forbidden, text)
        self.assertNotRegex(JOB, r"':app:(bundle|package|assemble)Release")

    def test_bluetoothfinder_validates_what_its_ci_builds(self):
        def setting(text, name):
            return re.search(rf"(?ms)^    {name}: (\[.*?\n    \]|[^\n]+?),?(?: //[^\n]*)?$", text)[1]
        for name in ("repo", "branch", "gradleTasks", "memoryGb", "gradleProperties", "debugApkModules", "androidTestModules", "unitTestTasks"):
            self.assertEqual(setting(CI, name), setting(JOB, name), name)
        self.assertIn("gradleProperties: [isolatedTestApp: 'true']", JOB)
        others = [path for path in ROOT.glob("Jenkinsfile/**/Jenkinsfile") if "androidValidation(" in path.read_text(encoding="utf-8")]
        self.assertEqual([ROOT / "Jenkinsfile/android/bluetoothfinder/validate/Jenkinsfile"], others)


if __name__ == "__main__":
    unittest.main()
