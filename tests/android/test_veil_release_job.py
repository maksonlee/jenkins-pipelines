"""Text checks of the veil-android release job: what it runs before it signs (veil-android plan phase 6j)."""

import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
JOB = (ROOT / "Jenkinsfile/android/veil-android/release/Jenkinsfile").read_text(encoding="utf-8")
NATIVE = "--manifest-path native/message-crypto/Cargo.toml --workspace --locked --offline --jobs 1"


class VeilReleaseJobTest(unittest.TestCase):
    def test_every_gradle_run_skips_the_shared_build_cache(self):
        # The agent's Gradle home is shared by every project's CI, so the signed bundle builds without its outputs.
        common = re.search(r"def common = \[(.*?)\]", JOB, re.S)
        self.assertIsNotNone(common)
        self.assertIn("'--no-build-cache'", common.group(1))

    def test_the_native_tests_and_clippy_pass_before_the_upload_key_is_read(self):
        vault = JOB.index("withVault(")
        test = JOB.find(f"cargo test {NATIVE}")
        clippy = JOB.find(f"cargo clippy {NATIVE} --all-targets")
        self.assertNotEqual(test, -1)
        self.assertNotEqual(clippy, -1)
        self.assertLess(max(test, clippy), vault)
        self.assertIn("-- -D warnings", JOB[clippy:clippy + 200])

    def test_the_approval_says_the_native_tests_passed(self):
        approval = JOB[JOB.index("input message:"):JOB.index("stage('Publish to Google Play')")]
        self.assertIn("native crate's tests and Clippy passed", approval)

    def test_no_step_builds_the_debug_manifest(self):
        # Each build type's unit tests declare that build type's merged manifest as an input.
        self.assertFalse("processDebugMainManifest" in JOB, "the job still builds the debug manifest")


if __name__ == "__main__":
    unittest.main()
