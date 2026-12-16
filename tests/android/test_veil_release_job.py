"""Text checks of the veil-android release job: what it runs before it signs (veil-android plan phase 6j)."""

import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
JOB = (ROOT / "Jenkinsfile/android/veil-android/release/Jenkinsfile").read_text(encoding="utf-8")
UPLOAD = (ROOT / "vars/playUpload.groovy").read_text(encoding="utf-8")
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

    def test_the_listing_mode_builds_nothing_and_reads_no_upload_key(self):
        # veil-android DEC-SRC-526: PLAY_TRACK listing only lays out and replaces the store listing.
        self.assertIn("choices: ['alpha', 'listing']", JOB)
        skip = "when { expression { params.PLAY_TRACK != 'listing' } }"
        for stage in ("stage('Test, lint and build the unsigned bundle')", "stage('Sign and verify')"):
            start = JOB.index(stage)
            self.assertIn(skip, JOB[start:start + 150], stage)
        self.assertLess(JOB.index("stage('Sign and verify')"), JOB.index("withVault("))
        for stage in ("stage('Approve Google Play upload')", "stage('Publish to Google Play')"):
            start = JOB.index(stage)
            self.assertIn("params.PUBLISH_TO_PLAY && params.PLAY_TRACK != 'listing'", JOB[start:start + 200], stage)
        notes = JOB.index("# The notes Play will show for this version")
        self.assertIn('if [[ "$PLAY_TRACK" == listing ]]; then\n  exit 0\nfi', JOB[notes - 200:notes])

    def test_the_store_listing_changes_only_after_an_approval_that_names_its_plan(self):
        layout = JOB.index("stage('Lay out the store listing')")
        self.assertIn("source/scripts/play-listing.py source/distribution/google-play .ci/play-listing", JOB[layout:])
        self.assertIn("playUpload.planStoreListing(metadataRoot: '.ci/play-listing')", JOB[layout:])
        self.assertIn("archiveArtifacts artifacts: '.ci/play/store-listing-plan.json'", JOB[layout:])
        approve = JOB.index("stage('Approve the store listing')")
        update = JOB.index("stage('Update the store listing')")
        approval = JOB[approve:update]
        for named in ("${env.RELEASE_COMMIT}", "${env.CI_JOB} #${params.CI_BUILD} passed",
                      "${env.PLAY_LISTING_PLAN_SHA256}", "${env.PLAY_LISTING_SUMMARY}", "for review"):
            self.assertIn(named, approval)
        self.assertIn("params.PUBLISH_TO_PLAY && params.PLAY_TRACK == 'listing'", approval)
        self.assertIn("params.PUBLISH_TO_PLAY && params.PLAY_TRACK == 'listing'", JOB[update:update + 200])
        self.assertEqual(JOB.count("playUpload.storeListing("), 1)
        self.assertGreater(JOB.index("playUpload.storeListing("), update)
        self.assertIn("planSha256: env.PLAY_LISTING_PLAN_SHA256", JOB[update:])

    def test_only_the_listing_update_reads_the_play_service_account(self):
        plan = UPLOAD[UPLOAD.index("def planStoreListing("):UPLOAD.index("def storeListing(")]
        apply = UPLOAD[UPLOAD.index("def storeListing("):]
        self.assertNotIn("withPlayService", plan)
        self.assertIn("withPlayService {", apply)
        self.assertIn("play_store_listing.py apply", apply)
        self.assertIn('rm -f -- "$play_json"', apply)
        self.assertIn("!(cfg.planSha256 ==~ /^[0-9a-f]{64}$/)", apply)

    def test_no_step_builds_the_debug_manifest(self):
        # Each build type's unit tests declare that build type's merged manifest as an input.
        self.assertFalse("processDebugMainManifest" in JOB, "the job still builds the debug manifest")


if __name__ == "__main__":
    unittest.main()
