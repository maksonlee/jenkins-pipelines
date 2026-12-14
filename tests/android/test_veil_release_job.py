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

    def test_the_release_takes_only_a_commit_whose_ci_passed(self):
        # veil-android plan phase 6m: the CI build named by CI_BUILD must have passed for the commit
        # to release, before anything is built or the upload key is read.
        self.assertIn("string(name: 'CI_BUILD'", JOB)
        copy = JOB.find("copyArtifacts(projectName: \"/${env.CI_JOB}\", selector: specific(params.CI_BUILD)")
        self.assertNotEqual(copy, -1, "the job doesn't fetch the named CI build's record")
        self.assertIn("filter: 'ci-passed.txt'", JOB[copy:copy + 200])
        compare = JOB.find("!= env.RELEASE_COMMIT", copy)
        self.assertNotEqual(compare, -1, "the record isn't compared with the commit to release")
        self.assertLess(compare, JOB.index("stage('Test, lint and build the unsigned bundle')"))
        self.assertIn("CI_JOB = 'android/veil-android/ci'", JOB)

    def test_the_approval_names_the_ci_build_and_the_checked_certificate(self):
        approval = JOB[JOB.index("input message:"):JOB.index("stage('Publish to Google Play')")]
        self.assertIn("${env.CI_JOB} #${params.CI_BUILD} passed", approval)
        self.assertIn("(matches Vault certificate_sha256)", approval)

    def test_the_signer_must_be_the_upload_certificate_in_vault(self):
        # veil-android plan phase 6m: the release guide says the job checks the upload certificate.
        verify = JOB[JOB.index("androidBundle.verify("):]
        self.assertIn("certificateVaultPath: env.UPLOAD_KEY_VAULT_PATH", verify[:verify.index(")")])

    def test_no_step_builds_the_debug_manifest(self):
        # Each build type's unit tests declare that build type's merged manifest as an input.
        self.assertFalse("processDebugMainManifest" in JOB, "the job still builds the debug manifest")


if __name__ == "__main__":
    unittest.main()
