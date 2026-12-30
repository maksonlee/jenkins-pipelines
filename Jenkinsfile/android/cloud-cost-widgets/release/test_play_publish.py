import hashlib
import io
import json
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import play_alpha_status as alpha_status
import play_publish as publish


PACKAGE = "com.maksonlee.cloudcost.aws"
APP_URL = f"https://androidpublisher.googleapis.com/androidpublisher/v3/applications/{PACKAGE}"
EDIT_ID = "PRIVATE_EDIT"
EDIT_URL = f"{APP_URL}/edits/{EDIT_ID}"
UPLOAD_URL = (
    "https://androidpublisher.googleapis.com/upload/androidpublisher/v3/"
    f"applications/{PACKAGE}/edits/{EDIT_ID}/bundles?uploadType=media"
)
COMMIT_URL = f"{EDIT_URL}:commit?changesInReviewBehavior=ERROR_IF_IN_REVIEW"
PHONE_TRACK = "alpha"
INTERNAL_TRACK = "internal"
WEAR_TRACK = "wear:internal"
# This release ships phone 1.0.19 alone, to Closed testing (alpha). The phone stays at 100015 on Internal testing
# and 100019 on Production, and Wear OS at 200016 on both.
PHONE = 100020
PHONE_PREDECESSOR = 100019
PHONE_INTERNAL = 100015
PHONE_PRODUCTION = 100019
WEAR = 200016
WEAR_PRODUCTION = 200016
PHONE_BETA = 100005
WEAR_BETA = 200005
PHONE_BUNDLE = b"verified test phone bytes for 1.0.19"
PHONE_DIGEST = hashlib.sha256(PHONE_BUNDLE).hexdigest()
RELEASE_INPUTS = {
    "PRODUCT_SHA": "a" * 40,
    "PIPELINE_SHA": "b" * 40,
    "SIGNED_BUILD": "19",
    "SIGNED_PHONE_SHA256": PHONE_DIGEST,
}
NOW = datetime(2026, 11, 24, 10, 0, tzinfo=timezone.utc)
IN_REVIEW = "RELEASE_LIFECYCLE_STATE_IN_REVIEW"
NOT_SENT = "RELEASE_LIFECYCLE_STATE_NOT_SENT_FOR_REVIEW"
PUBLISHED = "RELEASE_LIFECYCLE_STATE_PUBLISHED"
QUOTA_REASON = "listing_releases_quota_exceeded"
NO_CONTENT = {"result": "no_content", "http_status": 204}
TRACK_NAMES = ("alpha", "internal", "wear:internal")


def response(value=None, status=200):
    stream = io.BytesIO(b"" if status == 204 else json.dumps(value).encode())
    stream.status = status
    return stream


def http_error(status, message="", reason=None):
    document = {"error": {
        "status": "PERMISSION_DENIED" if status == 403 else "FAILED_PRECONDITION",
        "message": message,
        "details": [{
            "@type": "type.googleapis.com/google.rpc.ErrorInfo",
            "reason": reason,
            "metadata": {"editId": EDIT_ID},
        }],
    }}
    return urllib.error.HTTPError(
        "https://example.invalid/PRIVATE_URL", status, "PRIVATE_ERROR", {},
        io.BytesIO(json.dumps(document).encode()),
    )


def bundle(code, digest="c" * 64):
    return {"versionCode": code, "sha256": digest}


def catalog():
    return [bundle(PHONE_PREDECESSOR), bundle(PHONE_INTERNAL), bundle(WEAR)]


def track(name, code, **details):
    return {"track": name, "releases": [{
        "status": "completed", "versionCodes": [str(code)], **details,
    }]}


def observed(code, state=PUBLISHED):
    return {"lifecycle_state": state, "version_codes": [code]}


def verified_track(code):
    return {"result": "ok", "http_status": 200, "releases": [observed(code)]}


def live(name, code, state=PUBLISHED):
    return response({"releases": [{
        "track": name, "releaseLifecycleState": state, "activeArtifacts": [{"versionCode": code}],
    }]})


