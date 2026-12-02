"""Promote the Wear OS bundle on Internal testing to Wear OS Production in one guarded edit.

`check` opens an edit, proves Play's bundle catalog and track inventory, deletes the edit and writes the approval
text. `submit` repeats the proof in a new edit, stages the Production release and commits it. Managed publishing is
off, so Play sends the commit for review itself. No bundle is uploaded: it was built, signed and verified by an
earlier release build and is already on Play.
"""

import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from play_alpha_status import TRACK_NAMES as STATUS_TRACKS, lifecycle_error
from play_preflight import APPLICATION_URL, PACKAGE_NAME, NoRedirect, PreflightError, get_access_token
from play_publish import cleanup_edit, commit_for_review, publisher_request
from play_submission_preflight import (
    edit_request, error_outcome, outcome, read_edit_section, read_live_track, repeated_field, require_edit_id,
    summarize_bundles, summarize_edit_track,
)


WEAR_NOTES = [
    {"language": "en-US", "text": (
        "First release: see the AWS-reported spending of your monthly cost budgets in the watch app, a Tile and "
        "on your watch face, from your phone or read directly from AWS."
    )},
    {"language": "zh-TW", "text": (
        "第一個正式版：在手錶 App、資訊方塊和錶面上查看 AWS 回報的每月成本預算支出，資料可以來自手機，"
        "也可以直接向 AWS 讀取。"
    )},
]
PRODUCTION = "production"
WEAR_PRODUCTION = "wear:production"
SOURCE_SHA = "f0b0b96181f54d8ac48acbf0a8b6acb341048762"
# The Wear OS review rejected 1.0.11 (200012) under WO-V13. Wear OS 1.0.12 uses a black background and replaces it;
# the phone stays at 1.0.12 (100013) on Production.
TRACKS = {WEAR_PRODUCTION: 200013}
VERSION_NAMES = {WEAR_PRODUCTION: "1.0.12"}
FORM_FACTOR_NAMES = {WEAR_PRODUCTION: "Wear OS"}
# The Wear OS app never passed review, so Production users get it for the first time.
RELEASE_NOTES = {WEAR_PRODUCTION: WEAR_NOTES}
# Release #22 built, signed and verified the Wear OS bundle from SOURCE_SHA and #23 committed it to Internal
# testing. This is the digest #22 archived; #20 built the same bytes, but Play refused #21's commit.
BUNDLE_SHA256 = {
    200013: "08951a04c6baa939c42d8eaa70d056587501634bdaae58642a306e0c6ceb8604",
}
BUILT_BY = {WEAR_PRODUCTION: (22, 23)}
# Release #19 (2026-11-26) put 200012 on Wear OS Production; the promotion replaces it.
PREDECESSORS = {WEAR_PRODUCTION: 200012}
# Every track that holds a release before the promotion. Phone Production stays unchanged. The Open testing tracks
# are inactive but still list 1.0.4, as the internal publisher records.
EXPECTED_ACTIVE = {
    "alpha": 100009, "internal": 100013, "wear:internal": 200013, "beta": 100005, "wear:beta": 200005,
    PRODUCTION: 100013, **PREDECESSORS,
}
# The archived lifecycle read must show the promoted bundle published on Internal testing.
SOURCE_TRACKS = {WEAR_PRODUCTION: "wear:internal"}
REPORTED_TRACKS = {
    f"{prefix}{name}" for prefix in ("", "wear:") for name in ("production", "beta", "alpha", "internal")
}
PUBLISHED = "RELEASE_LIFECYCLE_STATE_PUBLISHED"
NOT_SENT = "RELEASE_LIFECYCLE_STATE_NOT_SENT_FOR_REVIEW"
SUBMITTED_STATES = {
    "RELEASE_LIFECYCLE_STATE_IN_REVIEW", "RELEASE_LIFECYCLE_STATE_APPROVED_NOT_PUBLISHED", PUBLISHED,
}
QUOTA_REASON = "listing_releases_quota_exceeded"
MAX_STATUS_AGE_SECONDS = 30 * 60
# Build #18 passed changesNotSentForReview=true while Play would send the commit itself, and Play rejected it with
# 400 INVALID_ARGUMENT. commit_for_review passes it only when Play asks for it.
EDIT_ROOT = f"{APPLICATION_URL}/edits"


