"""Offline coverage for replacing a verified Internal release without changing listing text."""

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
        self.listings = listings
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

    def __call__(self, method, url, *, data=None, **_options):
        target = url.replace(UPLOAD, "UPLOAD").replace(APP, "APP")
        self.calls.append((method, target, data))
        if (method, target) == ("POST", "APP/edits"):
            return {"id": next(self.edit_ids)}
        if (method, target) == ("POST", GUARDED_COMMIT):
            if self.reject_commit:
                raise SystemExit("Google Play edit commit failed: HTTP 400")
            self.current = self.staged
            return {}
        if (method, target) == ("POST", "APP/edits/upload-edit:validate"):
            self.validated = True
            return {}
        if method == "DELETE" and target in ("APP/edits/upload-edit", "APP/edits/read-edit"):
            return {}

        _, _, edit_id, resource = target.split("/", 3)
        if (method, resource) == ("GET", "tracks/internal"):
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
            bundle = {"versionCode": 2, "sha256": hashlib.sha256(data).hexdigest()}
            self.bundles.append(bundle)
            return bundle
        if (method, resource) == ("GET", "details"):
            return self.details
        if resource.startswith("listings/"):
            locale, _, kind = resource.removeprefix("listings/").partition("/")
            image_type, _, _ = kind.partition("?")
            if method == "GET" and not image_type:
                return self.listings[locale]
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

    def run_upload(self, fake, *, omit=(), status="completed", track="internal"):
        environment = {
            "EXPECTED_AAB_SHA256": NEXT_SHA,
            "PLAY_VERSION_CODE": "2",
            "PLAY_METADATA_ROOT": str(self.metadata),
            "PLAY_VERIFY_INTERNAL_UPDATE": "true",
            "PLAY_PREVIOUS_INTERNAL_VERSION_CODE": "1",
            "PLAY_PREVIOUS_INTERNAL_AAB_SHA256": PREVIOUS_SHA,
        }
        for key in omit:
            del environment[key]
        with (mock.patch.object(play_api, "load_service", return_value={}),
              mock.patch.object(play_api, "access_token", return_value="fixture-token"),
              mock.patch.object(play_api, "request_json", side_effect=fake),
              mock.patch("sys.stdout", new_callable=io.StringIO)):
            upload.main(["unused", str(self.bundle), PACKAGE, track, status, "", str(self.notes)], environment)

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
