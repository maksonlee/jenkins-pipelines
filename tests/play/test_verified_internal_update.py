"""Offline coverage for verified Internal releases, with and without listing updates."""

from copy import deepcopy
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.play.test_play_tools import APP, UPLOAD, play_api, upload


PACKAGE = "com.example.app"
PREVIOUS_SHA = "1" * 64
NEXT_BUNDLE = b"approved new bundle fixture"
NEXT_SHA = hashlib.sha256(NEXT_BUNDLE).hexdigest()
GUARDED_COMMIT = "APP/edits/upload-edit:commit?changesInReviewBehavior=ERROR_IF_IN_REVIEW"
NOTES = {"en-US": "Improved weather display.", "zh-TW": "改善天氣顯示。"}


class FakeInternalUpdate:
    def __init__(self, listings, details, images, previous_status="draft"):
        self.listings = deepcopy(listings)
        self.staged_listings = None
        self.details = details
        self.images = {key: list(hashes) for key, hashes in images.items()}
        self.images[("en-US", "phoneScreenshots")] = ["3" * 64]
        self.current = {"track": "internal", "releases": [{"versionCodes": ["1"], "status": previous_status}]}
        self.bundles = [{"versionCode": 1, "sha256": PREVIOUS_SHA}]
        self.calls = []
        self.edit_ids = iter(("upload-edit", "read-edit"))
        self.staged = None
        self.validated = False
        self.other_tracks = [
            {"track": "production", "releases": [{"versionCodes": ["1"], "status": "draft",
                                                  "releaseNotes": [{"language": "en-US", "text": "Draft notes"}]}]},
            {"track": "beta", "releases": [{"versionCodes": ["1"], "status": "inProgress", "userFraction": 0.5}]},
        ]
        self.changed_other_tracks_in = None
        self.reject_commit = False
        self.bad_readback = False
        self.bad_staged_notes = False
        self.uploaded_bundle_overrides = {}
        self.changed_listing_in = None

    def __call__(self, method, url, *, data=None, **_options):
        target = url.replace(UPLOAD, "UPLOAD").replace(APP, "APP")
        self.calls.append((method, target, data))
        if (method, target) == ("POST", "APP/edits"):
            edit_id = next(self.edit_ids)
            if edit_id == "upload-edit":
                self.staged_listings = deepcopy(self.listings)
            return {"id": edit_id}
        if (method, target) == ("POST", GUARDED_COMMIT):
            if self.reject_commit:
                raise SystemExit("Google Play edit commit failed: HTTP 400")
            self.current = self.staged
            self.listings = self.staged_listings
            return {}
        if (method, target) == ("POST", "APP/edits/upload-edit:validate"):
            self.validated = True
            return {}
        if method == "DELETE" and target in ("APP/edits/upload-edit", "APP/edits/read-edit"):
            return {}

        _, _, edit_id, resource = target.split("/", 3)
        if (method, resource) == ("GET", "tracks/internal"):
            if edit_id == "upload-edit" and self.staged is not None:
                if self.bad_staged_notes:
                    return {**self.staged, "releases": [{**self.staged["releases"][0], "releaseNotes": []}]}
                return self.staged
            if self.bad_readback and edit_id == "read-edit":
                return {**self.current, "releases": [{**self.current["releases"][0], "releaseNotes": []}]}
            return self.current
        if (method, resource) == ("GET", "tracks"):
            other_tracks = deepcopy(self.other_tracks)
            if self.validated and edit_id == self.changed_other_tracks_in:
                other_tracks[0]["releases"][0]["status"] = "completed"
            tracks = [self.staged or self.current, *other_tracks]
            if self.validated:
                tracks.reverse()
            return {"tracks": tracks}
        if (method, resource) == ("PUT", "tracks/internal"):
            self.staged = data
            return {}
        if (method, resource) == ("GET", "bundles"):
            return {"bundles": self.bundles}
        if (method, resource) == ("POST", "bundles?uploadType=media"):
            bundle = {"versionCode": 2, "sha256": hashlib.sha256(data).hexdigest()} | self.uploaded_bundle_overrides
            self.bundles.append(bundle)
            return bundle
        if (method, resource) == ("GET", "details"):
            return self.details
        if resource.startswith("listings/"):
            locale, _, kind = resource.removeprefix("listings/").partition("/")
            image_type, _, _ = kind.partition("?")
            if not image_type:
                listings = self.staged_listings if edit_id == "upload-edit" else self.listings
                if method == "GET":
                    listing = listings[locale]
                    if (locale == "en-US" and self.changed_listing_in == edit_id
                            and (edit_id == "read-edit" or self.staged_listings != self.listings)):
                        return {**listing, "video": "https://example.invalid/changed-video"}
                    return listing
                if method == "PATCH" and edit_id == "upload-edit":
                    listings[locale] = {**listings[locale], **data}
                    return listings[locale]
            image_set = self.images[(locale, image_type)]
            if method == "GET":
                return {"images": [{"sha256": sha} for sha in image_set]}
            if method == "DELETE":
                image_set.clear()
                return {}
            if method == "POST":
                image_set.append(hashlib.sha256(data).hexdigest())
                return {}
        raise AssertionError(f"Unexpected mocked request: {method} {target}")


class VerifiedInternalUpdateTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(directory)
        self.bundle = self.root / "app.aab"
        self.bundle.write_bytes(NEXT_BUNDLE)
        self.notes = self.root / "notes.json"
        self.notes.write_text(json.dumps(NOTES), encoding="utf-8")
        self.metadata = self.root / "play"
        self.metadata.mkdir()
        self.details = {"defaultLanguage": "zh-TW", "contactEmail": "support@example.invalid"}
        (self.metadata / "default-language.txt").write_text("zh-TW", encoding="utf-8")
        (self.metadata / "contact-email.txt").write_text(self.details["contactEmail"], encoding="utf-8")
        self.listings = {}
        self.images = {}
        for language in NOTES:
            self.listings[language] = {"title": f"Weather {language}", "shortDescription": "Short", "fullDescription": "Full"}
            listing = self.metadata / "listings" / language
            listing.mkdir(parents=True)
            for path, field in (("title.txt", "title"), ("short-description.txt", "shortDescription"),
                                ("full-description.txt", "fullDescription")):
                (listing / path).write_text(self.listings[language][field], encoding="utf-8")
            for folder, kind, count in (("icon", "icon", 1), ("feature-graphic", "featureGraphic", 1),
                                         ("phone-screenshots", "phoneScreenshots", 2)):
                images = listing / "graphics" / folder
                images.mkdir(parents=True)
                self.images[(language, kind)] = []
                for number in range(1, count + 1):
                    content = f"{language} {kind} {number}".encode()
                    (images / f"{number}.png").write_bytes(content)
                    self.images[(language, kind)].append(hashlib.sha256(content).hexdigest())

    def fake(self, previous_status="draft"):
        return FakeInternalUpdate(self.listings, self.details, self.images, previous_status)

    def run_upload(self, fake, *, omit=(), status="completed", track="internal", settings=None):
        environment = {
            "EXPECTED_AAB_SHA256": NEXT_SHA,
            "PLAY_VERSION_CODE": "2",
            "PLAY_METADATA_ROOT": str(self.metadata),
            "PLAY_VERIFY_INTERNAL_UPDATE": "true",
            "PLAY_PREVIOUS_INTERNAL_VERSION_CODE": "1",
            "PLAY_PREVIOUS_INTERNAL_AAB_SHA256": PREVIOUS_SHA,
        }
        environment.update(settings or {})
        for key in omit:
            del environment[key]
        with (mock.patch.object(play_api, "load_service", return_value={}),
              mock.patch.object(play_api, "access_token", return_value="fixture-token"),
              mock.patch.object(play_api, "request_json", side_effect=fake),
              mock.patch("sys.stdout", new_callable=io.StringIO) as stdout):
            upload.main(["unused", str(self.bundle), PACKAGE, track, status, "", str(self.notes)], environment)
        return stdout.getvalue()

    def description_settings(self):
        return {
            "PLAY_UPDATE_INTERNAL_DESCRIPTIONS": "true",
            "PLAY_PREVIOUS_INTERNAL_LISTING_SHA256": upload.listing_text_sha256(self.listings),
        }

    def run_bundle_only(self, fake, *, status="completed", track="internal", settings=None):
        return self.run_upload(fake, status=status, track=track, settings={
            "PLAY_VERIFY_INTERNAL_BUNDLE_ONLY": "true",
            "PLAY_VERIFY_INTERNAL_UPDATE": "false",
            "PLAY_PREVIOUS_INTERNAL_VERSION_CODE": "",
            "PLAY_PREVIOUS_INTERNAL_AAB_SHA256": "",
            "PLAY_METADATA_ROOT": "",
        } | (settings or {}))

    def write_listing_text(self, language, name, text):
        (self.metadata / "listings" / language / name).write_text(text, encoding="utf-8")

    def test_replaces_verified_internal_release_and_preserves_populated_tracks(self):
        for status in ("draft", "completed"):
            with self.subTest(previous_status=status):
                fake = self.fake(status)
                other_tracks = deepcopy(fake.other_tracks)
                self.run_upload(fake)
                self.assertEqual(fake.current, {"track": "internal", "releases": [{
                    "versionCodes": ["2"], "status": "completed",
                    "releaseNotes": [{"language": language, "text": text} for language, text in NOTES.items()],
                }]})
                self.assertEqual(fake.bundles, [{"versionCode": 1, "sha256": PREVIOUS_SHA},
                                                {"versionCode": 2, "sha256": NEXT_SHA}])
                self.assertEqual(fake.images, self.images)
                self.assertEqual(fake.other_tracks, other_tracks)
                writes = [(method, path) for method, path, _ in fake.calls if method != "GET"]
                self.assertEqual(writes, [
                    ("POST", "APP/edits"),
                    ("POST", "UPLOAD/edits/upload-edit/bundles?uploadType=media"),
                    ("DELETE", "APP/edits/upload-edit/listings/en-US/phoneScreenshots"),
                    ("POST", "UPLOAD/edits/upload-edit/listings/en-US/phoneScreenshots?uploadType=media"),
                    ("POST", "UPLOAD/edits/upload-edit/listings/en-US/phoneScreenshots?uploadType=media"),
                    ("PUT", "APP/edits/upload-edit/tracks/internal"),
                    ("POST", "APP/edits/upload-edit:validate"),
                    ("POST", GUARDED_COMMIT),
                    ("POST", "APP/edits"),
                    ("DELETE", "APP/edits/read-edit"),
                ])
                for edit in ("upload-edit", "read-edit"):
                    for resource in ("tracks", "tracks/internal", "bundles", "details", "listings/en-US",
                                     "listings/zh-TW", "listings/en-US/icon", "listings/zh-TW/featureGraphic"):
                        self.assertIn(("GET", f"APP/edits/{edit}/{resource}", None), fake.calls)
                self.assertEqual(fake.calls.count(("GET", "APP/edits/upload-edit/tracks", None)), 2)

    def test_bundle_only_verifies_the_edit_and_reads_back_without_accessing_listing_metadata(self):
        fake = self.fake("completed")
        output = self.run_bundle_only(fake)
        self.assertIn(f"Verified committed Internal completed: versionCode 2, AAB SHA-256 {NEXT_SHA}", output)
        self.assertEqual([(method, path) for method, path, _ in fake.calls], [
            ("POST", "APP/edits"),
            ("GET", "APP/edits/upload-edit/tracks"),
            ("POST", "UPLOAD/edits/upload-edit/bundles?uploadType=media"),
            ("PUT", "APP/edits/upload-edit/tracks/internal"),
            ("POST", "APP/edits/upload-edit:validate"),
            ("GET", "APP/edits/upload-edit/tracks/internal"),
            ("GET", "APP/edits/upload-edit/tracks"),
            ("POST", GUARDED_COMMIT),
            ("POST", "APP/edits"),
            ("GET", "APP/edits/read-edit/tracks/internal"),
            ("GET", "APP/edits/read-edit/tracks"),
            ("GET", "APP/edits/read-edit/bundles"),
            ("DELETE", "APP/edits/read-edit"),
        ])
        self.assertEqual(fake.current, {"track": "internal", "releases": [{
            "versionCodes": ["2"], "status": "completed",
            "releaseNotes": [{"language": language, "text": text} for language, text in NOTES.items()],
        }]})

    def test_bundle_only_rejects_another_destination_or_listing_metadata_before_opening_play(self):
        cases = [
            {"track": "alpha"},
            {"status": "draft"},
            {"settings": {"PLAY_METADATA_ROOT": str(self.metadata)}},
            {"settings": {"PLAY_VERSION_CODE": ""}},
            {"settings": {"EXPECTED_AAB_SHA256": ""}},
            {"settings": {"PLAY_VERIFY_INTERNAL_UPDATE": "true", "PLAY_PREVIOUS_INTERNAL_VERSION_CODE": "1",
                          "PLAY_PREVIOUS_INTERNAL_AAB_SHA256": PREVIOUS_SHA}},
        ]
        for arguments in cases:
            with self.subTest(arguments=arguments):
                fake = self.fake()
                with self.assertRaisesRegex(SystemExit, "Verified Internal bundle-only upload requires"):
                    self.run_bundle_only(fake, **arguments)
                self.assertEqual(fake.calls, [])

    def test_bundle_only_unconfirmed_changes_fail_without_an_unguarded_commit(self):
        cases = [
            ({"changed_other_tracks_in": "upload-edit"}, "outside Internal changed before commit", False, "upload-edit"),
            ({"bad_staged_notes": True}, "release notes differ", False, "upload-edit"),
            ({"reject_commit": True}, "unconfirmed: HTTP 400", True, "upload-edit"),
            ({"bad_readback": True}, "release notes differ", True, "read-edit"),
            ({"changed_other_tracks_in": "read-edit"}, "outside Internal changed during readback", True, "read-edit"),
        ]
        for changes, error, tried_commit, discarded_edit in cases:
            with self.subTest(changes=changes):
                fake = self.fake()
                for name, value in changes.items():
                    setattr(fake, name, value)
                with self.assertRaisesRegex(SystemExit, error):
                    self.run_bundle_only(fake)
                commits = [path for _, path, _ in fake.calls if ":commit" in path]
                self.assertEqual(commits, [GUARDED_COMMIT] if tried_commit else [])
                self.assertEqual(fake.calls[-1], ("DELETE", f"APP/edits/{discarded_edit}", None))

    def test_bundle_only_rejects_a_mismatched_play_bundle_before_writing_the_track(self):
        for override in ({"versionCode": 3}, {"sha256": "0" * 64}):
            with self.subTest(override=override):
                fake = self.fake()
                fake.uploaded_bundle_overrides = override
                with self.assertRaisesRegex(SystemExit, "bundle version or SHA-256 differs"):
                    self.run_bundle_only(fake)
                self.assertEqual(fake.calls[-1], ("DELETE", "APP/edits/upload-edit", None))
                self.assertFalse(any(method == "PUT" for method, _, _ in fake.calls))

    def test_rejects_wrong_previous_sha_before_upload(self):
        fake = self.fake()
        fake.bundles[0]["sha256"] = "0" * 64
        with self.assertRaisesRegex(SystemExit, "SHA-256 differs"):
            self.run_upload(fake)
        self.assertEqual([(method, path) for method, path, _ in fake.calls if method != "GET"],
                         [("POST", "APP/edits"), ("DELETE", "APP/edits/upload-edit")])

    def test_track_drift_before_commit_discards_upload_edit(self):
        fake = self.fake()
        fake.changed_other_tracks_in = "upload-edit"
        with self.assertRaisesRegex(SystemExit, "outside Internal changed before commit"):
            self.run_upload(fake)
        self.assertTrue(fake.validated)
        self.assertEqual([path for _, path, _ in fake.calls if ":commit" in path], [])
        self.assertEqual([path for method, path, _ in fake.calls if method == "PUT"],
                         ["APP/edits/upload-edit/tracks/internal"])
        self.assertEqual(fake.calls[-1], ("DELETE", "APP/edits/upload-edit", None))
        self.assertEqual(fake.current["releases"][0]["versionCodes"], ["1"])

    def test_track_drift_during_readback_is_reported_and_read_edit_is_discarded(self):
        fake = self.fake()
        fake.changed_other_tracks_in = "read-edit"
        with self.assertRaisesRegex(SystemExit, "outside Internal changed during readback"):
            self.run_upload(fake)
        self.assertEqual([path for _, path, _ in fake.calls if ":commit" in path], [GUARDED_COMMIT])
        self.assertEqual([path for method, path, _ in fake.calls if method == "PUT"],
                         ["APP/edits/upload-edit/tracks/internal"])
        self.assertEqual(fake.calls[-1], ("DELETE", "APP/edits/read-edit", None))

    def test_guarded_commit_failure_does_not_retry_without_guard(self):
        fake = self.fake()
        fake.reject_commit = True
        with self.assertRaisesRegex(SystemExit, "HTTP 400"):
            self.run_upload(fake)
        self.assertEqual([path for _, path, _ in fake.calls if ":commit" in path], [GUARDED_COMMIT])
        self.assertEqual(fake.calls[-1], ("DELETE", "APP/edits/upload-edit", None))
        self.assertEqual(fake.current["releases"][0]["versionCodes"], ["1"])

    def test_readback_mismatch_is_reported_and_read_edit_is_discarded(self):
        fake = self.fake()
        fake.bad_readback = True
        with self.assertRaisesRegex(SystemExit, "release notes differ"):
            self.run_upload(fake)
        self.assertEqual([path for _, path, _ in fake.calls if ":commit" in path], [GUARDED_COMMIT])
        self.assertEqual(fake.calls[-1], ("DELETE", "APP/edits/read-edit", None))

    def test_marker_fails_closed_without_approved_identities(self):
        version = "PLAY_PREVIOUS_INTERNAL_VERSION_CODE"
        digest = "PLAY_PREVIOUS_INTERNAL_AAB_SHA256"
        for missing in ((version,), (digest,), (version, digest)):
            with self.subTest(missing=missing):
                fake = self.fake()
                with self.assertRaisesRegex(SystemExit, "requires completed status and approved"):
                    self.run_upload(fake, omit=missing)
                self.assertEqual(fake.calls, [])

    def test_updates_only_approved_description_fields_and_verifies_readback(self):
        fake = self.fake("completed")
        fake.listings["en-US"].update(language="en-US", video="https://example.invalid/original-video")
        fake.listings["fr-FR"] = {"language": "fr-FR", "title": "Météo", "fullDescription": "Prévisions"}
        baseline = deepcopy(fake.listings)
        self.write_listing_text("en-US", "short-description.txt", "New short")
        self.write_listing_text("en-US", "full-description.txt", "New full")
        self.write_listing_text("zh-TW", "full-description.txt", "新版天氣預報")
        settings = self.description_settings()

        output = self.run_upload(fake, settings=settings)

        self.assertEqual([call for call in fake.calls if call[0] == "PATCH"], [
            ("PATCH", "APP/edits/upload-edit/listings/en-US", {"shortDescription": "New short", "fullDescription": "New full"}),
            ("PATCH", "APP/edits/upload-edit/listings/zh-TW", {"fullDescription": "新版天氣預報"}),
        ])
        baseline["en-US"].update(shortDescription="New short", fullDescription="New full")
        baseline["zh-TW"].update(fullDescription="新版天氣預報")
        self.assertEqual(baseline, fake.listings)
        self.assertEqual(self.images, fake.images)
        self.assertEqual(self.details, fake.details)
        self.assertIn(f'listing text SHA-256 {settings["PLAY_PREVIOUS_INTERNAL_LISTING_SHA256"]}', output)
        self.assertIn("Verified committed Internal listing text SHA-256", output)
        self.assertIn(("POST", GUARDED_COMMIT, None), fake.calls)

    def test_rejects_listing_drift_before_uploading_bundle(self):
        fake = self.fake()
        fake.listings["zh-TW"]["shortDescription"] = "Unreviewed change"
        with self.assertRaisesRegex(SystemExit, "approved predecessor SHA-256"):
            self.run_upload(fake, settings=self.description_settings())
        self.assertEqual([(method, path) for method, path, _ in fake.calls if method != "GET"],
                         [("POST", "APP/edits"), ("DELETE", "APP/edits/upload-edit")])

    def test_rejects_title_change_before_uploading_bundle(self):
        fake = self.fake()
        self.write_listing_text("en-US", "title.txt", "Different title")
        with self.assertRaisesRegex(SystemExit, "unchanged title for en-US"):
            self.run_upload(fake, settings=self.description_settings())
        self.assertEqual([(method, path) for method, path, _ in fake.calls if method != "GET"],
                         [("POST", "APP/edits"), ("DELETE", "APP/edits/upload-edit")])

    def test_description_update_requires_verified_mode_and_digest_before_edit(self):
        for override in ({"PLAY_PREVIOUS_INTERNAL_LISTING_SHA256": ""}, {"PLAY_UPDATE_INTERNAL_DESCRIPTIONS": "false"}):
            with self.subTest(override=override):
                fake = self.fake()
                with self.assertRaisesRegex(SystemExit, "require verified Internal mode and the approved predecessor listing"):
                    self.run_upload(fake, settings=self.description_settings() | override)
                self.assertEqual(fake.calls, [])

    def test_unopted_internal_update_still_rejects_listing_text_changes(self):
        fake = self.fake()
        self.write_listing_text("en-US", "full-description.txt", "New full")
        with self.assertRaisesRegex(SystemExit, "differs from the approved en-US listing"):
            self.run_upload(fake)
        self.assertEqual([(method, path) for method, path, _ in fake.calls if method != "GET"],
                         [("POST", "APP/edits"), ("DELETE", "APP/edits/upload-edit")])

    def test_promotion_video_mismatch_fails_before_commit_or_during_readback(self):
        self.write_listing_text("en-US", "full-description.txt", "New full")
        for edit in ("upload-edit", "read-edit"):
            with self.subTest(edit=edit):
                fake = self.fake()
                fake.changed_listing_in = edit
                with self.assertRaisesRegex(SystemExit, "differs from the approved en-US listing"):
                    self.run_upload(fake, settings=self.description_settings())
                self.assertEqual(fake.calls[-1], ("DELETE", f"APP/edits/{edit}", None))
                self.assertEqual(("POST", GUARDED_COMMIT, None) in fake.calls, edit == "read-edit")