def preflight(override=None, quota_tracks=(), age_minutes=5):
    tracks = {
        "alpha": verified_track(PHONE_PREDECESSOR),
        "internal": verified_track(PHONE_INTERNAL),
        "wear:internal": verified_track(WEAR),
    }
    for name in quota_tracks:
        tracks[name] = {"result": "forbidden", "http_status": 403, "google_status": "PERMISSION_DENIED", "quota": QUOTA_REASON}
    if override:
        tracks.update(override)
    return {
        "package_name": PACKAGE,
        "result": "quota_limited" if quota_tracks else "checked",
        "observed_at": (NOW - timedelta(minutes=age_minutes)).isoformat(),
        "oauth": {"result": "ok", "http_status": 200},
        "tracks": tracks,
    }


def expected_inventory():
    return [
        track(PHONE_TRACK, PHONE_PREDECESSOR), track(INTERNAL_TRACK, PHONE_INTERNAL), track(WEAR_TRACK, WEAR),
        track("beta", PHONE_BETA), track("wear:beta", WEAR_BETA),
        track("production", PHONE_PRODUCTION), track("wear:production", WEAR_PRODUCTION),
    ]


def edit_snapshot(bundles=None, tracks=None):
    return [
        response({"id": EDIT_ID}),
        response({"bundles": catalog() if bundles is None else bundles}),
        response({"tracks": expected_inventory() if tracks is None else tracks}),
    ]


def staged(name, code):
    return response(track(name, code, releaseNotes=list(reversed(publish.RELEASE_NOTES[name]))))


def completed_precommit():
    return [
        *edit_snapshot(), response(bundle(PHONE, PHONE_DIGEST)), staged(PHONE_TRACK, PHONE),
    ]


