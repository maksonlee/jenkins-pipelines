import base64
import hashlib
import io
import json
import re
import tempfile
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import play_alpha_status as alpha_status
import play_promote as promote


PACKAGE = "com.maksonlee.cloudcost.aws"
APP_URL = f"https://androidpublisher.googleapis.com/androidpublisher/v3/applications/{PACKAGE}"
EDIT_ID = "PRIVATE_EDIT"
EDIT_URL = f"{APP_URL}/edits/{EDIT_ID}"
COMMIT_URL = f"{EDIT_URL}:commit?changesInReviewBehavior=ERROR_IF_IN_REVIEW"
UPLOAD_EDIT_URL = f"https://androidpublisher.googleapis.com/upload/androidpublisher/v3/applications/{PACKAGE}/edits/{EDIT_ID}"
# Phone 1.0.18 replaces 100015 on Production; Wear OS Production stays at 200015.
PHONE = 100019
PHONE_PREVIOUS = 100015
WEAR = 200015
PHONE_BETA = 100005
WEAR_BETA = 200005
PHONE_DIGEST = promote.BUNDLE_SHA256[PHONE]
WEAR_DIGEST = "bad988a886aa254caef73b0ec9291b00854a3cb3c225507418c19c1e63b4d151"
OLD_IMAGES = {"icon": ["1" * 64], "featureGraphic": ["2" * 64], "phoneScreenshots": ["3" * 64, "4" * 64],
              "wearScreenshots": ["5" * 64, "6" * 64, "7" * 64]}
# Synthetic files stand in for the graphics of the app repository.
NEW_IMAGES = {"icon": [b"icon"], "featureGraphic": [b"feature"], "phoneScreenshots": [b"list", b"widgets", b"dark"]}
NOW = datetime(2026, 12, 2, 3, 0, tzinfo=timezone.utc)
PUBLISHED = "RELEASE_LIFECYCLE_STATE_PUBLISHED"
NOT_SENT = "RELEASE_LIFECYCLE_STATE_NOT_SENT_FOR_REVIEW"
IN_REVIEW = "RELEASE_LIFECYCLE_STATE_IN_REVIEW"
QUOTA_REASON = "listing_releases_quota_exceeded"


def response(value=None, status=200):
    stream = io.BytesIO(b"" if status == 204 else json.dumps(value).encode())
    stream.status = status
    return stream


def http_error(status, message="", reason=None):
    document = {"error": {
        "status": "FAILED_PRECONDITION", "message": message,
        "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": reason}],
    }}
    return urllib.error.HTTPError(
        "https://example.invalid/PRIVATE_URL", status, "PRIVATE_ERROR", {}, io.BytesIO(json.dumps(document).encode()),
    )


def bundle(code, digest="c" * 64):
    return {"versionCode": code, "sha256": digest}


def digests(files):
    return [hashlib.sha256(data).hexdigest() for data in files]


NEW_DIGESTS = {image_type: digests(files) for image_type, files in NEW_IMAGES.items()}


def catalog():
    return [
        bundle(PHONE_BETA), bundle(PHONE_PREVIOUS), bundle(WEAR_BETA), bundle(200014), bundle(WEAR, WEAR_DIGEST),
        bundle(PHONE, PHONE_DIGEST),
    ]


def track(name, code, **details):
    return {"track": name, "releases": [{"status": "completed", "versionCodes": [str(code)], **details}]}


def inventory():
    return [
        track("alpha", PHONE), track("internal", PHONE_PREVIOUS), track("wear:internal", WEAR),
        track("beta", PHONE_BETA), track("wear:beta", WEAR_BETA), track("wear:production", WEAR),
        track("production", PHONE_PREVIOUS),
    ]


def published(code):
    return {"result": "ok", "http_status": 200, "releases": [{"lifecycle_state": PUBLISHED, "version_codes": [code]}]}


