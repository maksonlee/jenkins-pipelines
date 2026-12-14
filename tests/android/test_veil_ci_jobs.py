"""Text checks of the two Veil CI jobs: they run the repositories' script tests (veil-android plan phase 6j, OP-17),
and every Veil image installs its distribution packages from a fixed archive snapshot (plan phase 6m)."""

import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
ANDROID = (ROOT / "Jenkinsfile/android/veil-android/ci/Jenkinsfile").read_text(encoding="utf-8")
BACKEND = (ROOT / "Jenkinsfile/web/veil-backend/ci/Jenkinsfile").read_text(encoding="utf-8")
DISCOVER = re.compile(r"python3 -I -B -m unittest discover -s (\S+) -p 'test_\*\.py'")


def discovered(job):
    """The folders a job's unittest discovery runs, in the order they run."""
    return DISCOVER.findall(job)


class VeilCiJobsTest(unittest.TestCase):
    def test_the_android_job_runs_the_release_tools_tests_before_the_gate(self):
        self.assertEqual(discovered(ANDROID), ["scripts"])
        self.assertLess(ANDROID.index("unittest discover"), ANDROID.index("stage('Full gate')"))

    def test_the_android_job_records_a_passed_commit_for_the_release_job(self):
        # veil-android plan phase 6m: only a build that passed archives the commit it built, and only the
        # release job may copy it.
        self.assertIn("copyArtifactPermission('/android/veil-android/release')", ANDROID)
        success = ANDROID[ANDROID.index("success {"):ANDROID.index("cleanup {")]
        self.assertIn("git -C source rev-parse HEAD > ci-passed.txt", success)
        self.assertIn("archiveArtifacts artifacts: 'ci-passed.txt'", success)
        always = ANDROID[ANDROID.index("always {"):ANDROID.index("success {")]
        self.assertNotIn("ci-passed.txt", always)

    def test_the_backend_job_runs_the_backup_and_certificate_scripts_tests(self):
        self.assertEqual(discovered(BACKEND), ["server/deploy/backup", "server/deploy/tls"])

    def test_the_command_fails_when_a_script_test_fails_or_none_is_found(self):
        """The same command, on a folder whose test fails and on one without tests."""
        with tempfile.TemporaryDirectory() as folder:
            command = [sys.executable, "-I", "-B", "-m", "unittest", "discover", "-s", folder, "-p", "test_*.py"]
            empty = subprocess.run(command, capture_output=True, timeout=60)
            (Path(folder) / "test_broken.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n    def test_it(self):\n        self.fail('broken')\n")
            broken = subprocess.run(command, capture_output=True, timeout=60)
        self.assertNotEqual(empty.returncode, 0, "a folder without tests passed")
        self.assertNotEqual(broken.returncode, 0, "a failing test passed")


IMAGES = {
    "android ci": ROOT / "Jenkinsfile/android/veil-android/ci/Dockerfile",
    "backend ci": ROOT / "Jenkinsfile/web/veil-backend/ci/Dockerfile",
    "backend deploy": ROOT / "Jenkinsfile/web/veil-backend/deploy/Dockerfile",
}
SNAPSHOT = re.compile(r"^ARG (UBUNTU|DEBIAN)_SNAPSHOT=(\d{8}T\d{6}Z)$", re.M)


def apt_commands(dockerfile):
    """Each apt-get command of a Dockerfile, with its continuation lines joined."""
    text = dockerfile.replace("\\\n", " ")
    return [command.strip() for line in text.splitlines() for command in line.split("&&") if "apt-get" in command]


class VeilImagePackagesTest(unittest.TestCase):
    """veil-android plan phase 6m (review D15): the deploy image's cross toolchain links the production server, and
    every image installed whatever its distribution published that day. Each now installs from one dated snapshot of
    the archive, so a rebuild gets the same packages and their dependencies until the date is changed."""

    def test_every_image_installs_from_one_dated_snapshot(self):
        for name, path in IMAGES.items():
            with self.subTest(name):
                text = path.read_text(encoding="utf-8")
                dates = SNAPSHOT.findall(text)
                self.assertEqual(len(dates), 1, "one snapshot date")
                distribution = dates[0][0]
                commands = apt_commands(text)
                self.assertTrue(commands)
                if distribution == "UBUNTU":
                    for command in commands:
                        self.assertIn('--snapshot "${UBUNTU_SNAPSHOT}"', command)
                else:
                    first_apt = text.index("apt-get")
                    for archive in ("debian", "debian-security"):
                        self.assertLess(text.index(archive + " \"${DEBIAN_SNAPSHOT}\""), first_apt)
                    sources = text.index("> /etc/apt/sources.list.d/debian.sources")
                    self.assertLess(sources, first_apt, "the base image's sources are replaced before apt runs")
                    self.assertNotIn("deb.debian.org", text)

    def test_a_debian_image_uses_the_snapshot_its_base_image_was_built_from(self):
        for name in ("backend ci", "backend deploy"):
            with self.subTest(name):
                text = IMAGES[name].read_text(encoding="utf-8")
                self.assertIn('grep -qF "snapshot.debian.org/archive/debian/${DEBIAN_SNAPSHOT}" '
                              '/etc/apt/sources.list.d/debian.sources', text)

    def test_the_backend_images_share_their_base_and_snapshot(self):
        ci, deploy = (IMAGES[name].read_text(encoding="utf-8") for name in ("backend ci", "backend deploy"))
        base = re.compile(r"^FROM (\S+)$", re.M)
        self.assertEqual(base.findall(ci), base.findall(deploy))
        self.assertEqual(SNAPSHOT.findall(ci), SNAPSHOT.findall(deploy))


if __name__ == "__main__":
    unittest.main()