def approval_text():
    parts = [
        f"{FORM_FACTOR_NAMES[track]} {VERSION_NAMES[track]} ({code}) to Production"
        f"{' (Wear OS)' if track == WEAR_PRODUCTION else ''}, replacing {PREDECESSORS[track]}, "
        f"AAB SHA-256 {BUNDLE_SHA256[code]}, "
        f"built by release #{BUILT_BY[track][0]} and on Internal testing since #{BUILT_BY[track][1]}"
        for track, code in TRACKS.items()
    ]
    return (
        f"Promote {PACKAGE_NAME}: " + "; ".join(parts) + f". Source {SOURCE_SHA}. Play's bundle catalog matched "
        "the digest in this build. Phone Production and every testing track stay unchanged. Play sends the commit "
        "for review, unless it asks for the changes to be sent from Play Console."
    )


def check_status_archive(path, report):
    try:
        archive = json.loads(Path(path).read_bytes())
    except (OSError, ValueError, RecursionError):
        report.update(result="blocked", failure="status_archive_unverified")
        return False
    if (
        not isinstance(archive, dict)
        or archive.get("package_name") != PACKAGE_NAME
        or archive.get("result") not in ("checked", "quota_limited")
        or archive.get("oauth") != outcome("ok", 200)
        or not isinstance(archive.get("tracks"), dict)
        or set(archive["tracks"]) != set(STATUS_TRACKS)
    ):
        report.update(result="blocked", failure="status_archive_unverified")
        return False
    try:
        observed_at = datetime.fromisoformat(archive.get("observed_at", "").replace("Z", "+00:00"))
        if observed_at.utcoffset() != timedelta(0):
            raise ValueError("expected UTC observation")
        age = (datetime.now(timezone.utc) - observed_at).total_seconds()
    except (AttributeError, TypeError, ValueError, OverflowError):
        report.update(result="blocked", failure="status_timestamp_invalid")
        return False
    if not 0 <= age <= MAX_STATUS_AGE_SECONDS:
        report.update(result="blocked", failure="status_outside_age_limit")
        return False
    quota_tracks = []
    for track in STATUS_TRACKS:
        snapshot = archive["tracks"][track]
        if not isinstance(snapshot, dict):
            report.update(result="blocked", failure="status_track_unverified", blocking_track=track)
            return False
        if (
            snapshot.get("result") == "forbidden" and snapshot.get("http_status") == 403
            and snapshot.get("quota") == QUOTA_REASON
        ):
            # The fresh edit inventory still has to show this track's exact release before any write.
            quota_tracks.append(track)
            continue
        allowed = outcome("ok", 200, releases=[{"lifecycle_state": PUBLISHED, "version_codes": [EXPECTED_ACTIVE[track]]}])
        if snapshot != allowed:
            report.update(result="blocked", failure="status_track_unverified", blocking_track=track)
            return False
    if bool(quota_tracks) != (archive["result"] == "quota_limited"):
        report.update(result="blocked", failure="status_archive_unverified")
        return False
    report["lifecycle_validation"] = {
        "result": "quota_fallback" if quota_tracks else "published_on_internal",
        "quota_tracks": quota_tracks,
        "observed_at": observed_at.isoformat(),
    }
    return True