def status_archive(override=None, quota_tracks=(), age_minutes=5):
    tracks = {"alpha": published(PHONE), "internal": published(PHONE_PREVIOUS), "wear:internal": published(WEAR)}
    for name in quota_tracks:
        tracks[name] = {"result": "forbidden", "http_status": 403, "google_status": "PERMISSION_DENIED", "quota": QUOTA_REASON}
    tracks.update(override or {})
    return {
        "package_name": PACKAGE,
        "result": "quota_limited" if quota_tracks else "checked",
        "observed_at": (NOW - timedelta(minutes=age_minutes)).isoformat(),
        "oauth": {"result": "ok", "http_status": 200},
        "tracks": tracks,
    }


def live(name, code, state):
    return response({"releases": [{"track": name, "releaseLifecycleState": state, "activeArtifacts": [{"versionCode": code}]}]})


def staged(name, code):
    return response(track(name, code, releaseNotes=list(reversed(promote.RELEASE_NOTES[name]))))


def image_list(values):
    return response({"images": [{"id": str(index), "sha256": value} for index, value in enumerate(values)]} if values else {})


def listing(languages=("en-US",), images=None):
    images = OLD_IMAGES if images is None else images
    return [
        response({"kind": "androidpublisher#listingsListResponse",
                  "listings": [{"language": language, "title": "PRIVATE_TITLE"} for language in languages]}),
        *(image_list(images[name]) for name in ("icon", "featureGraphic", "phoneScreenshots", "wearScreenshots")),
    ]


def inspected(bundles=None, tracks=None, store=None):
    return [
        response({"id": EDIT_ID}),
        response({"bundles": catalog() if bundles is None else bundles}),
        response({"tracks": inventory() if tracks is None else tracks}),
        *(listing() if store is None else store),
    ]


def replaced(name):
    return [
        response({"deleted": []}), *(response({"image": {"id": "9", "sha256": value}}) for value in NEW_DIGESTS[name]),
        image_list(NEW_DIGESTS[name]),
    ]


def staged_listing():
    return [
        *replaced("icon"), *replaced("featureGraphic"), *replaced("phoneScreenshots"),
        image_list(OLD_IMAGES["wearScreenshots"]),
    ]


def precommit():
    return [*inspected(), staged("production", PHONE), *staged_listing()]


INSPECTION = [
    ("POST", f"{APP_URL}/edits"), ("GET", f"{EDIT_URL}/bundles"), ("GET", f"{EDIT_URL}/tracks"),
    ("GET", f"{EDIT_URL}/listings"),
    *(("GET", f"{EDIT_URL}/listings/en-US/{name}")
      for name in ("icon", "featureGraphic", "phoneScreenshots", "wearScreenshots")),
]


