"""Promote the phone bundle on Closed testing to Production, with the phone's listing graphics, in one guarded edit.

`check` opens an edit, proves Play's bundle catalog, track inventory and store listing, deletes the edit and writes the
approval text. `submit` repeats the proof in a new edit, stages the Production release and the listing graphics, reads
the graphics back and commits both together. Managed publishing is off, so Play sends the commit for review itself. No
bundle is uploaded: it was built, signed and verified by an earlier release build and is already on Play. The graphics
come from a checkout of the app repository and must match the digests below.
"""

import base64
import hashlib
import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from play_alpha_status import TRACK_NAMES as STATUS_TRACKS, lifecycle_error
from play_preflight import APPLICATION_URL, PACKAGE_NAME, NoRedirect, PreflightError, get_access_token
from play_publish import UPLOAD_TIMEOUT_SECONDS, UPLOAD_URL, cleanup_edit, commit_for_review, publisher_request
from play_submission_preflight import (
    edit_request, error_outcome, outcome, read_edit_section, read_live_track, repeated_field, require_edit_id,
    summarize_bundles, summarize_edit_track,
)


PHONE_NOTES = [
    {"language": "en-US", "text": (
        "A new look, light and dark, for the app, the home-screen widget and the app icon. A ring shows how much of the "
        "budget is used.\n\n"
        "New: Set up with a computer. Run one command in AWS CloudShell and scan the QR code it shows to fill in the "
        "budget and keys. The camera is used only for this, and images are not saved.\n\n"
        "Setup help now opens the online manual."
    )},
    {"language": "zh-TW", "text": (
        "App、桌面小工具和 App 圖示換上新外觀，淺色和深色都有，並用圓環顯示預算已使用的比例。\n\n"
        "新功能「用電腦設定」：在 AWS CloudShell 執行一行指令，再用 App 掃描畫面上的 QR code，就會自動填入預算和金鑰。相機只用來掃描，影像不會儲存。\n\n"
        "「設定說明」現在會開啟線上手冊。"
    )},
]
PRODUCTION = "production"
WEAR_PRODUCTION = "wear:production"
SOURCE_SHA = "2f3be4335318ae253a5038d5b3dd14200388d75d"
# Phone 1.0.18 has the new design and the setup with a computer and replaces 1.0.14 (100015); Wear OS stays at 1.0.14
# (200015) on Production.
TRACKS = {PRODUCTION: 100019}
VERSION_NAMES = {PRODUCTION: "1.0.18"}
FORM_FACTOR_NAMES = {PRODUCTION: "phone"}
# Production users update from 1.0.14, so the notes cover 1.0.15 to 1.0.18.
RELEASE_NOTES = {PRODUCTION: PHONE_NOTES}
# Release #52 built, signed and verified the phone bundle from SOURCE_SHA and #53 (2026-12-30) committed it to Closed
# testing. This is the digest #52 archived.
BUNDLE_SHA256 = {
    100019: "832490e1c18f9f0ca5999ee6aefa903f74dd3d4e914fc99ec04ec0fde640c4dd",
}
BUILT_BY = {PRODUCTION: (52, 53)}
# Release #33 (2026-12-16) committed 100015 to phone Production. The promotion replaces it.
PREDECESSORS = {PRODUCTION: 100015}
# Every track that holds a release before the promotion. #55 (2026-12-30) read 100019 as published on Closed testing,
# and #37 (2026-12-16) found 200015 on Wear OS Production, which stays unchanged. The Open testing tracks are inactive
# but still list 1.0.4, as the internal publisher records.
EXPECTED_ACTIVE = {
    "alpha": 100019, "internal": 100015, "wear:internal": 200015, "beta": 100005, "wear:beta": 200005,
    WEAR_PRODUCTION: 200015, **PREDECESSORS,
}
# The archived lifecycle read must show the promoted bundle published on Closed testing.
SOURCE_TRACKS = {PRODUCTION: "alpha"}
# The phone's listing graphics at LISTING_SHA in the app repository. Play lists each file's SHA-256, in display order.
LISTING_SHA = "6ff51f330e34c3dc61d80c33300a65bde727224e"
LISTING_LANGUAGE = "en-US"
LISTING_IMAGES = {
    "icon": [
        ("store/aws/artwork/play-icon-512.png", "653b402f2ce363e99df876acb16ccee18a938452eea63cc2f860f45aa49b30ae"),
    ],
    "featureGraphic": [
        ("store/aws/artwork/en-US/feature-graphic-1024x500.png",
         "5845131c759f7cf6d052a006e6256aa68d0798aed32473cb2e40c0549e6ad97a"),
    ],
    "phoneScreenshots": [
        ("store/aws/screenshots/en-US/phone-1-budgets.png",
         "8b5304b9e8d5d2f7cb4b512e2b688158b0d2b75b894fbb7888fcb1a930a102e6"),
        ("store/aws/screenshots/en-US/phone-2-widgets.png",
         "a545b435c33a50128ad4b6363e4215034483c82a4d60e2d5efdf2c7dd798bedc"),
        ("store/aws/screenshots/en-US/phone-3-details.png",
         "6de5fc2a81b2e62b1d38faa43e4bb88873612fbc2da65b361674424a58e92c75"),
        ("store/aws/screenshots/en-US/phone-4-dark.png",
         "2e7968b74c65a6bfc504cb914c83108a155dfa908ea50ec12f463cacb75d1fb4"),
        ("store/aws/screenshots/en-US/phone-5-settings.png",
         "b93dc60ed7bc728b1e3e92271a34a923ce8a14eb46d7a2a067e7dcd7fa1157b4"),
    ],
}
# The watch screenshots show Wear OS 1.0.14, which stays on Production, so they must stay as they are.
KEPT_IMAGES = ("wearScreenshots",)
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
        f"built by release #{BUILT_BY[track][0]} and on Closed testing since #{BUILT_BY[track][1]}"
        for track, code in TRACKS.items()
    ]
    return (
        f"Promote {PACKAGE_NAME}: " + "; ".join(parts) + f". Source {SOURCE_SHA}. Play's bundle catalog matched "
        "the digest in this build. The same edit replaces the icon, the feature graphic and the phone screenshots "
        f"({len(LISTING_IMAGES['phoneScreenshots'])}) of the {LISTING_LANGUAGE} store listing with those of commit "
        f"{LISTING_SHA}. The listing text, the Wear OS screenshots, Wear OS Production and every testing track stay "
        "unchanged. Play sends the commit for review, unless it asks for the changes to be sent from Play Console."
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
        "result": "quota_fallback" if quota_tracks else "published_on_closed_testing",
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


def load_listing_images(root, report):
    """Return the approved graphics by type, or None when a file is missing or is not the approved one."""
    images = {}
    for image_type, assets in LISTING_IMAGES.items():
        images[image_type] = []
        for name, digest in assets:
            try:
                data = (Path(root) / name).read_bytes()
            except OSError:
                data = b""
            if hashlib.sha256(data).hexdigest() != digest:
                report.update(result="blocked", failure="listing_image_unverified", blocking_image=name)
                return None
            images[image_type].append(data)
    return images


def image_digest(image):
    # Play gives the SHA-256 as hexadecimal or base64 text; anything else cannot be compared.
    digest = image.get("sha256")
    if not isinstance(digest, str):
        return None
    if re.fullmatch(r"[0-9a-fA-F]{64}", digest):
        return digest.lower()
    try:
        decoded = base64.b64decode(digest + "=" * (-len(digest) % 4), altchars=b"-_", validate=True)
    except ValueError:
        return None
    return decoded.hex() if len(decoded) == 32 else None


def read_listing_images(opener, token, edit_url, image_type):
    content, status = edit_request(
        opener, token, "GET", f"{edit_url}/listings/{LISTING_LANGUAGE}/{image_type}",
    )
    digests = [image_digest(image) for image in repeated_field(content, "images", status, {})]
    if None in digests:
        raise PreflightError("invalid_response", status)
    return digests


def inspect_listing(opener, token, edit_url):
    """Prove that the store has only the expected language, and record the graphics it holds now."""
    try:
        content, status = edit_request(opener, token, "GET", f"{edit_url}/listings")
        listings = repeated_field(content, "listings", status, {"kind": "androidpublisher#listingsListResponse"})
        if [listing.get("language") for listing in listings] != [LISTING_LANGUAGE]:
            return outcome("listing_languages_mismatch", status, language_count=len(listings))
        current = {
            image_type: read_listing_images(opener, token, edit_url, image_type)
            for image_type in (*LISTING_IMAGES, *KEPT_IMAGES)
        }
    except PreflightError as error:
        return error_outcome(error)
    return outcome("ok", status, images=current)


def stage_listing(opener, token, edit_url, edit_id, images, report):
    kept = {image_type: report["store_listing"]["images"][image_type] for image_type in KEPT_IMAGES}
    for image_type, assets in LISTING_IMAGES.items():
        expected = [digest for _, digest in assets]
        path = f"listings/{LISTING_LANGUAGE}/{image_type}"
        try:
            if report["store_listing"]["images"][image_type] == expected:
                report["listing_updates"][image_type] = outcome("already_current")
                continue
            if report["store_listing"]["images"][image_type]:
                publisher_request(opener, token, "DELETE", f"{edit_url}/{path}")
            for data, digest in zip(images[image_type], expected, strict=True):
                receipt, status = publisher_request(
                    opener, token, "POST", f"{UPLOAD_URL}/{edit_id}/{path}?uploadType=media", data, "image/png",
                    UPLOAD_TIMEOUT_SECONDS,
                )
                image = receipt.get("image")
                if not isinstance(image, dict) or image_digest(image) != digest:
                    raise PreflightError("image_receipt_mismatch", status)
            if read_listing_images(opener, token, edit_url, image_type) != expected:
                raise PreflightError("image_readback_mismatch", status)
        except PreflightError as error:
            report["listing_updates"][image_type] = error_outcome(error)
            return False
        report["listing_updates"][image_type] = outcome("staged", status, image_count=len(expected))
    for image_type, before in kept.items():
        try:
            if read_listing_images(opener, token, edit_url, image_type) != before:
                raise PreflightError("kept_images_changed")
        except PreflightError as error:
            report["listing_updates"][image_type] = error_outcome(error)
            return False
        report["listing_updates"][image_type] = outcome("unchanged")
    return True


def inspect_edit(opener, token, edit_url, report):
    # Every section is read before deciding, so the evidence always shows the whole edit.
    report["bundle_catalog"] = read_edit_section(opener, token, f"{edit_url}/bundles", inspect_bundles)
    report["track_inventory"] = read_edit_section(opener, token, f"{edit_url}/tracks", inspect_tracks)
    report["store_listing"] = inspect_listing(opener, token, edit_url)
    for section in ("bundle_catalog", "track_inventory", "store_listing"):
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


def run(mode, status_path, listing_root, encoded):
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
        "listing_source_sha": LISTING_SHA,
        "store_listing": outcome(),
        "track_updates": {track: outcome() for track in TRACKS},
        "listing_updates": {image_type: outcome() for image_type in (*LISTING_IMAGES, *KEPT_IMAGES)},
        "commit": outcome(),
        "review_observation": {"result": "not_attempted"},
        "cleanup": outcome(),
    }
    if not check_status_archive(status_path, report):
        return report
    images = load_listing_images(listing_root, report)
    if images is None:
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
        if not stage_listing(opener, token, edit_url, edit_id, images, report):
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
    if len(argv) not in (5, 6) or argv[1] not in ("check", "submit") or (argv[1] == "check") != (len(argv) == 6):
        print("Usage: play_promote.py check STATUS SOURCE REPORT APPROVAL | "
              "play_promote.py submit STATUS SOURCE REPORT", file=sys.stderr)
        return 2
    mode = argv[1]
    report = run(mode, argv[2], argv[3], os.environ.pop("PLAY_SERVICE_JSON_B64", ""))
    try:
        Path(argv[4]).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        if mode == "check" and report["result"] == "checked":
            Path(argv[5]).write_text(approval_text() + "\n", encoding="utf-8")
    except (OSError, ValueError):
        print("Could not write Google Play production promotion evidence.", file=sys.stderr)
        return 1
    if mode == "check":
        return 0 if report["result"] == "checked" else 1
    return 0 if report["result"] in {"committed", "committed_not_sent_for_review", "commit_observed"} else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