def inspect_bundles(content, status):
    snapshot = summarize_bundles(content, status, TRACKS, BUNDLE_SHA256)
    codes = [bundle["versionCode"] for bundle in content.get("bundles", [])]
    # Phone and Wear reserve separate 100,000-code ranges. A newer code means the pipeline's view is out of date.
    newer = {
        track: sorted(code for code in codes if expected < code < (expected // 100_000 + 1) * 100_000)
        for track, expected in TRACKS.items()
    }
    unexpected = sorted(code for code in codes if code >= 300_000)
    if snapshot["result"] == "ok" and (any(newer.values()) or unexpected):
        snapshot["result"] = "candidate_conflict"
    if any(newer.values()) or unexpected:
        snapshot["newer_version_codes"] = newer
        snapshot["unexpected_version_codes"] = unexpected
    if snapshot["result"] == "ok" and any(
        candidate["result"] != "hash_matches" for candidate in snapshot["candidates"].values()
    ):
        snapshot["result"] = "candidate_missing"
    return snapshot


def inspect_tracks(content, status):
    if not content:
        raise PreflightError("invalid_response", status)
    inventory = repeated_field(content, "tracks", status, {"kind": "androidpublisher#tracksListResponse"})
    seen = set()
    active = {}
    pending = False
    for entry in inventory:
        track = entry.get("track")
        if not isinstance(track, str) or not track.strip() or track in seen:
            raise PreflightError("invalid_response", status)
        seen.add(track)
        snapshot = summarize_edit_track(entry, status, track)
        pending |= snapshot["result"] == "pending_release"
        custom_targeting = any(
            raw.get("countryTargeting", {}) != {} or "userFraction" in raw for raw in entry.get("releases", [])
        )
        if snapshot["releases"]:
            active[track] = (snapshot["releases"], custom_targeting)
    if pending:
        return outcome("pending_release", status)
    expected = {
        track: ([{"status": "completed", "version_codes": [code]}], False) for track, code in EXPECTED_ACTIVE.items()
    }
    if active != expected:
        observed = {
            track: {"releases": releases, "custom_targeting": targeting}
            for track, (releases, targeting) in sorted(active.items()) if track in REPORTED_TRACKS
        }
        return outcome(
            "inventory_mismatch", status, observed_active=observed,
            other_active_track_count=sum(track not in REPORTED_TRACKS for track in active),
        )
    return outcome("ok", status)


def inspect_edit(opener, token, edit_url, report):
    # Both sections are read before deciding, so the evidence always shows the whole edit.
    report["bundle_catalog"] = read_edit_section(opener, token, f"{edit_url}/bundles", inspect_bundles)
    report["track_inventory"] = read_edit_section(opener, token, f"{edit_url}/tracks", inspect_tracks)
    for section in ("bundle_catalog", "track_inventory"):
        if report[section]["result"] != "ok":
            report.update(result="blocked", failure=report[section]["result"])
            return False
    return True


def stage_tracks(opener, token, edit_url, report):
    for track, code in TRACKS.items():
        notes = RELEASE_NOTES[track]
        expected_release = {"status": "completed", "version_codes": [code]}
        body = {"track": track, "releases": [{
            "status": "completed", "versionCodes": [str(code)], "releaseNotes": notes,
        }]}
        try:
            receipt, status = publisher_request(
                opener, token, "PUT", f"{edit_url}/tracks/{track}",
                json.dumps(body).encode("utf-8"), "application/json",
            )
            snapshot = summarize_edit_track(receipt, status, track)
            if snapshot["releases"] != [expected_release]:
                raise PreflightError("track_receipt_mismatch", status)
            staged_notes = receipt["releases"][0].get("releaseNotes", notes)
            if (
                not isinstance(staged_notes, list) or len(staged_notes) != len(notes)
                or not all(note in staged_notes for note in notes)
            ):
                raise PreflightError("track_receipt_notes_mismatch", status)
        except PreflightError as error:
            report["track_updates"][track] = error_outcome(error)
            return False
        report["track_updates"][track] = outcome("staged", status, release=expected_release)
    return True


def observe(opener, token):
    tracks = {}
    for track, code in TRACKS.items():
        snapshot = read_live_track(opener, token, track, collect_error=lifecycle_error)
        states = {
            release["lifecycle_state"] for release in snapshot.get("releases", []) if release["version_codes"] == [code]
        }
        tracks[track] = outcome(
            snapshot["result"], snapshot["http_status"], expected_version_code=code, lifecycle_states=sorted(states),
        )
        if "quota" in snapshot:
            tracks[track]["quota"] = snapshot["quota"]
    states = [entry["lifecycle_states"] for entry in tracks.values()]
    if all(state == [NOT_SENT] for state in states):
        result = "observed_not_sent_for_review"
    elif all(state and set(state) <= SUBMITTED_STATES for state in states):
        result = "observed_submitted"
    else:
        result = "unconfirmed"
    return {"result": result, "tracks": tracks}


def run(mode, status_path, encoded):
    report = {
        "mode": mode,
        "result": "failed",
        "package_name": PACKAGE_NAME,
        "source_sha": SOURCE_SHA,
        "candidates": {
            track: {"version_name": VERSION_NAMES[track], "version_code": code, "sha256": BUNDLE_SHA256[code]}
            for track, code in TRACKS.items()
        },
        "lifecycle_validation": {"result": "not_attempted"},
        "oauth": outcome(),
        "edit_insert": outcome(),
        "bundle_catalog": outcome(),
        "track_inventory": outcome(),
        "track_updates": {track: outcome() for track in TRACKS},
        "commit": outcome(),
        "review_observation": {"result": "not_attempted"},
        "cleanup": outcome(),
    }
    if not check_status_archive(status_path, report):
        return report
    opener = urllib.request.build_opener(NoRedirect())
    try:
        token, status = get_access_token(opener, encoded)
    except PreflightError as error:
        report["oauth"] = error_outcome(error)
        return report
    report["oauth"] = outcome("ok", status)
    try:
        receipt, status = edit_request(opener, token, "POST", EDIT_ROOT)
        edit_id = require_edit_id(receipt, status)
    except PreflightError as error:
        report["edit_insert"] = error_outcome(error)
        return report
    report["edit_insert"] = outcome("ok", status)

    edit_url = f"{EDIT_ROOT}/{edit_id}"
    cleanup_allowed = True
    try:
        if not inspect_edit(opener, token, edit_url, report):
            return report
        if mode == "check":
            report["result"] = "checked"
            return report
        if not stage_tracks(opener, token, edit_url, report):
            return report
        cleanup_allowed = False
        try:
            status, sent_by_play = commit_for_review(opener, token, edit_url, edit_id, report)
        except PreflightError as error:
            report["commit"] = error_outcome(error)
            if error.http_status in {400, 401, 403, 404, 409, 412, 422}:
                cleanup_allowed = True
                report["result"] = "rejected"
                return report
            report["result"] = "commit_indeterminate"
        else:
            report["commit"] = outcome("acknowledged", status)
            report["result"] = "committed" if sent_by_play else "committed_not_sent_for_review"
        report["review_observation"] = observe(opener, token)
        if report["result"] == "commit_indeterminate" and report["review_observation"]["result"] != "unconfirmed":
            report["result"] = "commit_observed"
        return report
    finally:
        if cleanup_allowed:
            report["cleanup"] = cleanup_edit(opener, token, edit_url)
            if report["cleanup"]["result"] != "deleted":
                report["failure"] = "cleanup_failed"
                if report["result"] == "checked":
                    report["result"] = "failed"


def main(argv):
    if len(argv) not in (4, 5) or argv[1] not in ("check", "submit") or (argv[1] == "check") != (len(argv) == 5):
        print("Usage: play_promote.py check STATUS REPORT APPROVAL | play_promote.py submit STATUS REPORT",
              file=sys.stderr)
        return 2
    mode = argv[1]
    report = run(mode, argv[2], os.environ.pop("PLAY_SERVICE_JSON_B64", ""))
    try:
        Path(argv[3]).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        if mode == "check" and report["result"] == "checked":
            Path(argv[4]).write_text(approval_text() + "\n", encoding="utf-8")
    except (OSError, ValueError):
        print("Could not write Google Play production promotion evidence.", file=sys.stderr)
        return 1
    if mode == "check":
        return 0 if report["result"] == "checked" else 1
    return 0 if report["result"] in {"committed", "committed_not_sent_for_review", "commit_observed"} else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
