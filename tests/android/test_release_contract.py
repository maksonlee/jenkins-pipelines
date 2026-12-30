"""Exercise the androidRelease library scripts with fake Java tools; no Gradle, Play, Vault or real keys."""

import base64
import hashlib
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
BASH = os.environ.get("BASH", "bash")
STEP = (ROOT / "vars/androidRelease.groovy").read_text(encoding="utf-8")
BUNDLE = (ROOT / "vars/androidBundle.groovy").read_text(encoding="utf-8")
UPLOAD = (ROOT / "vars/playUpload.groovy").read_text(encoding="utf-8")
RELEASE = (ROOT / "vars/playRelease.groovy").read_text(encoding="utf-8")
FLUTTER_RELEASE = (ROOT / "vars/flutterRelease.groovy").read_text(encoding="utf-8")
SCRIPTS = ROOT / "resources/android/release"
RESOLVE, VERIFY, STAGE = (
    (SCRIPTS / name).read_text(encoding="utf-8")
    for name in ("resolve-commit.sh", "verify-aab.sh", "stage-verified-aab.sh")
)
SIGNER = "AB" * 32


class AndroidReleaseContractTest(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.workspace = Path(workspace.name)
        self.bin = self.workspace / "bin"
        self.bin.mkdir()

    def run_bash(self, script, settings=None, cwd=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("RELEASE_", "PLAY_", "BUNDLETOOL_", "EXPECTED_"))}
        env["PATH"] = f"{self.bin}{os.pathsep}{env['PATH']}"
        env.update(settings or {})
        return subprocess.run([BASH], cwd=cwd or self.workspace, input=script.encode(), capture_output=True, env=env)

    def exe(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/bash\n" + body, encoding="utf-8")
        path.chmod(0o755)

    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=ci@example.invalid", *args],
            cwd=self.workspace, capture_output=True, check=True, text=True,
        ).stdout.strip()

    def test_bash_syntax_and_step_loads_every_script(self):
        for script in (RESOLVE, VERIFY, STAGE):
            result = subprocess.run([BASH, "-n"], input=script.encode(), capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
        # Every script is loaded by a library step or, by name, by a release Jenkinsfile.
        loaded = set()
        for user in list(ROOT.glob("vars/*.groovy")) + list(ROOT.glob("Jenkinsfile/android/*/release/Jenkinsfile")):
            loaded |= set(re.findall(r"libraryResource\('android/release/([^']+\.sh)'\)", user.read_text(encoding="utf-8")))
        self.assertEqual(loaded, {p.name for p in SCRIPTS.glob("*.sh")})

    def test_no_release_job_puts_signing_passwords_on_the_gradle_command_line(self):
        self.assertIn("passSigningProperties    : cfg.get('passSigningProperties', false) as boolean", STEP)
        jobs = sorted(ROOT.glob("Jenkinsfile/android/*/release/Jenkinsfile"))
        self.assertGreaterEqual(len(jobs), 5)
        for job in jobs:
            self.assertNotIn("passSigningProperties: true", job.read_text(encoding="utf-8"), job)

    def test_parameters_reach_scripts_explicitly(self):
        # A job's first build exports no parameter environment variables, so scripts get them through withEnv.
        self.assertIn('playRelease.releaseNotes("${config.module}/src/main/play/release-notes", params.PLAY_TRACK,', STEP)
        self.assertIn('"PLAY_TRACK=${track}"', RELEASE)
        for argument in ("track: params.PLAY_TRACK", "releaseStatus: params.PLAY_RELEASE_STATUS",
                         "expectedSha256: env.RELEASE_AAB_SHA256"):
            self.assertIn(argument, STEP)
        for setting in ('"PLAY_TRACK=${cfg.track}"', '"PLAY_RELEASE_STATUS=${cfg.releaseStatus}"',
                        '"EXPECTED_AAB_SHA256=${cfg.expectedSha256}"', '"PLAY_ROLLOUT_FRACTION=${cfg.rolloutFraction ?: \'\'}"'):
            self.assertIn(setting, UPLOAD)

    def test_internal_bundle_only_verification_is_opt_in_and_keeps_version_preflight(self):
        self.assertIn("verifyInternalBundleOnly : cfg.verifyInternalBundleOnly == true", STEP)
        self.assertIn("verifyInternalBundleOnly: config.verifyInternalBundleOnly,", STEP)
        self.assertIn("'PLAY_VERIFY_INTERNAL_BUNDLE_ONLY=' + (cfg.verifyInternalBundleOnly == true ? 'true' : 'false')", UPLOAD)
        self.assertIn("if (cfg.verifyInternalDraft != true) {\n                sh libraryResource('play/play-preflight.sh')", UPLOAD)

    def test_internal_bundle_only_publish_restores_the_release_notes_from_the_signed_checkout(self):
        signing = STEP[STEP.index("stage('Verify AAB')"):STEP.index("stage('Verify Play listing metadata')")]
        self.assertIn("if (config.verifyInternalBundleOnly && params.PUBLISH_TO_PLAY) {\n"
                      "                                    stash name: 'android-release-notes', "
                      'includes: "${config.module}/src/main/play/release-notes/**"', signing)
        publication = STEP[STEP.index("stage('Publish to Google Play')"):STEP.index("stage('Identify existing Play release')")]
        clean = publication.index('deleteDir()')
        self.assertIn('config.verifyInternalBundleOnly', publication[:clean])
        restore = publication.index("unstash 'android-release-notes'", clean)
        self.assertIn('if (config.verifyInternalBundleOnly)', publication[clean:restore])
        self.assertLess(restore, publication.index('playUpload('))

    def test_vault_certificate_is_read_only_when_the_project_enables_it(self):
        lookup = BUNDLE.index("vaultKey: 'certificate_sha256'")
        self.assertLess(BUNDLE.index("if (cfg.certificateVaultPath) {"), lookup)
        self.assertEqual(BUNDLE.count("certificate_sha256'"), 1)
        self.assertIn('"RELEASE_VERIFY_SIGNER=${cfg.certificateVaultPath ? \'true\' : \'false\'}"', BUNDLE)
        self.assertIn("certificateVaultPath: config.verifyUploadCertificate ? config.keystoreVaultPath : null", STEP)
        self.assertNotIn("vaultKey", STEP)
        # The jobs with their own Jenkinsfile only record the signer, except veil-android's, which checks it against
        # the certificate stored with its upload key (veil-android plan phase 6m).
        for job in ROOT.glob("Jenkinsfile/android/*/release/Jenkinsfile"):
            text = job.read_text(encoding="utf-8")
            if job.parent.parent.name == "veil-android":
                self.assertIn("certificateVaultPath: env.UPLOAD_KEY_VAULT_PATH", text)
            else:
                self.assertNotIn("certificateVaultPath", text, job)
        self.assertIn("verifyUploadCertificate  : cfg.verifyUploadCertificate == true", STEP)
        self.assertNotIn("uploadCertificateSha256", STEP)

    def test_native_release_jobs_sign_with_the_shared_upload_key(self):
        shared = "secret/jenkins/mobile/shared/upload-key"
        self.assertIn(f"keystoreVaultPath        : (cfg.keystoreVaultPath ?: '{shared}') as String", STEP)
        self.assertNotIn("mobile/app", STEP)
        jobs = sorted(ROOT.glob("Jenkinsfile/android/*/release/Jenkinsfile"))
        self.assertGreaterEqual(len(jobs), 5)
        for job in jobs:
            text = job.read_text(encoding="utf-8")
            self.assertNotIn("secret/jenkins/mobile/app/", text, job)
            # termstay's own script reads its own key from a path kept outside this repository.
            if "androidRelease(" not in text and job.parent.parent.name != "termstay":
                self.assertIn(shared, text, job)

    def test_play_credentials_are_read_only_after_the_approval_input(self):
        # playUpload is the only place that reads the Play service account, and every caller reaches it after
        # its approval input.
        service = "secret/jenkins/mobile/shared/play-service"
        self.assertEqual(UPLOAD.count(service), 1)
        for step in ("play/play-preflight.sh", "play/play-upload.sh", "playRelease.releaseNotes(cfg.releaseNotesDir"):
            self.assertIn(step, UPLOAD)
        self.assertNotIn(service, STEP)
        self.assertNotIn("libraryResource('play/", STEP)
        self.assertGreater(STEP.index("playUpload("), STEP.index("input message:"))
        approve_listing = STEP.index("stage('Approve Play listing update')")
        apply_listing = STEP.index("stage('Update Play listing')")
        self.assertIn('input message:', STEP[approve_listing:apply_listing])
        self.assertIn('playUpload(', STEP[apply_listing:])
        self.assertIn("sh libraryResource('play/play-draft-listing.sh')", UPLOAD)
        self.assertIn("choices: config.tracks + config.metadataOperations", STEP)
        verify_only = STEP.index("stage('Test, lint, build & sign AAB')")
        self.assertIn("params.PLAY_TRACK in config.tracks", STEP[verify_only:verify_only + 150])
        callers = 0
        for user in list(ROOT.glob("vars/*.groovy")) + list((ROOT / "Jenkinsfile").rglob("Jenkinsfile")):
            text = user.read_text(encoding="utf-8")
            for call in ("playUpload(", "flutterAndroid.playPublish("):
                if call in text and "input message:" in text:
                    callers += 1
                    self.assertGreater(text.index(call), text.index("input message:"), user)
                elif call in text:
                    self.assertEqual(user.name, "flutterAndroid.groovy", user)
        self.assertEqual(callers, 3)
        self.assertIn("publishPlayListings: false", STEP)
        # Gradle only builds; no Gradle Play Publisher task or option is left in the step.
        for gone in ("publishRelease", "--artifact-dir", "playServiceVaultPath"):
            self.assertNotIn(gone, STEP)
        # The store listing goes only for projects that opt in.
        self.assertIn("metadataRoot: config.publishListingsWithRelease ? playRoot : ''", STEP)
        self.assertIn('"PLAY_METADATA_ROOT=${cfg.metadataRoot ?: \'\'}"', UPLOAD)
        self.assertNotIn("githubPush", STEP)

    def test_standard_native_releases_offer_internal_alpha_and_production_with_staged_rollout(self):
        self.assertIn("(cfg.tracks ?: ['internal', 'alpha', 'production']) as List", STEP)
        self.assertIn("(cfg.releaseStatuses ?: playRelease.allowedStatuses()) as List", STEP)
        # The guarded Internal modes keep their own tracks and statuses, without a staged rollout: the Internal
        # track alone, and for ijing-learning the closed testing track as well.
        guarded = {
            "ijing-learning": ["internal", "alpha"],
            "chinese-almanac": ["internal"],
            "phone-activity-observer": ["internal"],
        }
        checked = set()
        for jenkinsfile in sorted((ROOT / "Jenkinsfile/android").glob("*/release/Jenkinsfile")):
            text = jenkinsfile.read_text(encoding="utf-8")
            if "androidRelease(" not in text:
                continue
            project = jenkinsfile.parts[-3]

            def listed(name, default):
                match = re.search(name + r": \[([^\]]*)\]", text)
                return re.findall(r"'([^']+)'", match.group(1)) if match else default

            tracks = listed("tracks", ["internal", "alpha", "production"])
            statuses = listed("releaseStatuses", ["completed", "draft", "inProgress"])
            if project in guarded:
                self.assertEqual(tracks, guarded[project], project)
                self.assertNotIn("inProgress", statuses, project)
            else:
                self.assertTrue({"internal", "alpha", "production"} <= set(tracks), project)
                self.assertIn("inProgress", statuses, project)
            checked.add(project)
        self.assertEqual(len(checked), 11)

    def test_staged_rollout_fraction_is_validated_named_and_passed_to_the_upload(self):
        # Both release steps validate the fraction once, with the shared rule, and name and send that value.
        for step in (STEP, FLUTTER_RELEASE):
            self.assertIn("string(name: 'PLAY_ROLLOUT_FRACTION', defaultValue: '', trim: true,", step)
            resolve = step[step.index("stage('Resolve release')"):step.index("stage('Fetch code')")]
            self.assertIn("env.RELEASE_ROLLOUT_FRACTION = playRelease.rolloutFraction(track: params.PLAY_TRACK,\n"
                          "                                    tracks: config.tracks, status: params.PLAY_RELEASE_STATUS, "
                          "fraction: params.PLAY_ROLLOUT_FRACTION)", resolve)
            self.assertIn("checkoutReleaseCommit.gitRef(params.GIT_REF, config.branch)", resolve)
            self.assertIn("playRelease.destination(params.PLAY_TRACK, params.PLAY_RELEASE_STATUS, "
                          "env.RELEASE_ROLLOUT_FRACTION)", step)
            self.assertIn("rolloutFraction: env.RELEASE_ROLLOUT_FRACTION ?: ''", step)
            self.assertNotIn("PLAY_ROLLOUT_FRACTION?.trim()", step)
        rule = RELEASE[RELEASE.index("def rolloutFraction(Map release)"):RELEASE.index("def releaseNotes(")]
        self.assertIn("def staged = release.track in release.tracks && release.status == 'inProgress'", rule)
        self.assertIn("if (staged && !(fraction ==~ /^0?\\.[0-9]*[1-9][0-9]*$/)) {", rule)
        self.assertIn("if (!staged && fraction) {", rule)
        # The pattern accepts exactly the fractions greater than 0 and less than 1.
        pattern = re.compile(r"0?\.[0-9]*[1-9][0-9]*")
        for accepted in ("0.05", ".5", "0.999", "0.000001"):
            self.assertTrue(pattern.fullmatch(accepted), accepted)
        for refused in ("0", "0.0", ".000", "1", "1.0", "0.5.1", "-0.5", "5", "0,5", ""):
            self.assertFalse(pattern.fullmatch(refused), refused)
        self.assertIn("checkStatuses('androidRelease', config.releaseStatuses)", STEP)
        self.assertEqual(re.search(r"def allowedStatuses\(\) \{\n    return (\[.*\])", RELEASE).group(1),
                         "['completed', 'draft', 'inProgress']")
        # An existing Internal release named for a Default listing operation is still draft or completed.
        self.assertIn("unsupported Default listing release status", STEP)

    def test_release_steps_share_one_set_of_play_release_rules(self):
        flutter_helper = (ROOT / "vars/flutterAndroid.groovy").read_text(encoding="utf-8")
        self.assertIn("playRelease.checkTracks('androidRelease', config.tracks)", STEP)
        self.assertIn("playRelease.checkTracks(step, config.tracks)", flutter_helper)
        self.assertIn("releaseStatuses      : playRelease.allowedStatuses(),", flutter_helper)
        for step in (STEP, FLUTTER_RELEASE, flutter_helper):
            for gone in ("['internal', 'alpha', 'beta', 'production']", "gitRef != config.branch",
                         "toBigDecimal", "Replace the Google Play store listing"):
                self.assertNotIn(gone, step)
        self.assertIn("return ['internal', 'alpha', 'beta', 'production']", RELEASE)
        # The release notes are checked before the build with the tool the upload uses, outside the checkout, and
        # both upload approvals show them.
        fetch = STEP[STEP.index("stage('Fetch code')"):STEP.index("stage('Test, lint, build & sign AAB')")]
        self.assertIn('def notes = "${pwd(tmp: true)}/play-release-notes.json"\n', fetch)
        self.assertIn('playRelease.releaseNotes("${config.module}/src/main/play/release-notes", params.PLAY_TRACK,\n'
                      "                                        notes)\n", fetch)
        self.assertIn("env.PLAY_RELEASE_NOTES = playRelease.approvalNotes(notes)", fetch)
        self.assertIn("playRelease.releaseNotes(\"${env.PLAY_METADATA_ROOT}/release-notes\", track, "
                      "'.play-release-notes.json')", flutter_helper)
        self.assertIn("env.PLAY_RELEASE_NOTES = playRelease.approvalNotes('.play-release-notes.json')", flutter_helper)
        self.assertNotIn("python3", flutter_helper[flutter_helper.index("def loadReleaseNotes("):])
        for step in (STEP, FLUTTER_RELEASE):
            approval = step[step.index("stage('Approve Google Play upload')"):step.index("stage('Publish to Google Play')")
                            if "stage('Publish to Google Play')" in step else step.index("stage('Upload to Google Play')")]
            self.assertIn('Release notes: ${env.PLAY_RELEASE_NOTES}', approval)
        notes = RELEASE[RELEASE.index("def releaseNotes("):RELEASE.index("def approvalNotes(")]
        self.assertIn("def tool = \"${pwd(tmp: true)}/play-tools/release_notes.py\"", notes)
        self.assertIn("libraryResource('play/release_notes.py')", notes)
        self.assertIn('python3 -I "$RELEASE_NOTES_TOOL"', notes)
        # The own release Jenkinsfiles that resolve GIT_REF themselves use the same rule.
        for job in ("android/gst-stream-wall/release", "unity/math-runner-android-build-in-docker"):
            with self.subTest(job=job):
                jenkinsfile = (ROOT / "Jenkinsfile" / job / "Jenkinsfile").read_text(encoding="utf-8")
                self.assertIn("def gitRef = checkoutReleaseCommit.gitRef(params.GIT_REF, 'main')", jenkinsfile)
        # Both store-listing approvals are the same sentence.
        for step in (STEP, FLUTTER_RELEASE):
            approval = step[step.index("stage('Approve Play store listing')"):step.index("stage('Update Play store listing')")]
            self.assertIn("input message: playRelease.storeListingApproval(packageName: ", approval)

    def test_approvals_show_the_en_us_notes_or_else_the_first_language(self):
        rule = RELEASE[RELEASE.index("def approvalNotes("):RELEASE.index("def destination(")]
        code = re.search(r"python3 -I -c '([^']+)'", rule).group(1)
        for notes, shown in (({"zh-TW": "\u4fee\u6b63", "en-US": "Fixes\nand more"}, "Fixes\nand more"),
                             ({"zh-TW": "\u4fee\u6b63", "ja-JP": "\u4fee\u6b63\u3057\u305f"}, "\u4fee\u6b63\u3057\u305f")):
            with self.subTest(notes=notes):
                path = self.workspace / "notes.json"
                path.write_text(json.dumps(notes, ensure_ascii=False), encoding="utf-8")
                result = subprocess.run(["python3", "-I", "-c", code],
                                        env={"PATH": os.environ["PATH"], "RELEASE_NOTES_JSON": str(path)},
                                        capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr.decode())
                self.assertEqual(result.stdout.decode("utf-8").strip(), shown)

    def test_every_manual_release_and_deployment_checks_git_ref_with_one_rule(self):
        checkout = (ROOT / "vars/checkoutReleaseCommit.groovy").read_text(encoding="utf-8")
        rule = checkout[checkout.index("def gitRef(value, String branch)"):]
        self.assertIn("def ref = (value ?: '').toString().trim()", rule)
        self.assertIn("if (ref != branch && !(ref ==~ /^[0-9a-fA-F]{40}$/)) {", rule)
        self.assertIn('error "GIT_REF must be ${branch} or a full 40-character commit SHA"', rule)
        self.assertIn("return ref == branch ? ref : ref.toLowerCase()", rule)
        # The checkout uses the rule and passes the normalized reference to its script.
        self.assertIn("def ref = gitRef(cfg.gitRef, branch)", checkout)
        self.assertIn('"RELEASE_GIT_REF=${ref}"', checkout)
        # No other step or Jenkinsfile keeps its own copy. The default store listing save, which needs a SHA, is a
        # rule of its own.
        own = re.compile(r"""error ["']GIT_REF must be (?!a full commit SHA for a default store listing save)""")
        others = [path.relative_to(ROOT).as_posix()
                  for path in [*(ROOT / "vars").glob("*.groovy"), *(ROOT / "Jenkinsfile").rglob("Jenkinsfile")]
                  if path.name != "checkoutReleaseCommit.groovy" and own.search(path.read_text(encoding="utf-8"))]
        self.assertEqual(others, [])
        self.assertNotIn("def gitRef(", RELEASE)

    def test_store_listing_operation_plans_builds_nothing_and_applies_only_after_its_approval(self):
        self.assertIn("config.storeListingOperation = config.publishListingsWithRelease && !config.verifyInternalDraft &&\n"
                      "        !config.verifyInternalUpdate && !config.saveDefaultListing", STEP)
        self.assertIn("(config.storeListingOperation ? ['store-listing'] : [])", STEP)
        for stage in ("Test, lint, build & sign AAB", "Verify AAB"):
            start = STEP.index(f"stage('{stage}')")
            self.assertIn("when { expression { params.PLAY_TRACK in config.tracks } }", STEP[start:start + 150], stage)
        plan = STEP.index("stage('Plan Play store listing')")
        approve = STEP.index("stage('Approve Play store listing')")
        update = STEP.index("stage('Update Play store listing')")
        self.assertLess(plan, approve)
        self.assertLess(approve, update)
        planning = STEP[plan:STEP.index("stage('Verify Play Data safety declaration')")]
        self.assertIn("when { expression { params.PLAY_TRACK == 'store-listing' } }", planning)
        self.assertIn('playUpload.planStoreListing(\n                                    metadataRoot: "${config.module}/src/main/play")',
                      planning)
        guarded = STEP[STEP.index("stage('Verify Play listing metadata')"):plan]
        self.assertIn("playUpload.planListing(", guarded)
        self.assertIn('stash name: \'android-draft-listing\', includes: "${config.module}/src/main/play/**"', guarded)
        self.assertIn("archiveArtifacts artifacts: '.ci/play/store-listing-plan.json'", planning)
        approval = STEP[approve:update]
        self.assertNotIn("agent {", approval)
        for named in ("packageName: config.packageName", "commit: env.RELEASE_COMMIT", "summary: env.PLAY_LISTING_SUMMARY",
                      "planSha256: env.PLAY_LISTING_PLAN_SHA256", "input message:"):
            self.assertIn(named, approval)
        wording = RELEASE[RELEASE.index("def storeListingApproval(Map listing)"):]
        for named in ("${listing.packageName}", "${listing.metadataRoot}", "${listing.commit}", "${listing.summary}",
                      "${listing.planSha256}", "stops if changes are already in review"):
            self.assertIn(named, wording)
        applying = STEP[update:STEP.index("stage('Approve Play Data safety declaration')")]
        self.assertIn("params.PUBLISH_TO_PLAY && params.PLAY_TRACK == 'store-listing'", applying)
        self.assertIn("unstash 'android-store-listing'", applying)
        self.assertIn("planSha256: env.PLAY_LISTING_PLAN_SHA256", applying)
        self.assertEqual(STEP.count("playUpload.storeListing("), 1)

    def test_resolve_commit_requires_branch_history_clean_tree_and_no_forbidden_paths(self):
        self.git("init", "--quiet", "-b", "main")
        self.git("commit", "--quiet", "--allow-empty", "-m", "Release")
        release = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", release)

        ok = self.run_bash(RESOLVE, {"RELEASE_BRANCH": "main"})
        self.assertEqual(ok.returncode, 0, ok.stderr.decode())
        self.assertEqual(ok.stdout.decode().strip(), release)

        self.git("commit", "--quiet", "--allow-empty", "-m", "Not on main")
        outside = self.run_bash(RESOLVE, {"RELEASE_BRANCH": "main"})
        self.assertNotEqual(outside.returncode, 0)
        self.assertIn("refusing to expose signing credentials", outside.stderr.decode())
        self.assertFalse(outside.stdout)
        self.git("checkout", "--quiet", "--detach", release)

        forbidden = self.workspace / "app/src/main/assets/offline_pack.zip"
        forbidden.parent.mkdir(parents=True)
        forbidden.write_bytes(b"pack")
        self.git("add", "-A")
        self.git("commit", "--quiet", "-m", "Bundle a pack")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        rejected = self.run_bash(RESOLVE, {
            "RELEASE_BRANCH": "main", "RELEASE_FORBIDDEN_PATHS": "\napp/src/main/assets/offline_pack.zip\n"})
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("must not contain app/src/main/assets/offline_pack.zip", rejected.stderr.decode())

        (self.workspace / "untracked.txt").write_text("x", encoding="utf-8")
        dirty = self.run_bash(RESOLVE, {"RELEASE_BRANCH": "main"})
        self.assertNotEqual(dirty.returncode, 0)
        self.assertIn("dirty", dirty.stderr.decode())

    def test_default_listing_opt_in_and_approval_are_separate_from_bundle_publication(self):
        native_jobs = ROOT.glob("Jenkinsfile/android/*/release/Jenkinsfile")
        enabled = [
            job.parent.parent.name for job in native_jobs
            if "saveDefaultListing: true" in job.read_text(encoding="utf-8")
        ]
        self.assertCountEqual(enabled, ["chinese-almanac", "ijing-learning"])
        self.assertIn("config.saveDefaultListing ? ['default-listing'] : []", STEP)
        self.assertIn("GIT_REF must be a full commit SHA for a default store listing save", STEP)
        listing_stage = STEP.index("stage('Approve Play listing update')")
        inputs = STEP.index("if (params.PLAY_TRACK == 'default-listing') {", listing_stage)
        approval = STEP.index("input(id: 'ApproveDefaultListing'", inputs)
        dispatch = STEP.index('env.PLAY_LISTING_OPERATION = "${target.LISTING_OPERATION}-default"')
        update = STEP.index("stage('Update Play listing')")
        self.assertLess(approval, dispatch)
        self.assertLess(dispatch, update)
        self.assertIn("choice(name: 'LISTING_OPERATION', choices: ['save', 'submit']", STEP[inputs:approval])
        self.assertIn("any queued Play Console changes for this app for review", STEP[approval:dispatch])
        for stage in ("Test, lint, build & sign AAB", "Verify AAB", "Publish to Google Play"):
            declaration = STEP.index(f"stage('{stage}')")
            condition = next(line for line in STEP[declaration:].splitlines() if "when {" in line)
            self.assertIn("params.PLAY_TRACK in config.tracks", condition)

    def test_only_chinese_almanac_replaces_default_listing_graphics_and_the_approval_says_so(self):
        replacing = [
            job.parent.parent.name for job in ROOT.glob("Jenkinsfile/android/*/release/Jenkinsfile")
            if "replaceDefaultListingGraphics: true" in job.read_text(encoding="utf-8")
        ]
        self.assertEqual(replacing, ["chinese-almanac"])
        self.assertIn("replaceDefaultListingGraphics: cfg.replaceDefaultListingGraphics == true", STEP)
        self.assertIn("error 'androidRelease: replaceDefaultListingGraphics requires saveDefaultListing'", STEP)
        approval = STEP[STEP.index("input(id: 'ApproveDefaultListing'"):STEP.index("stage('Update Play listing')")]
        self.assertIn("(config.replaceDefaultListingGraphics ? 'A feature graphic or phone screenshot set on Play ' +",
                      approval)
        self.assertIn("the icons must already match.", approval)
        update = STEP[STEP.index("stage('Update Play listing')"):]
        self.assertIn("replaceGraphics: params.PLAY_TRACK == 'default-listing' && config.replaceDefaultListingGraphics",
                      update)
        self.assertIn('"PLAY_LISTING_REPLACE_GRAPHICS=${replaceGraphics}"', UPLOAD)
        self.assertIn("error 'playUpload: only a Default listing operation can replace graphics'", UPLOAD)

    def test_chinese_almanac_release_replaces_only_differing_phone_screenshots(self):
        almanac = (ROOT / "Jenkinsfile/android/chinese-almanac/release/Jenkinsfile").read_text(encoding="utf-8")
        for setting in ("tracks: ['internal']", "releaseStatuses: ['draft', 'completed']",
                        "verifyUploadCertificate: true", "publishListingsWithRelease: true",
                        "verifyInternalUpdate: true"):
            self.assertIn(setting, almanac)
        self.assertNotIn("updateInternalDescriptions", almanac)

    def test_ijing_completed_listing_status_is_separate_from_bundle_release_status(self):
        jobs = ROOT / "Jenkinsfile/android"
        ijing = (jobs / "ijing-learning/release/Jenkinsfile").read_text(encoding="utf-8")
        almanac = (jobs / "chinese-almanac/release/Jenkinsfile").read_text(encoding="utf-8")
        self.assertIn("releaseStatuses: ['completed']", ijing)
        self.assertIn("defaultListingStatuses: ['draft', 'completed']", ijing)
        self.assertNotIn("defaultListingStatuses", almanac)
        self.assertIn("choice(name: 'PLAY_RELEASE_STATUS', choices: config.releaseStatuses,", STEP)
        resolve = STEP[STEP.index("stage('Resolve release')"):STEP.index("stage('Fetch code')")]
        self.assertIn("!(params.PLAY_RELEASE_STATUS in config.releaseStatuses)", resolve)
        self.assertIn("releaseStatus: params.PLAY_RELEASE_STATUS,", STEP)

        approval = STEP[STEP.index("stage('Approve Play listing update')"):STEP.index("stage('Update Play listing')")]
        self.assertIn("if (config.defaultListingStatuses) {", approval)
        self.assertIn("choice(name: 'INTERNAL_STATUS', choices: config.defaultListingStatuses,", approval)
        self.assertIn(
            "def existingStatus = config.defaultListingStatuses ? target.INTERNAL_STATUS : params.PLAY_RELEASE_STATUS",
            approval,
        )
        self.assertIn("!(existingStatus in (config.defaultListingStatuses ?: config.releaseStatuses))", approval)
        self.assertIn("env.PLAY_LISTING_INTERNAL_STATUS = existingStatus", approval)
        self.assertIn("status: env.PLAY_LISTING_INTERNAL_STATUS, operation: env.PLAY_LISTING_OPERATION", STEP)

    def test_default_listing_shell_passes_the_approved_operation_and_cleans_up_on_failure(self):
        self.exe("python3", """set -eu
test "${PLAY_SERVICE_JSON_B64+unexpected}" != unexpected
test -f "$3"
test "$(cat "$3")" = fixture-service
printf '%s\\n' "$1" "$2" "${@:4}"
exit 7
""")
        wrapper = (ROOT / "resources/play/play-draft-listing.sh").read_text(encoding="utf-8")
        settings = {
            "PLAY_SERVICE_JSON_B64": base64.b64encode(b"fixture-service").decode("ascii"),
            "PLAY_PACKAGE_NAME": "com.maksonlee.chinesealmanac",
            "PLAY_DRAFT_VERSION_CODE": "1",
            "PLAY_DRAFT_AAB_SHA256": "b" * 64,
            "PLAY_METADATA_ROOT": "app/src/main/play",
            "PLAY_LISTING_PLAN_SHA256": "a" * 64,
            "PLAY_LISTING_INTERNAL_STATUS": "completed",
        }
        expected = [".ci/play/play_default_listing.py", "apply", "com.maksonlee.chinesealmanac", "1", "b" * 64,
                    "app/src/main/play", "a" * 64, "completed"]
        for operation, replace, extra in (
            ("save", None, []), ("submit", "false", []), ("submit", "true", ["replace-graphics"]),
        ):
            with self.subTest(operation=operation, replace=replace):
                run_settings = {**settings, "PLAY_LISTING_OPERATION": f"{operation}-default"}
                if replace is not None:
                    run_settings["PLAY_LISTING_REPLACE_GRAPHICS"] = replace
                result = self.run_bash(wrapper, run_settings)
                self.assertEqual(result.returncode, 7, result.stderr.decode())
                self.assertEqual(result.stdout.decode().splitlines(), expected + [operation] + extra)
                self.assertFalse(list(self.workspace.glob("play-service.*")))
        rejected = self.run_bash(wrapper, {**settings, "PLAY_LISTING_OPERATION": "submit-default",
                                           "PLAY_LISTING_REPLACE_GRAPHICS": "yes"})
        self.assertEqual(rejected.returncode, 2)
        self.assertEqual(rejected.stdout, b"")
        self.assertIn("PLAY_LISTING_REPLACE_GRAPHICS must be true or false", rejected.stderr.decode())
        self.assertFalse(list(self.workspace.glob("play-service.*")))

    def fake_bundle(self, package="com.example.app", signer=SIGNER, jar_report="jar verified.", entries="base/manifest/AndroidManifest.xml"):
        release_dir = self.workspace / "app/build/outputs/bundle/release"
        release_dir.mkdir(parents=True, exist_ok=True)
        aab = release_dir / "app-release.aab"
        aab.write_bytes(b"signed bundle fixture")
        bundletool = self.workspace / "bundletool.jar"
        bundletool.write_bytes(b"bundletool fixture")
        self.exe("java", f"""
case "$*" in
  *" validate "*) echo 'The App Bundle is valid.' ;;
  *"--xpath=/manifest/@package") echo '{package}' ;;
  *"--xpath=/manifest/@android:versionCode") echo '42' ;;
  *"--xpath=/manifest/@android:versionName") echo '1.2.3' ;;
  *) exit 64 ;;
esac
""")
        self.exe("jarsigner", f"echo '{jar_report}'\n")
        self.exe("keytool", f"echo 'Certificate fingerprints:'\necho '         SHA256: {':'.join(signer[i:i + 2] for i in range(0, 64, 2))}'\n")
        self.exe("unzip", f"printf '%s\\n' {entries}\n")
        return aab, {
            "RELEASE_AAB": str(aab.relative_to(self.workspace)),
            "RELEASE_PACKAGE": "com.example.app",
            "BUNDLETOOL_JAR": str(bundletool),
            "BUNDLETOOL_SHA256": hashlib.sha256(bundletool.read_bytes()).hexdigest(),
            "EXPECTED_UPLOAD_CERT_SHA256": SIGNER.lower(),
            "RELEASE_VERIFY_SIGNER": "true",
        }

    def test_verify_records_manifest_signer_and_checksum(self):
        aab, settings = self.fake_bundle()
        result = self.run_bash(VERIFY, settings)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        release_dir = aab.parent
        self.assertEqual((release_dir / "release-manifest.txt").read_text(),
                         f"package=com.example.app\nversionCode=42\nversionName=1.2.3\nsignerSha256={SIGNER}\n")
        self.assertEqual((release_dir / "app-release.aab.sha256").read_text(),
                         f"{hashlib.sha256(aab.read_bytes()).hexdigest()}  app-release.aab\n")
        self.assertIn("matches the approved upload certificate", result.stdout.decode())

    def test_verify_without_an_approved_certificate_records_the_signer_only(self):
        aab, settings = self.fake_bundle(signer="CD" * 32)
        del settings["EXPECTED_UPLOAD_CERT_SHA256"]
        settings["RELEASE_VERIFY_SIGNER"] = "false"
        result = self.run_bash(VERIFY, settings)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertIn("Google Play checks the upload key", result.stdout.decode())
        self.assertIn(f"signerSha256={'CD' * 32}", (aab.parent / "release-manifest.txt").read_text())
        self.assertTrue((aab.parent / "app-release.aab.sha256").exists())

        unsigned = self.fake_bundle(jar_report="jar verified. Warning: unsigned entries")[1]
        unsigned["RELEASE_VERIFY_SIGNER"] = "false"
        result = self.run_bash(VERIFY, unsigned)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unsigned entries", result.stderr.decode())

    def test_verify_fails_closed(self):
        cases = {
            "package": ({"package": "com.example.other"}, {}, "does not match com.example.app"),
            "signer": ({"signer": "CD" * 32}, {}, "does not match the approved upload certificate"),
            "unsigned": ({"jar_report": "jar verified. Warning: unsigned entries"}, {}, "unsigned entries"),
            "forbidden": ({"entries": "base/assets/offline_pack.zip"}, {"RELEASE_FORBIDDEN_AAB_ENTRY": r"offline_pack\.zip$"}, "matching"),
            "bundletool": ({}, {"BUNDLETOOL_SHA256": "0" * 64}, "pinned SHA-256"),
            "no signer": ({}, {"EXPECTED_UPLOAD_CERT_SHA256": ""}, "expected upload certificate"),
        }
        for name, (bundle, overrides, message) in cases.items():
            with self.subTest(name):
                aab, settings = self.fake_bundle(**bundle)
                result = self.run_bash(VERIFY, {**settings, **overrides})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr.decode())
                self.assertFalse((aab.parent / "app-release.aab.sha256").exists())

        aab, settings = self.fake_bundle()
        (aab.parent / "other.aab").write_bytes(b"second bundle")
        result = self.run_bash(VERIFY, settings)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("exactly one AAB", result.stderr.decode())

    def staged(self):
        aab, settings = self.fake_bundle()
        verified = self.run_bash(VERIFY, settings)
        self.assertEqual(verified.returncode, 0, verified.stderr.decode())
        stale = self.workspace / "app/build/outputs/play-publication/stale.aab"
        stale.parent.mkdir(parents=True)
        stale.write_bytes(b"stale bundle")
        return aab, {"RELEASE_AAB": settings["RELEASE_AAB"], "PUBLICATION_DIR": "app/build/outputs/play-publication"}

    def test_stage_copies_only_the_verified_bundle(self):
        aab, settings = self.staged()
        result = self.run_bash(STAGE, settings)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        publication = self.workspace / "app/build/outputs/play-publication"
        self.assertEqual(sorted(p.name for p in publication.iterdir()), ["app-release.aab"])
        self.assertEqual((publication / "app-release.aab").read_bytes(), aab.read_bytes())

    def test_stage_rejects_a_changed_bundle_or_copy(self):
        aab, settings = self.staged()
        aab.write_bytes(b"changed after verification")
        changed = self.run_bash(STAGE, settings)
        self.assertNotEqual(changed.returncode, 0)

        aab.write_bytes(b"signed bundle fixture")
        self.exe("install", 'for destination; do :; done\nprintf tampered > "$destination"\n')
        tampered = self.run_bash(STAGE, settings)
        self.assertNotEqual(tampered.returncode, 0)


if __name__ == "__main__":
    unittest.main()
