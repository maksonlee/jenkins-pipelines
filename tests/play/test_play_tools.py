"""Offline tests for the shared Play tools: fake Play API, fake signing, synthetic bundles; no network."""

import csv
import hashlib
import importlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / "resources/play"
FLUTTER = ROOT / "resources/flutter"
sys.path.insert(0, str(TOOLS))
play_api = importlib.import_module("play_api")
preflight = importlib.import_module("play_version_preflight")
upload = importlib.import_module("play_upload")
release_notes = importlib.import_module("release_notes")
data_safety = importlib.import_module("play_data_safety")
APP = "https://androidpublisher.googleapis.com/androidpublisher/v3/applications/com.example.app"
UPLOAD = "https://androidpublisher.googleapis.com/upload/androidpublisher/v3/applications/com.example.app"


class FakePlay:
    """Records every request and answers like the Play API for the calls the tools make."""

    def __init__(self, bundles=(), uploaded_code=7):
        self.calls = []
        self.bundles = list(bundles)
        self.uploaded_code = uploaded_code
        self.images = {}  # Image type: the hashes that Google Play holds.

    def __call__(self, method, url, token=None, data=None, content_type="application/json", timeout=300):
        self.calls.append((method, url.replace(APP, "APP").replace(UPLOAD, "UPLOAD"), data))
        if url == play_api.TOKEN_URL:
            return {"access_token": "token"}
        if method == "POST" and url.endswith("/edits"):
            return {"id": "edit-1"}
        if method == "GET" and url.endswith("/bundles"):
            return {"bundles": [{"versionCode": code} for code in self.bundles]}
        if "/bundles?uploadType=media" in url:
            return {"versionCode": self.uploaded_code}
        if method == "GET" and "/listings/" in url:
            return {"images": [{"sha256": value} for value in self.images.get(url.rsplit("/", 1)[1], ())]}
        return {}


class PlayToolsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)
        self.service = self.dir / "service.json"
        self.service.write_text(json.dumps({"client_email": "ci@example.invalid", "private_key": "synthetic"}))
        self.fake = FakePlay()
        for patcher in (
            mock.patch.object(play_api, "request_json", side_effect=lambda *a, **k: self.fake(*a, **k)),
            mock.patch.object(play_api, "openssl_sign", return_value=b"signature"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def methods(self):
        return [(method, url) for method, url, _ in self.fake.calls]

    def test_jwt_assertion_has_service_account_claims(self):
        sign = mock.Mock(return_value=b"sig")
        assertion = play_api.jwt_assertion({"client_email": "ci@example.invalid", "private_key": "k"}, now=100, sign=sign)
        header, payload, signature = assertion.split(".")
        decode = lambda part: json.loads(__import__("base64").urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        self.assertEqual(decode(header), {"alg": "RS256", "typ": "JWT"})
        self.assertEqual(decode(payload)["iss"], "ci@example.invalid")
        self.assertEqual(decode(payload)["exp"], 3700)
        self.assertEqual(signature, "c2ln")
        sign.assert_called_once()

    def test_data_safety_only_sends_reviewed_declaration_after_policy_check(self):
        path = self.dir / "data-safety.csv"
        with path.open("w", encoding="utf-8", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(data_safety.FIELDS)
            writer.writerow(("TEST", "", "TRUE", "REQUIRED", "Example question"))
        declaration, sha256 = data_safety.read_declaration(str(path))
        policy = "https://example.invalid/privacy"
        service = play_api.load_service(str(self.service))
        with mock.patch.object(data_safety, "verify_policy") as verify:
            with self.assertRaisesRegex(SystemExit, "approved SHA-256"):
                data_safety.save(str(path), policy, "com.example.app", "0" * 64, service)
            self.assertFalse(self.fake.calls)
            verify.assert_not_called()
            data_safety.save(str(path), policy, "com.example.app", sha256, service)
            verify.assert_called_once_with(policy)
        self.assertEqual(self.methods(), [("POST", play_api.TOKEN_URL), ("POST", "APP/dataSafety")])
        self.assertEqual(self.fake.calls[-1][2], {"safetyLabels": declaration})

    def test_preflight_rejects_used_version_code_and_always_deletes_edit(self):
        self.fake.bundles = [3, 5]
        with self.assertRaisesRegex(SystemExit, "greater than 5"), mock.patch("sys.stdout", new_callable=io.StringIO):
            preflight.main([str(self.service), "com.example.app", "1.0.0", "5"])
        self.assertIn(("DELETE", "APP/edits/edit-1"), self.methods())

        self.fake.calls.clear()
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            preflight.main([str(self.service), "com.example.app", "1.0.1", "6"])
        self.assertIn("highest versionCode: 5", out.getvalue())
        self.assertEqual(self.methods()[-1], ("DELETE", "APP/edits/edit-1"))

    def release_inputs(self, notes=None, aab=b"release bundle"):
        bundle = self.dir / "app-release.aab"
        bundle.write_bytes(aab)
        notes_path = self.dir / "notes.json"
        notes_path.write_text(json.dumps(notes if notes is not None else {"zh-TW": " 說明 ", "en-US": "Notes"}), encoding="utf-8")
        return bundle, notes_path

    def run_upload(self, status="completed", fraction="", environ=None, notes=None, metadata_root="", track="alpha"):
        bundle, notes_path = self.release_inputs(notes)
        env = {"EXPECTED_AAB_SHA256": hashlib.sha256(bundle.read_bytes()).hexdigest(), "PLAY_METADATA_ROOT": metadata_root}
        env.update(environ or {})
        with mock.patch("sys.stdout", new_callable=io.StringIO):
            upload.main([str(self.service), str(bundle), "com.example.app", track, status, fraction, str(notes_path)], env)

    def test_upload_uses_one_edit_and_commits_the_track_release(self):
        self.run_upload()
        self.assertEqual(self.methods(), [
            ("POST", play_api.TOKEN_URL),
            ("POST", "APP/edits"),
            ("POST", "UPLOAD/edits/edit-1/bundles?uploadType=media"),
            ("PUT", "APP/edits/edit-1/tracks/alpha"),
            ("POST", "APP/edits/edit-1:commit"),
        ])
        track = self.fake.calls[3][2]
        self.assertEqual(track, {"track": "alpha", "releases": [{
            "versionCodes": ["7"], "status": "completed",
            "releaseNotes": [{"language": "en-US", "text": "Notes"}, {"language": "zh-TW", "text": "說明"}],
        }]})

    def test_upload_refuses_a_bundle_other_than_the_approved_one_before_any_call(self):
        with self.assertRaisesRegex(SystemExit, "approved for upload"):
            self.run_upload(environ={"EXPECTED_AAB_SHA256": "0" * 64})
        self.assertEqual(self.fake.calls, [])

    def test_verified_draft_does_not_commit_when_any_track_already_has_a_release(self):
        original = self.fake

        def with_existing_release(method, url, **options):
            response = original(method, url, **options)
            if url.endswith("/tracks"):
                return {"tracks": [{"track": "alpha", "releases": [{"versionCodes": ["6"], "status": "draft"}]}]}
            return response

        self.fake = with_existing_release
        env = {"PLAY_VERIFY_INTERNAL_DRAFT": "true", "PLAY_VERSION_CODE": "7"}
        with self.assertRaisesRegex(SystemExit, "refusing an initial-draft commit"):
            self.run_upload(status="draft", track="internal", environ=env)
        self.assertEqual([(method, url) for method, url, _ in original.calls], [
            ("POST", play_api.TOKEN_URL), ("POST", "APP/edits"), ("GET", "APP/edits/edit-1/tracks"),
            ("DELETE", "APP/edits/edit-1"),
        ])

    def test_verified_initial_draft_commits_with_supported_review_guard_and_checks_new_edit(self):
        original = self.fake
        aab_hash = hashlib.sha256(b"release bundle").hexdigest()
        root = self.dir / "play"
        listing = root / "listings/en-US"
        listing.mkdir(parents=True)
        for name, text in (("title.txt", "Title"), ("short-description.txt", "Short"), ("full-description.txt", "Full")):
            (listing / name).write_text(text, encoding="utf-8")
        translated = root / "listings/zh-TW"
        translated.mkdir()
        for name, text in (("title.txt", "名稱"), ("short-description.txt", "簡介"), ("full-description.txt", "完整說明")):
            (translated / name).write_text(text, encoding="utf-8")
        known_bundle = {"versionCode": 7, "sha256": aab_hash}
        readback_hash = aab_hash
        reuse_bundle = False
        icon = listing / "graphics/icon/icon.png"
        icon.parent.mkdir(parents=True)
        icon.write_bytes(b"proposed icon")

        def with_draft_readback(method, url, **options):
            response = original(method, url, **options)
            if method == "POST" and url.endswith("/edits") and original.calls.count(("POST", "APP/edits", None)) > 1:
                return {"id": "read-edit"}
            if url.endswith("?uploadType=media"):
                return known_bundle
            if url.endswith("/read-edit/bundles"):
                return {"bundles": [{**known_bundle, "sha256": readback_hash}]}
            if url.endswith("/edit-1/bundles") and reuse_bundle:
                return {"bundles": [known_bundle]}
            if url.endswith("/read-edit/tracks/internal"):
                return {"releases": [{"versionCodes": ["7"], "status": "draft", "releaseNotes": [
                    {"language": "en-US", "text": "Notes"}, {"language": "zh-TW", "text": "說明"},
                ]}]}
            if url.endswith("/edit-1/listings"):
                return {"listings": [
                    {"language": "en-US", "title": "Setup title", "video": "existing video"},
                    {"language": "fr-FR", "title": "Existing locale"},
                ]}
            if url.endswith("/read-edit/listings/en-US"):
                return {"title": "Title", "shortDescription": "Short", "fullDescription": "Full", "video": "existing video"}
            if url.endswith("/read-edit/listings/zh-TW"):
                return {"title": "名稱", "shortDescription": "簡介", "fullDescription": "完整說明"}
            if method == "GET" and url.endswith("/listings/en-US/icon"):
                return {"images": [{"id": "keep-existing-icon"}]}
            return response

        self.fake = with_draft_readback
        env = {"PLAY_VERIFY_INTERNAL_DRAFT": "true", "PLAY_VERSION_CODE": "7"}
        self.run_upload(status="draft", track="internal", environ=env, metadata_root=str(root))
        self.assertEqual([(method, url) for method, url, _ in original.calls][2:], [
            ("GET", "APP/edits/edit-1/tracks"),
            ("GET", "APP/edits/edit-1/apks"),
            ("GET", "APP/edits/edit-1/bundles"),
            ("GET", "APP/edits/edit-1/listings"),
            ("POST", "UPLOAD/edits/edit-1/bundles?uploadType=media"),
            ("PATCH", "APP/edits/edit-1/listings/en-US"),
            ("GET", "APP/edits/edit-1/listings/en-US/icon"),
            ("PUT", "APP/edits/edit-1/listings/zh-TW"),
            ("PUT", "APP/edits/edit-1/tracks/internal"),
            ("POST", "APP/edits/edit-1:validate"),
            ("POST", "APP/edits/edit-1:commit?changesInReviewBehavior=ERROR_IF_IN_REVIEW"),
            ("POST", "APP/edits"),
            ("GET", "APP/edits/read-edit/tracks/internal"),
            ("GET", "APP/edits/read-edit/tracks"),
            ("GET", "APP/edits/read-edit/bundles"),
            ("GET", "APP/edits/read-edit/listings/en-US"),
            ("GET", "APP/edits/read-edit/listings/zh-TW"),
            ("DELETE", "APP/edits/read-edit"),
        ])
        self.assertIn(("PATCH", "APP/edits/edit-1/listings/en-US", {
            "title": "Title", "shortDescription": "Short", "fullDescription": "Full",
        }), original.calls)
        original.calls.clear()
        reuse_bundle = True
        self.run_upload(status="draft", track="internal", environ=env, metadata_root=str(root))
        self.assertNotIn(("POST", "UPLOAD/edits/edit-1/bundles?uploadType=media"),
                         [(method, url) for method, url, _ in original.calls])
        original.calls.clear()
        readback_hash = "0" * 64
        with self.assertRaisesRegex(SystemExit, "differs from the approved artifact"):
            self.run_upload(status="draft", track="internal", environ=env, metadata_root=str(root))
        self.assertEqual(original.calls[-1], ("DELETE", "APP/edits/read-edit", None))

    def test_verified_initial_draft_rejects_unrelated_apk_or_bundle(self):
        original = self.fake
        env = {"PLAY_VERIFY_INTERNAL_DRAFT": "true", "PLAY_VERSION_CODE": "7"}
        for prior in ({"/apks": {"apks": [{"versionCode": 6}]}},
                      {"/bundles": {"bundles": [{"versionCode": 7, "sha256": "0" * 64}]}}):
            with self.subTest(prior=prior):
                original.calls.clear()

                def with_existing_artifact(method, url, **options):
                    response = original(method, url, **options)
                    return prior.get(url[url.rfind("/"):], response)

                self.fake = with_existing_artifact
                with self.assertRaisesRegex(SystemExit, "outside the approved|differs from the approved"):
                    self.run_upload(status="draft", track="internal", environ=env)
                self.assertFalse(any(url.endswith("?uploadType=media") for _, url, _ in original.calls))
                self.assertEqual(original.calls[-1], ("DELETE", "APP/edits/edit-1", None))

    def test_verified_initial_listing_preserves_matching_image_and_checks_details_before_and_after_commit(self):
        original = self.fake
        bundle = {"versionCode": 7, "sha256": hashlib.sha256(b"release bundle").hexdigest()}
        root = self.dir / "play"
        listing = root / "listings/zh-TW"
        icon = listing / "graphics/icon/icon.png"
        icon.parent.mkdir(parents=True)
        icon.write_bytes(b"approved icon")
        icon_hash = play_api.b64url(hashlib.sha256(icon.read_bytes()).digest())
        for name, value in (("title.txt", "名稱"), ("short-description.txt", "簡介"), ("full-description.txt", "說明")):
            (listing / name).write_text(value, encoding="utf-8")
        (root / "contact-email.txt").write_text("support@example.invalid\n", encoding="utf-8")
        (root / "default-language.txt").write_text("zh-TW\n", encoding="utf-8")
        details = {"contactEmail": "support@example.invalid", "defaultLanguage": "zh-TW"}
        current_icon = icon_hash

        def play(method, url, **options):
            response = original(method, url, **options)
            if method == "POST" and url == APP + "/edits" and original.calls.count(("POST", "APP/edits", None)) > 1:
                return {"id": "read-edit"}
            if method == "GET" and url.endswith("/icon"):
                return {"images": [{"sha256": current_icon}]}
            if method == "GET" and url.endswith("/details"):
                return {**details, "contactPhone": "unchanged"}
            if method == "GET" and url.endswith("/read-edit/listings/zh-TW"):
                return {"title": "名稱", "shortDescription": "簡介", "fullDescription": "說明"}
            if url.endswith("/read-edit/tracks/internal"):
                return {"releases": [{"versionCodes": ["7"], "status": "draft", "releaseNotes": [
                    {"language": "en-US", "text": "Notes"}, {"language": "zh-TW", "text": "說明"},
                ]}]}
            if url.endswith("/read-edit/bundles"):
                return {"bundles": [bundle]}
            if url.endswith("/bundles?uploadType=media"):
                return bundle
            return response

        self.fake = play
        env = {"PLAY_VERIFY_INTERNAL_DRAFT": "true", "PLAY_VERIFY_INITIAL_LISTING": "true", "PLAY_VERSION_CODE": "7"}
        self.run_upload(status="draft", track="internal", environ=env, metadata_root=str(root))
        self.assertIn(("PATCH", "APP/edits/edit-1/details", details), original.calls)
        self.assertIn(("GET", "APP/edits/read-edit/details", None), original.calls)
        self.assertIn(("GET", "APP/edits/read-edit/listings/zh-TW/icon", None), original.calls)
        self.assertFalse(any(method != "GET" and "/icon" in url for method, url, _ in original.calls))

        current_icon = "0" * 64
        original.calls.clear()
        with self.assertRaisesRegex(SystemExit, "icon differs from the approved image set"):
            self.run_upload(status="draft", track="internal", environ=env, metadata_root=str(root))
        self.assertTrue(all(":commit" not in url for _, url, _ in original.calls))
        self.assertEqual(original.calls[-1], ("DELETE", "APP/edits/edit-1", None))

    def test_upload_checks_the_release_artifact_report(self):
        bundle, _ = self.release_inputs()
        report = self.dir / "report.json"
        good = {"status": "passed", "source_commit": "c" * 40, "sha256": hashlib.sha256(bundle.read_bytes()).hexdigest(),
                "package": "com.example.app", "version_name": "1.2.3", "version_code": 42}
        env = {"RELEASE_ARTIFACT_REPORT": str(report), "PLAY_VERSION_NAME": "1.2.3", "PLAY_VERSION_CODE": "42"}
        report.write_text(json.dumps(good))
        with mock.patch("sys.stdout", new_callable=io.StringIO):
            upload.verify_bundle(bundle.read_bytes(), "com.example.app", env, source_commit="c" * 40)
        for key, value in (("status", "failed"), ("sha256", "0" * 64), ("version_code", 41), ("source_commit", "d" * 40)):
            with self.subTest(key=key):
                report.write_text(json.dumps({**good, key: value}))
                with self.assertRaisesRegex(SystemExit, "no longer matches"):
                    upload.verify_bundle(bundle.read_bytes(), "com.example.app", env, source_commit="c" * 40)

    def test_release_notes_and_rollout_validation(self):
        for notes, message in (({}, "required"), ({"en-US": "  "}, "Invalid"), ({"en-US": "x" * 501}, "exceed 500")):
            with self.subTest(notes=notes), self.assertRaisesRegex(SystemExit, message):
                self.run_upload(notes=notes)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(upload.track_release("7", "inProgress", "0.05", [])["userFraction"], 0.05)
        for fraction in ("", "1", "0", "abc"):
            with self.subTest(fraction=fraction), self.assertRaises(SystemExit):
                upload.track_release("7", "inProgress", fraction, [])

    def test_listing_sync_replaces_images_and_updates_text_in_the_same_edit(self):
        root = self.dir / "play"
        listing = root / "listings/en-US"
        (listing / "graphics/phone-screenshots").mkdir(parents=True)
        (listing / "graphics/icon").mkdir(parents=True)
        for name, text in (("title.txt", "Title"), ("short-description.txt", "Short"), ("full-description.txt", "Full")):
            (listing / name).write_text(text, encoding="utf-8")
        (listing / "graphics/phone-screenshots/2.jpg").write_bytes(b"jpg")
        (listing / "graphics/phone-screenshots/1.png").write_bytes(b"png")
        (listing / "graphics/icon/notes.txt").write_text("ignored")
        self.fake.images["phoneScreenshots"] = [hashlib.sha256(b"old").hexdigest()]
        self.run_upload(metadata_root=str(root))
        self.assertEqual(self.methods()[3:8], [
            ("PUT", "APP/edits/edit-1/listings/en-US"),
            ("GET", "APP/edits/edit-1/listings/en-US/phoneScreenshots"),
            ("DELETE", "APP/edits/edit-1/listings/en-US/phoneScreenshots"),
            ("POST", "UPLOAD/edits/edit-1/listings/en-US/phoneScreenshots?uploadType=media"),
            ("POST", "UPLOAD/edits/edit-1/listings/en-US/phoneScreenshots?uploadType=media"),
        ])
        self.assertEqual([call[2] for call in self.fake.calls[6:8]], [b"png", b"jpg"])

        # Google Play titles hold at most 30 characters; every listing tool refuses a longer one before writing.
        (listing / "title.txt").write_text("T" * 31, encoding="utf-8")
        self.fake.calls.clear()
        with self.assertRaisesRegex(SystemExit, "exceeds 30 characters"):
            self.run_upload(metadata_root=str(root))
        self.assertNotIn(("POST", "APP/edits/edit-1:commit"), self.methods())

    def test_app_details_are_sent_only_when_the_project_keeps_them(self):
        root = self.dir / "play"
        (root / "listings/en-US/graphics/icon").mkdir(parents=True)
        (root / "listings/en-US/graphics/icon/1.png").write_bytes(b"png")
        self.run_upload(metadata_root=str(root))
        self.assertNotIn(("PATCH", "APP/edits/edit-1/details"), self.methods())
        (root / "contact-email.txt").write_text("support@example.invalid\n", encoding="utf-8")
        (root / "default-language.txt").write_text("en-US\n", encoding="utf-8")
        self.fake.calls.clear()
        self.run_upload(metadata_root=str(root))
        details = [call for call in self.fake.calls if call[:2] == ("PATCH", "APP/edits/edit-1/details")]
        self.assertEqual([call[2] for call in details], [{"contactEmail": "support@example.invalid", "defaultLanguage": "en-US"}])
        self.assertLess(self.methods().index(("PATCH", "APP/edits/edit-1/details")),
                        self.methods().index(("POST", "APP/edits/edit-1:commit")))
        # Without a metadata root, as for a bundle-only release, nothing but the bundle and the track is sent.
        self.fake.calls.clear()
        self.run_upload()
        self.assertFalse([m for m in self.methods() if "listings" in m[1] or "details" in m[1]])

    def test_native_release_notes_use_the_track_file_then_the_default(self):
        notes = self.dir / "release-notes"
        (notes / "en-US").mkdir(parents=True)
        (notes / "zh-TW").mkdir()
        (notes / "en-US/default.txt").write_text("Default notes\n", encoding="utf-8")
        (notes / "en-US/alpha.txt").write_text("Alpha notes\n", encoding="utf-8")
        (notes / "zh-TW/default.txt").write_text("預設說明\n", encoding="utf-8")
        (notes / "zh-TW/alpha.txt").write_text("  \n", encoding="utf-8")
        self.assertEqual(release_notes.collect(notes, "alpha"), {"en-US": "Alpha notes", "zh-TW": "預設說明"})
        self.assertEqual(release_notes.collect(notes, "internal"), {"en-US": "Default notes", "zh-TW": "預設說明"})
        # What it writes is what the upload tool reads.
        path = self.dir / "notes.json"
        path.write_text(json.dumps(release_notes.collect(notes, "alpha"), ensure_ascii=False), encoding="utf-8")
        self.assertEqual(upload.load_release_notes(str(path)),
                         [{"language": "en-US", "text": "Alpha notes"}, {"language": "zh-TW", "text": "預設說明"}])
        (notes / "zh-TW/default.txt").write_text("", encoding="utf-8")
        with self.assertRaisesRegex(SystemExit, "Missing non-empty alpha.txt or default.txt"):
            release_notes.collect(notes, "alpha")
        (notes / "zh-TW/default.txt").write_text("長" * 501, encoding="utf-8")
        with self.assertRaisesRegex(SystemExit, "exceeds 500"):
            release_notes.collect(notes, "alpha")
        for bad in (self.dir / "missing", ):
            with self.assertRaisesRegex(SystemExit, "Missing Google Play release notes"):
                release_notes.collect(bad, "alpha")
        with self.assertRaisesRegex(SystemExit, "Unexpected track"):
            release_notes.collect(notes, "../alpha")

    def test_release_notes_use_play_language_codes_and_log_the_file_of_each(self):
        notes = self.dir / "release-notes"
        for language in ("en-US", "es-419", "fil"):
            (notes / language).mkdir(parents=True)
            (notes / language / "default.txt").write_text(f"Notes {language}", encoding="utf-8")
        (notes / "fil/beta.txt").write_text("Beta", encoding="utf-8")
        log = io.StringIO()
        self.assertEqual(release_notes.collect(notes, "beta", log=log),
                         {"en-US": "Notes en-US", "es-419": "Notes es-419", "fil": "Beta"})
        self.assertEqual(log.getvalue().splitlines(), ["en-US: default.txt", "es-419: default.txt", "fil: beta.txt"])
        (notes / "zh-Hant").mkdir()
        with self.assertRaisesRegex(SystemExit, "Not a Google Play language: zh-Hant"):
            release_notes.collect(notes, "beta")
        # The store listing tool takes its language codes from the same rule.
        self.assertIs(importlib.import_module("play_store_listing").LANGUAGE, release_notes.LANGUAGE)


class FlutterStepContractTest(unittest.TestCase):
    STEPS = {name: (ROOT / f"vars/{name}.groovy").read_text(encoding="utf-8")
             for name in ("androidRelease", "flutterAndroid", "flutterCi", "flutterRelease", "playUpload", "playRelease")}

    def test_scripts_exist_and_parse(self):
        upload = self.STEPS["playUpload"]
        loader = upload[upload.index("def loadTools()"):upload.index("def prepareDataSafety(")]
        self.assertIn('libraryResource("play/${name}")', loader)
        # Every Play operation writes all the Python tools, since the listing tools import shared rules.
        written = set(re.findall(r"'([a-z_]+\.py)'", loader))
        self.assertEqual(written, {p.name for p in TOOLS.glob("*.py")})
        for name in ("androidRelease", "flutterRelease", "flutterAndroid"):
            self.assertNotIn('libraryResource("play/', self.STEPS[name], name)
        for folder, directory, always in (("flutter", FLUTTER, set()), ("play", TOOLS, written)):
            loaded = set(always)
            for text in self.STEPS.values():
                loaded |= set(re.findall(r"libraryResource\(['\"]%s/([^'\"$]+)['\"]\)" % folder, text))
            self.assertEqual(loaded, {p.name for p in directory.iterdir() if p.suffix in (".sh", ".py")}, folder)
        for script in list(TOOLS.glob("*.sh")) + list(FLUTTER.glob("*.sh")):
            result = subprocess.run(["bash", "-n", str(script)], capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr.decode())

    def test_ci_never_touches_signing_or_play(self):
        ci = self.STEPS["flutterCi"]
        for forbidden in ("prepareSigning", "playPublish", "PUBLISH_TO_PLAY", "appbundle-release", "input message"):
            self.assertNotIn(forbidden, ci)
        self.assertIn("githubPush()", ci)

    def test_release_reads_play_credentials_only_after_approval(self):
        release = self.STEPS["flutterRelease"]
        self.assertGreater(release.index("flutterAndroid.playPublish("), release.index("input message:"))
        helper = self.STEPS["flutterAndroid"]
        # The service account is read in playUpload only, which the helper calls from playPublish alone.
        for gone in ("play-service", "withVault([vaultSecrets: [[\n        path: env.PLAY", "json_b64"):
            self.assertNotIn(gone, helper)
        self.assertEqual(helper.count("playUpload("), 1)
        self.assertIn("playUpload(", helper[helper.index("def playPublish(Map release)"):])
        self.assertEqual(self.STEPS["playUpload"].count("secret/jenkins/mobile/shared/play-service"), 1)
        self.assertNotIn("PLAY_REQUIRE_PRODUCTION_APPROVAL", release)
        # A job's first build exports no parameter environment variables, so the upload gets them as arguments.
        for argument in ("track: params.PLAY_TRACK", "releaseStatus: params.PLAY_RELEASE_STATUS",
                         "rolloutFraction: env.RELEASE_ROLLOUT_FRACTION", "expectedSha256: env.RELEASE_AAB_SHA256"):
            self.assertIn(argument, release)
        self.assertNotIn("githubPush", release)


    def test_release_sends_the_store_listing_only_when_the_project_opts_in_and_says_so(self):
        release = self.STEPS["flutterRelease"]
        helper = self.STEPS["flutterAndroid"]
        self.assertIn("publishListingsWithRelease: cfg.publishListingsWithRelease == true", helper)
        self.assertIn("metadataRoot: release.metadataRoot ?: ''", helper)
        self.assertNotIn("metadataRoot: env.PLAY_METADATA_ROOT", helper)
        self.assertIn("metadataRoot: config.publishListingsWithRelease ? env.PLAY_METADATA_ROOT : ''", release)
        approval = release[release.index("stage('Approve Google Play upload')"):release.index("stage('Upload to Google Play')")]
        self.assertIn("(config.publishListingsWithRelease ? ', together with the store listing from this commit' : '')",
                      approval)
        # An opted-in project without a listing stops before the build instead of approving a listing it lacks.
        check = helper[helper.index("def checkStoreListing(Map config)"):helper.index("def backendTests(Map config)")]
        self.assertIn("if (config.publishListingsWithRelease && !fileExists(listings)) {", check)
        self.assertIn("flutterAndroid.checkStoreListing(config)", release)

    def test_store_listing_operation_builds_nothing_and_applies_only_after_its_approval(self):
        release = self.STEPS["flutterRelease"]
        helper = self.STEPS["flutterAndroid"]
        self.assertIn("config.metadataOperations = config.publishListingsWithRelease ? ['store-listing'] : []", helper)
        self.assertIn("choice(name: 'PLAY_TRACK', choices: config.tracks + config.metadataOperations,", release)
        self.assertIn("if (!(params.PLAY_TRACK in config.tracks + config.metadataOperations) ||", release)
        for stage in ("Fetch image", "Backend and metadata tests", "Prepare release signing", "Build",
                      "Connected Android tests", "Release artifact checks", "Archive and upload to Artifactory"):
            start = release.index(f"stage('{stage}')")
            self.assertIn("when { expression { params.PLAY_TRACK in config.tracks", release[start:start + 160], stage)
        for stage in ("Approve Google Play upload", "Upload to Google Play"):
            start = release.index(f"stage('{stage}')")
            self.assertIn("params.PUBLISH_TO_PLAY && params.PLAY_TRACK in config.tracks", release[start:start + 260], stage)
        plan = release.index("stage('Plan Play store listing')")
        approve = release.index("stage('Approve Play store listing')")
        update = release.index("stage('Update Play store listing')")
        self.assertLess(plan, approve)
        self.assertLess(approve, update)
        self.assertIn("playUpload.planStoreListing(metadataRoot: env.PLAY_METADATA_ROOT)", release[plan:plan + 600])
        approval = release[approve:update]
        self.assertNotIn("agent {", approval)
        for named in ("input message: playRelease.storeListingApproval(", "packageName: env.PLAY_PACKAGE_NAME",
                      "commit: env.RELEASE_COMMIT", "summary: env.PLAY_LISTING_SUMMARY",
                      "planSha256: env.PLAY_LISTING_PLAN_SHA256"):
            self.assertIn(named, approval)
        applying = release[update:]
        self.assertIn("params.PUBLISH_TO_PLAY && params.PLAY_TRACK == 'store-listing'", applying)
        self.assertIn("planSha256: env.PLAY_LISTING_PLAN_SHA256", applying)
        self.assertEqual(release.count("playUpload.storeListing("), 1)

if __name__ == "__main__":
    unittest.main()