class PlayPublishTest(unittest.TestCase):
    def setUp(self):
        self.opener = Mock(spec=urllib.request.OpenerDirector)
        opener_patch = patch.object(urllib.request, "build_opener", return_value=self.opener)
        loader_patch = patch.object(publish, "load_release_bundles", return_value={"phone": PHONE_BUNDLE})
        oauth_patch = patch.object(publish, "get_access_token", return_value=("PRIVATE_TOKEN", 200))
        archive_patch = patch.object(publish, "read_archive", return_value=json.dumps(preflight()).encode())
        clock_patch = patch.object(publish, "datetime", wraps=datetime)
        opener_patch.start()
        self.loader = loader_patch.start()
        self.oauth = oauth_patch.start()
        self.archive = archive_patch.start()
        clock_patch.start().now.return_value = NOW
        for patcher in (opener_patch, loader_patch, oauth_patch, archive_patch, clock_patch):
            self.addCleanup(patcher.stop)

    def run_with(self, *responses, archive=None, release_inputs=RELEASE_INPUTS):
        if archive is not None:
            self.archive.return_value = json.dumps(archive).encode()
        self.opener.open.side_effect = responses
        report = publish.run_publish(Path("synthetic-archive"), "PRIVATE_VAULT_VALUE", release_inputs)
        self.assertNotIn("PRIVATE", json.dumps(report))
        return report

    def requests(self):
        return [call.args[0] for call in self.opener.open.call_args_list]

    def operations(self):
        return [(request.get_method(), request.full_url) for request in self.requests()]

    def mutations(self):
        return [operation for operation in self.operations() if operation[0] != "GET"]

    def test_only_phone_closed_testing_is_a_target_and_internal_testing_is_guarded(self):
        self.assertEqual(publish.TRACKS, {PHONE_TRACK: PHONE})
        self.assertEqual(publish.PREDECESSORS, {PHONE_TRACK: PHONE_PREDECESSOR})
        self.assertEqual(publish.EXPECTED_ACTIVE, {
            PHONE_TRACK: PHONE_PREDECESSOR, INTERNAL_TRACK: PHONE_INTERNAL, WEAR_TRACK: WEAR,
            "beta": PHONE_BETA, "wear:beta": WEAR_BETA,
            "production": PHONE_PRODUCTION, "wear:production": WEAR_PRODUCTION,
        })
        # The archived status read must cover exactly the guarded tracks.
        self.assertEqual(set(publish.GUARDED_TRACKS), set(TRACK_NAMES))
        self.assertEqual(set(publish.GUARDED_TRACKS), set(alpha_status.TRACK_NAMES))
        # Every guarded track holds a release; an empty one is proven by the exact edit inventory instead.
        self.assertTrue(set(publish.GUARDED_TRACKS) <= set(publish.EXPECTED_ACTIVE))
        self.assertFalse(hasattr(publish, "WEAR_NOTES"))

    def test_phone_closed_testing_advances_in_one_edit_with_the_approved_bytes(self):
        report = self.run_with(*completed_precommit(), response({"id": EDIT_ID}), live(PHONE_TRACK, PHONE))

        self.assertEqual(report["result"], "committed")
        self.assertEqual(report["version_names"], {"phone": "1.0.19"})
        self.assertEqual(report["build_number"], 19)
        self.assertEqual(report["candidates"], {PHONE_TRACK: {"version_code": PHONE, "sha256": PHONE_DIGEST}})
        self.loader.assert_called_once_with(
            Path("synthetic-archive"), RELEASE_INPUTS["PRODUCT_SHA"], RELEASE_INPUTS["PIPELINE_SHA"],
            {"phone": PHONE_DIGEST},
        )
        self.archive.assert_called_once_with(Path("synthetic-archive").resolve(), "alpha-status.json")
        self.assertEqual(report["lifecycle_validation"], {
            "result": "signed_preflight", "quota_tracks": [], "archive_build": 19,
            "archive_sha256": hashlib.sha256(self.archive.return_value).hexdigest(),
            "observed_at": preflight()["observed_at"], "fresh_inventory": "verified",
        })
        self.assertEqual(report["bundle_catalog"]["predecessors"], {
            PHONE_TRACK: {"version_code": PHONE_PREDECESSOR, "result": "present"},
        })
        self.assertEqual(report["uploads"], {PHONE_TRACK: report["uploads"][PHONE_TRACK]})
        self.assertEqual(report["uploads"][PHONE_TRACK]["result"], "uploaded")
        self.assertEqual(report["track_updates"][PHONE_TRACK]["matched_note_locales"], ["en-US", "zh-TW"])
        self.assertEqual(report["review_observation"]["result"], "observed_submitted")
        self.assertEqual(report["cleanup"]["result"], "not_attempted")
        self.assertEqual(self.operations(), [
            ("POST", f"{APP_URL}/edits"),
            ("GET", f"{EDIT_URL}/bundles"),
            ("GET", f"{EDIT_URL}/tracks"),
            ("POST", UPLOAD_URL),
            ("PUT", f"{EDIT_URL}/tracks/alpha"),
            ("POST", COMMIT_URL),
            ("GET", f"{APP_URL}/tracks/alpha/releases"),
        ])
        requests = self.requests()
        self.assertEqual(requests[3].data, PHONE_BUNDLE)
        self.assertEqual(requests[3].get_header("Content-type"), "application/octet-stream")
        self.assertEqual(json.loads(requests[4].data), {
            "track": "alpha",
            "releases": [{"versionCodes": ["100020"], "status": "completed", "releaseNotes": publish.PHONE_NOTES}],
        })
        self.assertIsNone(requests[5].data)
        # No Wear OS track and no other phone track is ever written.
        for name in ("internal", "wear:internal", "beta", "production", "wear:beta", "wear:production"):
            self.assertNotIn(("PUT", f"{EDIT_URL}/tracks/{name}"), self.operations())

    def test_release_notes_fit_play_limits(self):
        self.assertEqual(publish.RELEASE_NOTES, {PHONE_TRACK: publish.PHONE_NOTES})
        self.assertEqual([note["language"] for note in publish.PHONE_NOTES], ["en-US", "zh-TW"])
        for note in publish.PHONE_NOTES:
            self.assertLessEqual(len(note["text"]), 500)
            self.assertNotIn("*", note["text"])

    def test_quota_limited_reads_fall_back_to_the_exact_fresh_edit_inventory(self):
        quota = {"result": "forbidden", "http_status": 403, "quota": QUOTA_REASON}
        for quota_tracks in (("alpha",), TRACK_NAMES):
            with self.subTest(quota_tracks=quota_tracks):
                self.opener.open.reset_mock()
                report = self.run_with(
                    *completed_precommit(), response({"id": EDIT_ID}),
                    http_error(403, "Listing releases quota exceeded"),
                    archive=preflight(quota_tracks=quota_tracks),
                )
                self.assertEqual(report["result"], "committed")
                validation = report["lifecycle_validation"]
                self.assertEqual(validation["result"], "quota_fallback")
                self.assertEqual(sorted(validation["quota_tracks"]), sorted(quota_tracks))
                self.assertEqual(validation["fresh_inventory"], "verified")
                for name in quota_tracks:
                    self.assertEqual(report["preflight_tracks"][name], quota)
                self.assertEqual(report["review_observation"]["result"], "unconfirmed")
                self.assertEqual(self.operations().count(("POST", COMMIT_URL)), 1)

    def test_quota_fallback_still_requires_the_exact_fresh_edit_inventory(self):
        good = expected_inventory()
        for tracks in (good[:-1], [*good[:2], track(WEAR_TRACK, 200014), *good[3:]]):
            with self.subTest(tracks=tracks):
                self.opener.open.reset_mock()
                report = self.run_with(
                    *edit_snapshot(tracks=tracks), response(status=204), archive=preflight(quota_tracks=TRACK_NAMES),
                )
                self.assertEqual(report["failure"], "fresh_inventory_mismatch")
                self.assertEqual(report["lifecycle_validation"]["fresh_inventory"], "inventory_mismatch")
                self.assertEqual(self.mutations(), [("POST", f"{APP_URL}/edits"), ("DELETE", EDIT_URL)])

    def test_a_non_quota_read_failure_still_stops_before_oauth(self):
        for observation in (
            {"result": "forbidden", "http_status": 403},
            {"result": "http_error", "http_status": 429, "quota": QUOTA_REASON},
        ):
            with self.subTest(observation=observation):
                report = self.run_with(archive=preflight({"alpha": observation}, quota_tracks=("internal",)))
                self.assertEqual(report["failure"], "preflight_track_unverified")
                self.assertEqual(report["blocking_track"], "alpha")
        self.oauth.assert_not_called()
        self.opener.open.assert_not_called()

    def test_unexpected_lifecycle_observations_stop_before_oauth(self):
        cases = [
            ("alpha", verified_track(PHONE)),
            ("alpha", verified_track(100008)),
            ("alpha", {"result": "pending_release", "http_status": 200, "releases": [observed(PHONE, IN_REVIEW)]}),
            ("alpha", {"result": "forbidden", "http_status": 403}),
            ("alpha", NO_CONTENT),
            ("internal", verified_track(PHONE)),
            ("internal", verified_track(100014)),
            ("internal", {"result": "pending_release", "http_status": 200, "releases": [observed(PHONE, NOT_SENT)]}),
            ("internal", {"result": "forbidden", "http_status": 403}),
            ("internal", NO_CONTENT),
            ("wear:internal", verified_track(200014)),
            ("wear:internal", {"result": "pending_release", "http_status": 200, "releases": [observed(200016, NOT_SENT)]}),
            ("wear:internal", NO_CONTENT),
        ]
        for name, observation in cases:
            with self.subTest(track=name, observation=observation):
                report = self.run_with(archive=preflight({name: observation}))
                self.assertEqual(report["failure"], "preflight_track_unverified")
                self.assertEqual(report["blocking_track"], name)
        self.oauth.assert_not_called()
        self.opener.open.assert_not_called()

    def test_stale_future_inconsistent_or_wrong_scope_preflight_stops_before_oauth(self):
        cases = [
            (preflight(age_minutes=30.01), "preflight_outside_age_limit"),
            (preflight(age_minutes=-1), "preflight_outside_age_limit"),
            ({**preflight(), "observed_at": "2026-11-24T09:59:00"}, "preflight_timestamp_invalid"),
            ({**preflight(), "package_name": "PRIVATE_PACKAGE"}, "preflight_archive_unverified"),
            ({**preflight(), "result": "quota_limited"}, "preflight_archive_unverified"),
            ({**preflight(quota_tracks=("internal",)), "result": "checked"}, "preflight_archive_unverified"),
            # The archive must cover exactly the guarded tracks: no more, no fewer.
            ({**preflight(), "tracks": {**preflight()["tracks"], "production": NO_CONTENT}}, "preflight_archive_unverified"),
            ({**preflight(), "tracks": {k: v for k, v in preflight()["tracks"].items() if k != "alpha"}},
             "preflight_archive_unverified"),
        ]
        for archive, failure in cases:
            with self.subTest(failure=failure):
                report = self.run_with(archive=archive)
                self.assertEqual(report["failure"], failure)
        self.oauth.assert_not_called()
        self.opener.open.assert_not_called()

    def test_no_write_without_exact_full_edit_inventory(self):
        good = expected_inventory()
        cases = [
            (good[1:], "fresh_inventory_mismatch"),
            ([track(PHONE_TRACK, PHONE), *good[1:]], "fresh_inventory_mismatch"),
            ([track(PHONE_TRACK, 100010), *good[1:]], "fresh_inventory_mismatch"),
            ([track(PHONE_TRACK, PHONE_PREDECESSOR, userFraction=0.5), *good[1:]], "fresh_inventory_mismatch"),
            ([good[0], track(INTERNAL_TRACK, PHONE), *good[2:]], "fresh_inventory_mismatch"),
            ([good[0], *good[2:]], "fresh_inventory_mismatch"),
            ([*good[:2], track(WEAR_TRACK, 200014), *good[3:]], "fresh_inventory_mismatch"),
            (good[:-1], "fresh_inventory_mismatch"),
            ([*good[:3], track("beta", 100006), *good[4:]], "fresh_inventory_mismatch"),
            ([*good[:5], track("production", PHONE), good[6]], "fresh_inventory_mismatch"),
            ([*good[:6], track("wear:production", 200014)], "fresh_inventory_mismatch"),
            (good[:5], "fresh_inventory_mismatch"),
            ([*good, track("PRIVATE_UNRELATED", 100004, status="draft")], "unrelated_pending_release"),
        ]
        for index, (tracks, failure) in enumerate(cases):
            with self.subTest(case=index, failure=failure):
                self.opener.open.reset_mock()
                report = self.run_with(*edit_snapshot(tracks=tracks), response(status=204))
                self.assertEqual(report["failure"], failure)
                self.assertEqual(self.mutations(), [("POST", f"{APP_URL}/edits"), ("DELETE", EDIT_URL)])

    def test_inventory_mismatch_reports_standard_tracks_and_counts_custom_ones(self):
        tracks = [
            track(PHONE_TRACK, PHONE_PREDECESSOR, countryTargeting={"countries": ["US"]}), *expected_inventory()[1:],
            track("wear:alpha", 200006), track("PRIVATE_CUSTOM", 100004),
        ]
        report = self.run_with(*edit_snapshot(tracks=tracks), response(status=204))
        self.assertEqual(report["failure"], "fresh_inventory_mismatch")
        self.assertEqual(report["track_inventory"]["observed_active"], {
            "alpha": {"releases": [{"status": "completed", "version_codes": [PHONE_PREDECESSOR]}], "custom_targeting": True},
            "beta": {"releases": [{"status": "completed", "version_codes": [PHONE_BETA]}], "custom_targeting": False},
            "internal": {"releases": [{"status": "completed", "version_codes": [PHONE_INTERNAL]}], "custom_targeting": False},
            "production": {"releases": [{"status": "completed", "version_codes": [PHONE_PRODUCTION]}], "custom_targeting": False},
            "wear:alpha": {"releases": [{"status": "completed", "version_codes": [200006]}], "custom_targeting": False},
            "wear:beta": {"releases": [{"status": "completed", "version_codes": [WEAR_BETA]}], "custom_targeting": False},
            "wear:internal": {"releases": [{"status": "completed", "version_codes": [WEAR]}], "custom_targeting": False},
            "wear:production": {
                "releases": [{"status": "completed", "version_codes": [WEAR_PRODUCTION]}], "custom_targeting": False,
            },
        })
        self.assertEqual(report["track_inventory"]["other_active_track_count"], 1)

    def test_missing_predecessor_or_newer_code_never_uploads(self):
        cases = [
            ([bundle(PHONE_INTERNAL), bundle(WEAR)], "predecessor_missing", PHONE_TRACK),
            ([*catalog(), bundle(PHONE + 1)], "candidate_conflict", None),
            ([*catalog(), bundle(300001)], "candidate_conflict", None),
            ([*catalog(), bundle(PHONE, "a" * 64)], "candidate_conflict", None),
        ]
        for bundles, failure, blocking in cases:
            with self.subTest(failure=failure, bundles=bundles):
                self.opener.open.reset_mock()
                report = self.run_with(*edit_snapshot(bundles=bundles), response(status=204))
                self.assertEqual(report["failure"], failure)
                if blocking:
                    self.assertEqual(report["blocking_track"], blocking)
                self.assertEqual(self.mutations(), [("POST", f"{APP_URL}/edits"), ("DELETE", EDIT_URL)])

    def test_archive_verification_happens_before_oauth(self):
        for field in ("SIGNED_PHONE_SHA256", "SIGNED_BUILD"):
            with self.subTest(field=field):
                report = self.run_with(release_inputs={**RELEASE_INPUTS, field: "PRIVATE_VALUE"})
                self.assertEqual(report["artifact_verification"]["result"], "invalid_release_parameters")
        report = self.run_with(release_inputs={k: v for k, v in RELEASE_INPUTS.items() if k != "SIGNED_PHONE_SHA256"})
        self.assertEqual(report["artifact_verification"]["result"], "invalid_release_parameters")
        self.loader.assert_not_called()

        self.loader.return_value = {"phone": b"wrong signed bytes"}
        report = self.run_with()
        self.assertEqual(report["artifact_verification"]["result"], "hash_mismatch")
        self.archive.assert_not_called()

        self.loader.side_effect = publish.ArtifactVerificationError("PRIVATE_PATH")
        report = self.run_with()
        self.assertEqual(report["artifact_verification"]["result"], "failed")
        self.archive.assert_not_called()

        self.loader.side_effect = None
        self.loader.return_value = {"phone": PHONE_BUNDLE}
        self.archive.side_effect = publish.ArtifactVerificationError("PRIVATE_PATH")
        report = self.run_with()
        self.assertEqual(report["failure"], "preflight_archive_unverified")
        self.oauth.assert_not_called()
        self.opener.open.assert_not_called()

    def test_existing_matching_candidate_upload_is_reused(self):
        report = self.run_with(
            *edit_snapshot(bundles=[*catalog(), bundle(PHONE, PHONE_DIGEST)]),
            staged(PHONE_TRACK, PHONE), response({"id": EDIT_ID}), live(PHONE_TRACK, PHONE),
        )
        self.assertEqual(report["result"], "committed")
        self.assertEqual(report["uploads"][PHONE_TRACK]["result"], "reused")
        self.assertEqual(self.operations().count(("POST", UPLOAD_URL)), 0)

    def test_wrong_upload_receipt_stops_before_any_track_update(self):
        cases = [
            response(bundle(PHONE, "a" * 64)),
            response(bundle(PHONE_PREDECESSOR, PHONE_DIGEST)),
            response(bundle(WEAR, PHONE_DIGEST)),
        ]
        for index, receipt in enumerate(cases):
            with self.subTest(case=index):
                self.opener.open.reset_mock()
                report = self.run_with(*edit_snapshot(), receipt, response(status=204))
                self.assertEqual(report["uploads"][PHONE_TRACK]["result"], "bundle_receipt_mismatch")
                self.assertNotIn("PUT", [method for method, _ in self.operations()])
                self.assertEqual(self.mutations()[-2:], [("POST", UPLOAD_URL), ("DELETE", EDIT_URL)])

    def test_staged_wrong_notes_do_not_commit(self):
        other_notes = [{"language": note["language"], "text": "Other notes."} for note in publish.PHONE_NOTES]
        report = self.run_with(
            *edit_snapshot(), response(bundle(PHONE, PHONE_DIGEST)),
            response(track(PHONE_TRACK, PHONE, releaseNotes=other_notes)),
            response(status=204),
        )
        self.assertEqual(report["track_updates"][PHONE_TRACK]["result"], "track_receipt_notes_mismatch")
        self.assertEqual(self.mutations()[-2:], [("PUT", f"{EDIT_URL}/tracks/alpha"), ("DELETE", EDIT_URL)])
        self.assertNotIn(("POST", COMMIT_URL), self.operations())


    def test_a_commit_play_will_not_send_is_left_for_play_console(self):
        message = (
            "Changes cannot be sent for review automatically. Please set the query parameter "
            "changesNotSentForReview to true. PRIVATE_TEXT"
        )
        report = self.run_with(
            *completed_precommit(), http_error(400, message), response({"id": EDIT_ID}),
            live(PHONE_TRACK, PHONE, NOT_SENT),
        )
        self.assertEqual(report["result"], "committed_not_sent_for_review")
        self.assertEqual(report["commit_sent_by_play"]["cause"], "review_must_be_sent_from_console")
        self.assertEqual(report["review_observation"]["result"], "observed_not_sent_for_review")
        self.assertEqual(report["cleanup"]["result"], "not_attempted")
        commits = [url for method, url in self.operations() if method == "POST" and ":commit" in url]
        self.assertEqual(commits, [COMMIT_URL, f"{COMMIT_URL}&changesNotSentForReview=true"])
        self.assertNotIn(("DELETE", EDIT_URL), self.operations())
    def test_hard_prerequisite_and_existing_review_have_one_cleanup(self):
        cases = [
            (400, "Only releases with status draft may be created on draft app. PRIVATE_TEXT", None),
            (400, "PRIVATE_TEXT", "CHANGES_ALREADY_IN_REVIEW"),
            (403, "PRIVATE_TEXT", None),
        ]
        for status, message, reason in cases:
            with self.subTest(status=status, reason=reason):
                self.opener.open.reset_mock()
                report = self.run_with(*completed_precommit(), http_error(status, message, reason), response({}))
                self.assertEqual(report["result"], "rejected")
                self.assertEqual(report["commit"]["http_status"], status)
                if reason:
                    self.assertEqual(report["commit"]["google_reasons"], [reason])
                elif status == 400:
                    self.assertEqual(report["commit"]["prerequisite"], "draft_app")
                self.assertEqual(self.operations()[-2:], [("POST", COMMIT_URL), ("DELETE", EDIT_URL)])
                self.assertEqual(self.operations().count(("POST", COMMIT_URL)), 1)

    def test_ambiguous_commit_only_reconciles_the_exact_code(self):
        cases = [
            (TimeoutError("PRIVATE_TIMEOUT"), live(PHONE_TRACK, PHONE), "submission_observed"),
            (TimeoutError("PRIVATE_TIMEOUT"), live(PHONE_TRACK, PHONE_PREDECESSOR), "commit_indeterminate"),
            (response({"id": "PRIVATE_WRONG_EDIT"}), live(PHONE_TRACK, PHONE, NOT_SENT), "commit_indeterminate"),
            (http_error(503), http_error(403, "Listing releases quota exceeded"), "commit_indeterminate"),
        ]
        for index, (problem, observation, result) in enumerate(cases):
            with self.subTest(case=index, result=result):
                self.opener.open.reset_mock()
                report = self.run_with(*completed_precommit(), problem, observation)
                self.assertEqual(report["result"], result)
                self.assertEqual(report["cleanup"]["result"], "not_attempted")
                self.assertEqual(self.operations()[-2:], [
                    ("POST", COMMIT_URL),
                    ("GET", f"{APP_URL}/tracks/alpha/releases"),
                ])
                self.assertEqual(self.operations().count(("POST", COMMIT_URL)), 1)

    def test_an_unsent_target_is_reported_after_an_acknowledged_commit(self):
        report = self.run_with(*completed_precommit(), response({"id": EDIT_ID}), live(PHONE_TRACK, PHONE, NOT_SENT))
        self.assertEqual(report["result"], "committed")
        self.assertEqual(report["review_observation"]["result"], "observed_not_sent_for_review")


if __name__ == "__main__":
    unittest.main()
