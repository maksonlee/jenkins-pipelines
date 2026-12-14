"""Text checks of the two Veil CI jobs: they run the repositories' script tests (veil-android plan phase 6j, OP-17)."""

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


if __name__ == "__main__":
    unittest.main()