class PlayPromoteTest(unittest.TestCase):
    def setUp(self):
        self.opener = Mock(spec=urllib.request.OpenerDirector)
        patches = [
            patch.object(urllib.request, "build_opener", return_value=self.opener),
            patch.object(promote, "get_access_token", return_value=("PRIVATE_TOKEN", 200)),
            patch.object(promote, "datetime", wraps=datetime),
        ]
        started = [patcher.start() for patcher in patches]
        self.oauth = started[1]
        started[2].now.return_value = NOW
        for patcher in patches:
            self.addCleanup(patcher.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.status_path = Path(directory.name) / "alpha-status.json"
        self.source = Path(directory.name) / "source"
        self.source.mkdir()
        approved = {}
        for image_type, files in NEW_IMAGES.items():
            approved[image_type] = []
            for index, data in enumerate(files):
                name = f"{image_type}-{index}.png"
                (self.source / name).write_bytes(data)
                approved[image_type].append((name, NEW_DIGESTS[image_type][index]))
        listing_images = patch.object(promote, "LISTING_IMAGES", approved)
        self.pinned_images = promote.LISTING_IMAGES
        listing_images.start()
        self.addCleanup(listing_images.stop)

    def run_with(self, mode, *responses, archive=None):
        self.status_path.write_text(json.dumps(status_archive() if archive is None else archive), encoding="utf-8")
        self.opener.open.reset_mock()
        self.opener.open.side_effect = responses
        report = promote.run(mode, self.status_path, self.source, "PRIVATE_VAULT_VALUE")
        self.assertNotIn("PRIVATE", json.dumps(report))
        return report

    def operations(self):
        return [(call.args[0].get_method(), call.args[0].full_url) for call in self.opener.open.call_args_list]

    def mutations(self):
        return [operation for operation in self.operations() if operation[0] != "GET"]

    def test_the_promotion_targets_only_phone_production_with_the_closed_testing_bundle(self):
        self.assertEqual(promote.TRACKS, {"production": PHONE})
        self.assertRegex(PHONE_DIGEST, r"^[0-9a-f]{64}$")
        self.assertEqual(promote.PREDECESSORS, {"production": PHONE_PREVIOUS})
        self.assertEqual(promote.EXPECTED_ACTIVE, {
            "alpha": PHONE, "internal": PHONE_PREVIOUS, "wear:internal": WEAR, "beta": PHONE_BETA,
            "wear:beta": WEAR_BETA, "production": PHONE_PREVIOUS, "wear:production": WEAR,
        })
        for target, source in promote.SOURCE_TRACKS.items():
            self.assertEqual(promote.EXPECTED_ACTIVE[source], promote.TRACKS[target])
        self.assertTrue(set(alpha_status.TRACK_NAMES) <= set(promote.EXPECTED_ACTIVE))
        # Each target holds exactly its predecessor before the promotion.
        for target in promote.TRACKS:
            self.assertEqual(promote.EXPECTED_ACTIVE[target], promote.PREDECESSORS[target])
        self.assertFalse(hasattr(promote, "WEAR_NOTES"))

    def test_the_pinned_graphics_fit_play_limits_and_the_job_checks_out_their_commit(self):
        self.assertEqual(set(self.pinned_images), {"icon", "featureGraphic", "phoneScreenshots"})
        self.assertEqual([len(self.pinned_images[name]) for name in ("icon", "featureGraphic")], [1, 1])
        self.assertTrue(2 <= len(self.pinned_images["phoneScreenshots"]) <= 8)
        pinned = [asset for assets in self.pinned_images.values() for asset in assets]
        self.assertEqual(len({name for name, _ in pinned}), len(pinned))
        self.assertEqual(len({digest for _, digest in pinned}), len(pinned))
        for name, digest in pinned:
            self.assertRegex(name, r"^store/aws/[A-Za-z0-9/_-]+[.]png$")
            self.assertRegex(digest, r"^[0-9a-f]{64}$")
        self.assertEqual(promote.KEPT_IMAGES, ("wearScreenshots",))
        jenkinsfile = (Path(promote.__file__).parent / "Jenkinsfile").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"LISTING_SHA = '([0-9a-f]{40})'", jenkinsfile), [promote.LISTING_SHA])

    def test_release_notes_fit_play_limits(self):
        for name, notes in promote.RELEASE_NOTES.items():
            with self.subTest(track=name):
                self.assertEqual([note["language"] for note in notes], ["en-US", "zh-TW"])
                for note in notes:
                    self.assertLessEqual(len(note["text"]), 500)
                    self.assertNotIn("*", note["text"])

    def test_approval_names_every_version_digest_build_and_track(self):
        text = promote.approval_text()
        for fact in (
            PACKAGE, "phone 1.0.18 (100019) to Production, replacing 100015,", PHONE_DIGEST, "#52", "#53",
            promote.SOURCE_SHA, "the icon, the feature graphic and the phone screenshots (3)", "en-US",
            promote.LISTING_SHA, "Wear OS Production and every testing track stay unchanged",
        ):
            self.assertIn(fact, text)
        self.assertNotIn("(Wear OS), replacing", text)

    def test_check_proves_the_edit_and_deletes_it(self):
        report = self.run_with("check", *inspected(), response(status=204))
        self.assertEqual(report["result"], "checked")
        self.assertEqual(report["lifecycle_validation"]["result"], "published_on_closed_testing")
        self.assertEqual(report["bundle_catalog"]["result"], "ok")
        self.assertEqual(report["track_inventory"]["result"], "ok")
        self.assertEqual(report["cleanup"]["result"], "deleted")
        self.assertEqual(report["store_listing"], {"result": "ok", "http_status": 200, "images": OLD_IMAGES})
        self.assertEqual(self.operations(), [*INSPECTION, ("DELETE", EDIT_URL)])

    def test_submit_stages_phone_production_and_its_graphics_and_commits_them_for_review(self):
        report = self.run_with(
            "submit", *precommit(), response({"id": EDIT_ID}), live("production", PHONE, IN_REVIEW),
        )
        self.assertEqual(report["result"], "committed")
        self.assertEqual(report["review_observation"]["result"], "observed_submitted")
        self.assertEqual(report["cleanup"]["result"], "not_attempted")
        self.assertEqual({name: update["result"] for name, update in report["listing_updates"].items()}, {
            "icon": "staged", "featureGraphic": "staged", "phoneScreenshots": "staged", "wearScreenshots": "unchanged",
        })
        graphics = [
            operation for name, files in NEW_IMAGES.items() for operation in (
                ("DELETE", f"{EDIT_URL}/listings/en-US/{name}"),
                *[("POST", f"{UPLOAD_EDIT_URL}/listings/en-US/{name}?uploadType=media")] * len(files),
                ("GET", f"{EDIT_URL}/listings/en-US/{name}"),
            )
        ]
        self.assertEqual(self.operations(), [
            *INSPECTION, ("PUT", f"{EDIT_URL}/tracks/production"), *graphics,
            ("GET", f"{EDIT_URL}/listings/en-US/wearScreenshots"), ("POST", COMMIT_URL),
            ("GET", f"{APP_URL}/tracks/production/releases"),
        ])
        requests = [call.args[0] for call in self.opener.open.call_args_list]
        self.assertIsNone(requests[-2].data)
        # The release lists only 100019, so 100015 leaves Production.
        self.assertEqual(json.loads(requests[len(INSPECTION)].data), {"track": "production", "releases": [{
            "status": "completed", "versionCodes": ["100019"], "releaseNotes": promote.PHONE_NOTES,
        }]})
        uploads = [request for request in requests if "/upload/" in request.full_url]
        self.assertEqual([request.data for request in uploads], [data for files in NEW_IMAGES.values() for data in files])
        self.assertEqual({request.get_header("Content-type") for request in uploads}, {"image/png"})
        # No bundle is uploaded, and neither Wear OS Production nor any testing track is written.
        self.assertFalse(any("/bundles" in request.full_url for request in uploads))
        for name in ("wear:production", "internal", "wear:internal", "alpha", "beta", "wear:beta"):
            self.assertNotIn(("PUT", f"{EDIT_URL}/tracks/{name}"), self.operations())

    def test_graphics_play_already_has_are_not_sent_again(self):
        # Play may give the digests in base64; an empty type has nothing to delete.
        current = {
            **OLD_IMAGES, "featureGraphic": [],
            "icon": [base64.b64encode(bytes.fromhex(NEW_DIGESTS["icon"][0])).decode()],
        }
        report = self.run_with(
            "submit", *inspected(store=listing(images=current)), staged("production", PHONE),
            *replaced("featureGraphic")[1:], *replaced("phoneScreenshots"), image_list(OLD_IMAGES["wearScreenshots"]),
            response({"id": EDIT_ID}), live("production", PHONE, IN_REVIEW),
        )
        self.assertEqual(report["result"], "committed")
        self.assertEqual(report["listing_updates"]["icon"]["result"], "already_current")
        self.assertNotIn(("DELETE", f"{EDIT_URL}/listings/en-US/icon"), self.operations())
        self.assertNotIn(("DELETE", f"{EDIT_URL}/listings/en-US/featureGraphic"), self.operations())

    def test_a_changed_or_missing_graphic_stops_before_oauth(self):
        for name, change in (("icon-0.png", lambda path: path.write_bytes(b"other")),
                             ("phoneScreenshots-2.png", lambda path: path.unlink())):
            with self.subTest(image=name):
                change(self.source / name)
                for mode in ("check", "submit"):
                    report = self.run_with(mode)
                    self.assertEqual((report["failure"], report["blocking_image"]), ("listing_image_unverified", name))
                (self.source / name).write_bytes(b"icon" if name == "icon-0.png" else b"dark")
        self.oauth.assert_not_called()
        self.opener.open.assert_not_called()

    def test_an_unexpected_store_listing_never_writes(self):
        cases = [
            (listing(languages=("en-US", "zh-TW"))[:1], "listing_languages_mismatch"),
            ([response({"listings": []})], "listing_languages_mismatch"),
            ([listing()[0], response({"images": [{"id": "1", "sha256": "PRIVATE"}]})], "invalid_response"),
            ([listing()[0], http_error(403)], "forbidden"),
        ]
        for index, (store, failure) in enumerate(cases):
            with self.subTest(case=index, failure=failure):
                report = self.run_with("submit", *inspected(store=store), response(status=204))
                self.assertEqual(report["failure"], failure)
                self.assertEqual(self.mutations(), [("POST", f"{APP_URL}/edits"), ("DELETE", EDIT_URL)])

    def test_graphics_that_differ_in_the_edit_do_not_commit(self):
        cases = [
            ("icon", "image_receipt_mismatch", [response({}), response({"image": {"sha256": "a" * 64}})]),
            ("icon", "image_receipt_mismatch", [response({}), response({})]),
            ("icon", "http_error", [response({}), http_error(400, "PRIVATE_TEXT")]),
            ("icon", "image_readback_mismatch", [*replaced("icon")[:-1], image_list(OLD_IMAGES["icon"])]),
            ("phoneScreenshots", "image_readback_mismatch", [
                *replaced("icon"), *replaced("featureGraphic"), *replaced("phoneScreenshots")[:-1],
                image_list(NEW_DIGESTS["phoneScreenshots"][::-1])]),
            ("wearScreenshots", "kept_images_changed", [*staged_listing()[:-1], image_list([])]),
        ]
        for index, (image_type, result, answers) in enumerate(cases):
            with self.subTest(case=index, result=result):
                report = self.run_with("submit", *inspected(), staged("production", PHONE), *answers, response(status=204))
                self.assertEqual(report["listing_updates"][image_type]["result"], result)
                self.assertEqual(report["result"], "failed")
                self.assertEqual(report["cleanup"]["result"], "deleted")
                self.assertEqual(self.operations()[-1], ("DELETE", EDIT_URL))
                self.assertNotIn(("POST", COMMIT_URL), self.operations())

    def test_a_quota_limited_status_read_falls_back_to_the_exact_edit_inventory(self):
        report = self.run_with(
            "check", *inspected(), response(status=204), archive=status_archive(quota_tracks=("internal", "alpha")),
        )
        self.assertEqual(report["result"], "checked")
        self.assertEqual(report["lifecycle_validation"]["result"], "quota_fallback")
        self.assertEqual(report["lifecycle_validation"]["quota_tracks"], ["alpha", "internal"])

    def test_an_unexpected_status_read_stops_before_oauth(self):
        cases = [
            (status_archive({"internal": published(100012)}), "status_track_unverified"),
            (status_archive({"wear:internal": published(200014)}), "status_track_unverified"),
            (status_archive({"alpha": published(100018)}), "status_track_unverified"),
            (status_archive({"alpha": {"result": "pending_release", "http_status": 200, "releases": [
                {"lifecycle_state": IN_REVIEW, "version_codes": [PHONE]}]}}), "status_track_unverified"),
            (status_archive({"alpha": {"result": "forbidden", "http_status": 403}}), "status_track_unverified"),
            (status_archive(age_minutes=31), "status_outside_age_limit"),
            (status_archive(age_minutes=-1), "status_outside_age_limit"),
            ({**status_archive(), "observed_at": "2026-11-26T02:55:00"}, "status_timestamp_invalid"),
            ({**status_archive(), "result": "quota_limited"}, "status_archive_unverified"),
            ({**status_archive(), "package_name": "PRIVATE_PACKAGE"}, "status_archive_unverified"),
            ({**status_archive(), "tracks": {**status_archive()["tracks"], "production": published(PHONE)}},
             "status_archive_unverified"),
        ]
        for index, (archive, failure) in enumerate(cases):
            with self.subTest(case=index, failure=failure):
                report = self.run_with("submit", archive=archive)
                self.assertEqual(report["failure"], failure)
        self.oauth.assert_not_called()
        self.opener.open.assert_not_called()

    def test_a_missing_or_different_bundle_never_writes(self):
        good = catalog()
        cases = [
            ([entry for entry in good if entry["versionCode"] != PHONE], "candidate_missing"),
            ([*good[:5], bundle(PHONE, "a" * 64)], "candidate_conflict"),
            ([*good[:5], bundle(PHONE, None)], "candidate_conflict"),
            ([*good, bundle(PHONE + 1)], "candidate_conflict"),
            ([*good, bundle(300001)], "candidate_conflict"),
        ]
        for index, (bundles, failure) in enumerate(cases):
            with self.subTest(case=index, failure=failure):
                report = self.run_with("submit", *inspected(bundles=bundles), response(status=204))
                self.assertEqual(report["failure"], failure)
                self.assertEqual(self.mutations(), [("POST", f"{APP_URL}/edits"), ("DELETE", EDIT_URL)])

    def test_no_write_without_the_exact_track_inventory(self):
        good = inventory()
        cases = [
            ([*good[:-1], track("production", PHONE)], "inventory_mismatch"),
            (good[:-1], "inventory_mismatch"),
            ([*good[:5], track("wear:production", 200014), good[6]], "inventory_mismatch"),
            ([*good[:5], good[6]], "inventory_mismatch"),
            ([*good[:-1], {"track": "production", "releases": [
                {"status": "completed", "versionCodes": [str(PHONE_PREVIOUS)]},
                {"status": "draft", "versionCodes": [str(PHONE_PREVIOUS)]},
            ]}], "pending_release"),
            ([track("alpha", PHONE), *good[2:]], "inventory_mismatch"),
            ([track("alpha", PHONE), track("internal", 100012), *good[2:]], "inventory_mismatch"),
            ([*good[:2], track("wear:internal", WEAR, userFraction=0.5), *good[3:]], "inventory_mismatch"),
            ([*good, track("PRIVATE_CUSTOM", 100004)], "inventory_mismatch"),
        ]
        for index, (tracks, failure) in enumerate(cases):
            with self.subTest(case=index, failure=failure):
                report = self.run_with("submit", *inspected(tracks=tracks), response(status=204))
                self.assertEqual(report["failure"], failure)
                self.assertEqual(self.mutations(), [("POST", f"{APP_URL}/edits"), ("DELETE", EDIT_URL)])
                self.assertNotIn("PRIVATE", json.dumps(report))

    def test_wrong_staged_notes_do_not_commit(self):
        other = [{"language": note["language"], "text": "Other notes."} for note in promote.PHONE_NOTES]
        report = self.run_with(
            "submit", *inspected(), response(track("production", PHONE, releaseNotes=other)), response(status=204),
        )
        self.assertEqual(report["track_updates"]["production"]["result"], "track_receipt_notes_mismatch")
        self.assertEqual(self.mutations()[-2:], [("PUT", f"{EDIT_URL}/tracks/production"), ("DELETE", EDIT_URL)])
        self.assertNotIn(("POST", COMMIT_URL), self.operations())

    def test_a_rejected_commit_is_cleaned_up_once(self):
        report = self.run_with(
            "submit", *precommit(), http_error(400, "PRIVATE_TEXT", "CHANGES_ALREADY_IN_REVIEW"), response(status=204),
        )
        self.assertEqual(report["result"], "rejected")
        self.assertEqual(report["commit"]["google_reasons"], ["CHANGES_ALREADY_IN_REVIEW"])
        self.assertEqual(report["cleanup"]["result"], "deleted")
        self.assertEqual(self.operations()[-2:], [("POST", COMMIT_URL), ("DELETE", EDIT_URL)])

    def test_a_rejected_commit_names_only_a_known_cause(self):
        cases = [
            ("Changes are sent for review automatically. The query parameter changesNotSentForReview must not be "
             "set.", "review_sent_automatically"),
            ("PRIVATE_TEXT: no countries or regions are selected for this track.", "countries"),
            ("Only releases with status draft may be created on draft app. PRIVATE_TEXT", "draft_app"),
            ("PRIVATE_TEXT", "unrecognized"),
        ]
        for message, cause in cases:
            with self.subTest(cause=cause):
                report = self.run_with("submit", *precommit(), http_error(400, message), response(status=204))
                self.assertEqual(report["result"], "rejected")
                self.assertEqual(report["commit"]["cause"], cause)
                self.assertEqual(report["cleanup"]["result"], "deleted")

    def test_a_commit_play_will_not_send_is_left_for_play_console(self):
        message = (
            "Changes cannot be sent for review automatically. Please set the query parameter "
            "changesNotSentForReview to true. PRIVATE_TEXT"
        )
        report = self.run_with(
            "submit", *precommit(), http_error(400, message), response({"id": EDIT_ID}),
            live("production", PHONE, NOT_SENT),
        )
        self.assertEqual(report["result"], "committed_not_sent_for_review")
        self.assertEqual(report["commit_sent_by_play"]["cause"], "review_must_be_sent_from_console")
        self.assertEqual(report["commit"]["result"], "acknowledged")
        self.assertEqual(report["review_observation"]["result"], "observed_not_sent_for_review")
        self.assertEqual(report["cleanup"]["result"], "not_attempted")
        commits = [url for method, url in self.operations() if method == "POST" and ":commit" in url]
        self.assertEqual(commits, [COMMIT_URL, f"{COMMIT_URL}&changesNotSentForReview=true"])

        # A second refusal is final, and the edit is deleted once.
        report = self.run_with(
            "submit", *precommit(), http_error(400, message), http_error(400, "PRIVATE_TEXT"), response(status=204),
        )
        self.assertEqual(report["result"], "rejected")
        self.assertEqual(report["commit"]["cause"], "unrecognized")
        self.assertEqual(report["cleanup"]["result"], "deleted")
        self.assertEqual(self.mutations().count(("DELETE", EDIT_URL)), 1)

    def test_an_ambiguous_commit_is_reconciled_by_reading_the_production_tracks(self):
        cases = [
            ([live("production", PHONE, NOT_SENT)], "commit_observed"),
            ([live("production", PHONE, IN_REVIEW)], "commit_observed"),
            ([response(status=204)], "commit_indeterminate"),
            ([http_error(403, "Listing releases quota exceeded")], "commit_indeterminate"),
        ]
        for index, (observations, result) in enumerate(cases):
            with self.subTest(case=index, result=result):
                report = self.run_with("submit", *precommit(), TimeoutError("PRIVATE_TIMEOUT"), *observations)
                self.assertEqual(report["result"], result)
                self.assertEqual(report["cleanup"]["result"], "not_attempted")
                self.assertEqual(self.operations().count(("POST", COMMIT_URL)), 1)

    def test_main_writes_the_approval_only_after_a_passed_check(self):
        directory = Path(self.status_path).parent
        self.status_path.write_text(json.dumps(status_archive()), encoding="utf-8")
        self.opener.open.side_effect = [*inspected(), response(status=204)]
        with patch.dict("os.environ", {"PLAY_SERVICE_JSON_B64": "PRIVATE_VAULT_VALUE"}):
            code = promote.main(["play_promote.py", "check", str(self.status_path), str(self.source),
                                 str(directory / "report.json"), str(directory / "approval.txt")])
        self.assertEqual(code, 0)
        self.assertEqual((directory / "approval.txt").read_text(encoding="utf-8").strip(), promote.approval_text())

        self.status_path.write_text(json.dumps(status_archive(age_minutes=40)), encoding="utf-8")
        (directory / "approval.txt").unlink()
        with patch.dict("os.environ", {"PLAY_SERVICE_JSON_B64": "PRIVATE_VAULT_VALUE"}):
            code = promote.main(["play_promote.py", "check", str(self.status_path), str(self.source),
                                 str(directory / "report.json"), str(directory / "approval.txt")])
        self.assertEqual(code, 1)
        self.assertFalse((directory / "approval.txt").exists())
        self.assertEqual(promote.main(["play_promote.py", "submit", "a", "b", "c", "d"]), 2)


if __name__ == "__main__":
    unittest.main()
