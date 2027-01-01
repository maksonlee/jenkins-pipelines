"""Upload the approved release AAB to one Google Play track and commit the edit.

Usage: play_upload.py SERVICE_JSON AAB PACKAGE TRACK STATUS ROLLOUT_FRACTION RELEASE_NOTES_JSON

Environment:
  EXPECTED_AAB_SHA256      SHA-256 shown in the approval input; the bundle must still match it.
  RELEASE_ARTIFACT_REPORT  Optional report from scripts/check_android_release_artifact.py; it must have passed for
                           this commit, bundle, package and version.
  PLAY_VERSION_NAME/CODE   The pubspec version the report is compared with.
  PLAY_METADATA_ROOT       <module>/src/main/play; its listings/ and app details (contact-*.txt,
                           default-language.txt) are synced into the same edit when present.
  PLAY_VERIFY_INTERNAL_DRAFT  Bootstrap an unpublished app on Internal without canceling reviews and verify readback.
  PLAY_VERIFY_INTERNAL_BUNDLE_ONLY  Verify an Internal completed upload that only writes the bundle and release notes.
  PLAY_VERIFY_INITIAL_LISTING  Verify initial-draft listing details and image hashes before and after commit.
  PLAY_VERIFY_INTERNAL_UPDATE  Verify and replace a previously approved Internal release.
  PLAY_PREVIOUS_INTERNAL_VERSION_CODE  Approved predecessor's version code for an Internal update.
  PLAY_PREVIOUS_INTERNAL_AAB_SHA256  Approved predecessor's AAB hash for an Internal update.
  PLAY_UPDATE_INTERNAL_DESCRIPTIONS  Allow guarded short and full description changes in en-US and zh-TW.
  PLAY_PREVIOUS_INTERNAL_LISTING_SHA256  Approved predecessor's localized title and description checksum.

One edit uploads the bundle, syncs listing text, graphics and app details, sets the track release and is
committed. Flutter, native Android and veil-android releases all upload through this tool.

It also holds the store listing rules that the listing tools (play_store_listing.py, play_default_listing.py and
play_draft_listing.py) share: the directory layout and text limits, the support contact formats, the approved plan
and its SHA-256, and how a listing's text and approved images are written to an edit.
"""

import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys

import play_api

IMAGE_TYPES = {
    'icon': 'icon',
    'feature-graphic': 'featureGraphic',
    'phone-screenshots': 'phoneScreenshots',
    'seven-inch-screenshots': 'sevenInchScreenshots',
    'ten-inch-screenshots': 'tenInchScreenshots',
    # The directory names Gradle Play Publisher uses for the same image types.
    'tablet-screenshots': 'sevenInchScreenshots',
    'large-tablet-screenshots': 'tenInchScreenshots',
    'tv-banner': 'tvBanner',
    'tv-screenshots': 'tvScreenshots',
    'wear-screenshots': 'wearScreenshots',
}
DETAIL_FILES = (('contact-email.txt', 'contactEmail'), ('contact-phone.txt', 'contactPhone'),
                ('contact-website.txt', 'contactWebsite'), ('default-language.txt', 'defaultLanguage'))
LISTING_LIMITS = (('title', 30), ('short description', 80), ('full description', 4000))
EMAIL = re.compile(r'[^\s@]+@[^\s@]+\.[^\s@]+')
HTTPS_URL = re.compile(r'https://[^\s/]+(?:/\S*)?')
PACKAGE = re.compile(r'[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+')
SHA256 = re.compile(r'[a-f0-9]{64}')
PNG_HEADER = b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR'


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def inside(root: pathlib.Path, path: pathlib.Path) -> pathlib.Path:
    """Refuse a path, such as a symbolic link, that leads out of the approved metadata directory."""
    if not path.resolve().is_relative_to(root):
        raise SystemExit(f'Play metadata leaves the approved source directory: {path.name}')
    return path


def plan_json(plan: dict) -> bytes:
    """The bytes of a listing plan, whose SHA-256 the approval names."""
    return (json.dumps(plan, ensure_ascii=False, sort_keys=True, indent=2) + '\n').encode('utf-8')


def approved_plan(prepared: bytes, approved_digest: str) -> dict:
    """The plan of the files as they are now; it must be the one whose SHA-256 was approved."""
    if digest(prepared) != approved_digest:
        raise SystemExit('Play listing files differ from the approved plan')
    return json.loads(prepared)


def listing_rows(token: str, edit_url: str) -> dict:
    """The listings of an edit by language."""
    rows = play_api.request_json('GET', edit_url + '/listings', token=token).get('listings', [])
    listings = {row['language']: row for row in rows}
    if len(listings) != len(rows):
        raise SystemExit('Google Play returned more than one listing for a language')
    return listings


def write_listing_text(token: str, url: str, language: str, current, listing: dict) -> tuple[dict, list]:
    """Add the listing of a language Play lacks, or patch only the fields that differ.

    Returns the listing Play should now hold and the names of the fields written."""
    if current is None:
        row = {'language': language, **listing}
        play_api.request_json('PUT', url, token=token, data=row)
        return row, sorted(listing)
    patch = {key: value for key, value in listing.items() if current.get(key) != value}
    if patch:
        play_api.request_json('PATCH', url, token=token, data=patch)
    return {**current, **patch}, sorted(patch)


def upload_approved_image(token: str, url: str, root: pathlib.Path, asset: dict, content_type: str = 'image/png') -> None:
    """Upload one image of an approved plan to url; the file and Play's SHA-256 must both match the plan."""
    data = inside(root, root / asset['file']).read_bytes()
    if digest(data) != asset['sha256']:
        raise SystemExit(f'Image changed after approval: {asset["file"]}')
    uploaded = play_api.request_json('POST', url + '?uploadType=media', token=token, data=data,
                                     content_type=content_type)
    returned = uploaded.get('image', {}).get('sha256')
    if not returned or play_api.sha256_hex(returned) != asset['sha256']:
        raise SystemExit(f'Play returned a different SHA-256 for {asset["file"]}')


def verify_bundle(bundle: bytes, package_name: str, environ=os.environ, source_commit=None) -> None:
    sha256 = digest(bundle)
    expected = environ.get('EXPECTED_AAB_SHA256', '').strip()
    if expected and expected != sha256:
        raise SystemExit('Release AAB no longer matches the SHA-256 approved for upload')
    report_path = environ.get('RELEASE_ARTIFACT_REPORT')
    if not report_path:
        return
    report = json.loads(pathlib.Path(report_path).read_text(encoding='utf-8'))
    if source_commit is None:
        source_commit = subprocess.check_output(['git', '-C', 'source', 'rev-parse', 'HEAD'], text=True).strip()
    if (
        report.get('status') != 'passed'
        or report.get('source_commit') != source_commit
        or report.get('sha256') != sha256
        or report.get('package') != package_name
        or report.get('version_name') != environ.get('PLAY_VERSION_NAME')
        or str(report.get('version_code')) != environ.get('PLAY_VERSION_CODE')
    ):
        raise SystemExit('Release artifact no longer matches the successful pre-publication checks')
    print(f'Verified upload artifact: source={source_commit}, sha256={sha256}')


def load_release_notes(path: str) -> list:
    with open(path, 'r', encoding='utf-8') as file:
        by_language = json.load(file)
    if not isinstance(by_language, dict) or not by_language:
        raise SystemExit('Google Play release notes are required')
    notes = []
    for language, text in sorted(by_language.items()):
        if not isinstance(language, str) or not isinstance(text, str) or not text.strip():
            raise SystemExit(f'Invalid Google Play release note for language: {language!r}')
        normalized = text.strip()
        if len(normalized) > 500:
            raise SystemExit(f'Google Play release notes exceed 500 characters for {language}: {len(normalized)}')
        notes.append({'language': language, 'text': normalized})
    return notes


def track_release(version_code: str, status: str, rollout_fraction: str, notes: list) -> dict:
    release = {'versionCodes': [version_code], 'status': status, 'releaseNotes': notes}
    if status == 'inProgress':
        if not rollout_fraction.strip():
            raise SystemExit('PLAY_ROLLOUT_FRACTION is required when PLAY_RELEASE_STATUS=inProgress')
        try:
            fraction = float(rollout_fraction)
        except ValueError:
            raise SystemExit(f'Invalid PLAY_ROLLOUT_FRACTION: {rollout_fraction!r}')
        if not 0 < fraction < 1:
            raise SystemExit('PLAY_ROLLOUT_FRACTION must be greater than 0 and less than 1')
        release['userFraction'] = fraction
    elif rollout_fraction.strip():
        print(f'Ignoring PLAY_ROLLOUT_FRACTION because release status is {status}.')
    return release


def read_required_text(path: pathlib.Path) -> str:
    if not path.is_file():
        raise SystemExit(f'Missing Play listing metadata file: {path}')
    text = path.read_text(encoding='utf-8').strip()
    if not text:
        raise SystemExit(f'Play listing metadata file is empty: {path}')
    return text


def content_type_for_image(path: pathlib.Path) -> str:
    suffix = path.suffix.lower()
    if suffix == '.png':
        return 'image/png'
    if suffix in ('.jpg', '.jpeg'):
        return 'image/jpeg'
    raise SystemExit(f'Unsupported Play listing image type: {path}')


def listing_text(language_dir: pathlib.Path) -> dict:
    text_files = [language_dir / name for name in ('title.txt', 'short-description.txt', 'full-description.txt')]
    if not any(path.exists() for path in text_files):
        return {}
    values = [read_required_text(path) for path in text_files]
    for (name, limit), value in zip(LISTING_LIMITS, values):
        if len(value) > limit:
            raise SystemExit(f'Play {name} for {language_dir.name} exceeds {limit} characters: {len(value)}')
    return dict(zip(('title', 'shortDescription', 'fullDescription'), values))


def listing_image_sets(language_dir: pathlib.Path):
    for local_name, image_type in IMAGE_TYPES.items():
        directory = language_dir / 'graphics' / local_name
        if directory.is_dir():
            images = sorted(p for p in directory.iterdir() if p.is_file() and p.suffix.lower() in ('.png', '.jpg', '.jpeg'))
            if images:
                yield image_type, images


def plan_draft_listings(token: str, edit_url: str, metadata_root: str) -> dict:
    listings_root = pathlib.Path(metadata_root) / 'listings'
    if not metadata_root or not listings_root.is_dir():
        return {}
    listings = play_api.request_json('GET', edit_url + '/listings', token=token).get('listings', [])
    existing = {listing['language']: listing for listing in listings}
    plan = {}
    for language_dir in sorted(path for path in listings_root.iterdir() if path.is_dir()):
        listing = listing_text(language_dir)
        if listing:
            current = existing.get(language_dir.name)
            if current is None:
                plan[language_dir.name] = ('PUT', listing)
                print(f'New Play listing text for {language_dir.name}.')
            else:
                plan[language_dir.name] = ('PATCH', listing)
                fields = ', '.join(key for key, value in listing.items() if current.get(key) != value)
                print(f'Play listing text for {language_dir.name}, fields to update: {fields or "none"}.')
    return plan


def sync_listing_metadata(token: str, package_name: str, edit_id: str, metadata_root: str, draft_plan=None,
                          *, update_phone_screenshots=False) -> dict:
    listings_root = pathlib.Path(metadata_root) / 'listings'
    if not metadata_root or not listings_root.is_dir():
        print(f'No Play listing metadata found at {listings_root}; skipping listing sync.')
        return {}
    base = play_api.app_url(package_name)
    upload_base = play_api.upload_url(package_name)
    listings_url = base + f'/edits/{edit_id}/listings'
    language_dirs = sorted(path for path in listings_root.iterdir() if path.is_dir())
    updated = {}
    image_count = 0
    for language_dir in language_dirs:
        language = play_api.quote(language_dir.name)
        if draft_plan is None:
            method, listing = 'PUT', listing_text(language_dir)
        else:
            method, listing = draft_plan.get(language_dir.name, ('', {}))
        if listing:
            updated[language] = listing
            if not update_phone_screenshots:
                play_api.request_json(method, listings_url + f'/{language}', token=token, data=listing)
                print(f'Updated Play listing text for {language_dir.name}.')

        for image_type, images in listing_image_sets(language_dir):
            path = f'/edits/{edit_id}/listings/{language}/{play_api.quote(image_type)}'
            if update_phone_screenshots:
                if image_type != 'phoneScreenshots':
                    continue
                current = listing_image_hashes(token, base + path)
                if current == image_hashes(images):
                    continue
                if current:
                    play_api.request_json('DELETE', base + path, token=token)
            elif draft_plan is not None:
                if play_api.request_json('GET', base + path, token=token).get('images'):
                    print(f'Kept existing Play {image_type} image(s) for {language_dir.name}.')
                    continue
            else:
                # Google Play sometimes fails an upload, and a POST is never repeated: send only what has changed.
                current = listing_image_hashes(token, base + path)
                if current == image_hashes(images):
                    print(f'Play already has the {len(images)} {image_type} image(s) for {language_dir.name}.')
                    continue
                if current:
                    play_api.request_json('DELETE', base + path, token=token)
            for image in images:
                play_api.request_json('POST', upload_base + path + '?uploadType=media', token=token,
                                      data=image.read_bytes(), content_type=content_type_for_image(image))
                image_count += 1
            print(f'Uploaded {len(images)} Play {image_type} image(s) for {language_dir.name}.')
    print(f'Play listing metadata sync complete: {len(updated)} language(s), {image_count} image(s).')
    return updated


def listing_details(metadata_root: str) -> dict:
    if not metadata_root:
        return {}
    details = {}
    for name, field in DETAIL_FILES:
        path = pathlib.Path(metadata_root) / name
        if path.is_file():
            details[field] = read_required_text(path)
    return details


def sync_app_details(token: str, package_name: str, edit_id: str, metadata_root: str) -> dict:
    """Send the contact details and default language kept beside the listings, when the project keeps any."""
    details = listing_details(metadata_root)
    if not details:
        return {}
    play_api.request_json('PATCH', play_api.app_url(package_name) + f'/edits/{edit_id}/details', token=token, data=details)
    print(f'Updated Play app details: {", ".join(sorted(details))}.')
    return details


def image_hashes(images):
    return [digest(image.read_bytes()) for image in images]


def listing_image_hashes(token: str, url: str) -> list:
    images = play_api.request_json('GET', url, token=token).get('images', [])
    return [play_api.sha256_hex(image.get('sha256') or '') for image in images]


def verify_listing_assets(token: str, edit_url: str, metadata_root: str, details: dict, *, before_screenshot_update=False) -> None:
    if details:
        current = play_api.request_json('GET', edit_url + '/details', token=token)
        if any(current.get(key) != value for key, value in details.items()):
            raise SystemExit('Google Play app details differ from the approved listing')
    for locale in sorted((pathlib.Path(metadata_root) / 'listings').iterdir()):
        if not locale.is_dir():
            continue
        for image_type, images in listing_image_sets(locale):
            if before_screenshot_update and image_type == 'phoneScreenshots':
                continue
            url = edit_url + f'/listings/{play_api.quote(locale.name)}/{play_api.quote(image_type)}'
            if listing_image_hashes(token, url) != image_hashes(images):
                raise SystemExit(f'Google Play {locale.name} {image_type} differs from the approved image set')


def verify_play_bundle(bundle: dict, version_code: str, sha256: str) -> None:
    if str(bundle.get('versionCode')) != version_code or str(bundle.get('sha256', '')).lower() != sha256:
        raise SystemExit('Google Play bundle version or SHA-256 differs from the approved artifact')


def has_existing_bundle(token: str, edit_url: str, version_code: str, sha256: str) -> bool:
    tracks = play_api.request_json('GET', edit_url + '/tracks', token=token).get('tracks', [])
    if any(track.get('releases') for track in tracks):
        raise SystemExit('Google Play already has a track release; refusing an initial-draft commit')
    apks = play_api.request_json('GET', edit_url + '/apks', token=token).get('apks', [])
    if apks:
        raise SystemExit('Google Play already has APKs outside the approved initial draft')
    bundles = play_api.request_json('GET', edit_url + '/bundles', token=token).get('bundles', [])
    if len(bundles) > 1:
        raise SystemExit('Google Play already has multiple bundles outside the approved initial draft')
    if bundles:
        verify_play_bundle(bundles[0], version_code, sha256)
    return bool(bundles)


def internal_release(token: str, edit_url: str, version_code: str, statuses: tuple) -> dict:
    internal = play_api.request_json('GET', edit_url + '/tracks/internal', token=token)
    releases = internal.get('releases', [])
    if (internal.get('track', 'internal') != 'internal' or len(releases) != 1
            or releases[0].get('status') not in statuses
            or list(map(str, releases[0].get('versionCodes', []))) != [version_code]):
        raise SystemExit('Google Play did not show the approved version and status as the sole Internal release')
    return releases[0]


def canonical_release(release: dict) -> str:
    normalized = dict(release)
    for key in ('versionCodes', 'releaseNotes'):
        if key in normalized:
            normalized[key] = sorted(normalized[key], key=lambda item: json.dumps(item, sort_keys=True))
    targeting = normalized.get('countryTargeting')
    if targeting and 'countries' in targeting:
        normalized['countryTargeting'] = {**targeting, 'countries': sorted(targeting['countries'])}
    return json.dumps(normalized, sort_keys=True)


def other_track_snapshot(token: str, edit_url: str) -> tuple:
    # Track and release arrays are not ordered by the API. Keep only in-memory digests of release-bearing tracks.
    tracks = play_api.request_json('GET', edit_url + '/tracks', token=token).get('tracks', [])
    snapshots = []
    for track in tracks:
        if track.get('track') == 'internal' or not track.get('releases'):
            continue
        normalized = {**track, 'releases': sorted(canonical_release(release) for release in track['releases'])}
        snapshots.append(digest(json.dumps(normalized, sort_keys=True).encode('utf-8')))
    return tuple(sorted(snapshots))


def verify_other_tracks(token: str, edit_url: str, expected: tuple | None, stage: str) -> None:
    actual = other_track_snapshot(token, edit_url)
    if expected is None:
        if actual:
            raise SystemExit('Google Play found a release outside the Internal track')
    elif actual != expected:
        raise SystemExit(f'Google Play releases outside Internal changed {stage}')
    else:
        print(f'Confirmed {len(expected)} non-Internal release-bearing track(s) unchanged {stage}.')


def verify_internal_bundle(token: str, edit_url: str, version_code: str, sha256: str) -> None:
    bundles = play_api.request_json('GET', edit_url + '/bundles', token=token).get('bundles', [])
    matches = [entry for entry in bundles if str(entry.get('versionCode')) == version_code]
    verify_play_bundle(matches[0] if len(matches) == 1 else {}, version_code, sha256)


def verify_listing_text(token: str, edit_url: str, listings: dict) -> None:
    for language, expected in listings.items():
        listing = play_api.request_json('GET', edit_url + f'/listings/{language}', token=token)
        if any(listing.get(key) != value for key, value in expected.items()):
            raise SystemExit(f'Google Play listing text differs from the approved {language} listing')


def listing_text_sha256(listings: dict) -> str:
    return digest(json.dumps(listings, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))


def plan_description_update(token: str, edit_url: str, approved: dict, previous_listing_sha: str) -> tuple[dict, dict]:
    current = {language: play_api.request_json('GET', f'{edit_url}/listings/{language}', token=token)
               for language in sorted(approved)}
    current_text = {language: {field: current[language].get(field) for field in listing}
                    for language, listing in approved.items()}
    if listing_text_sha256(current_text) != previous_listing_sha:
        raise SystemExit('Google Play listing text does not match the approved predecessor SHA-256')
    patches = {}
    expected = {}
    for language, listing in approved.items():
        before = current[language]
        if before.get('title') != listing['title']:
            raise SystemExit(f'Verified Internal description update requires an unchanged title for {language}')
        patch = {field: listing[field] for field in ('shortDescription', 'fullDescription')
                 if before.get(field) != listing[field]}
        if patch:
            patches[language] = patch
        expected[language] = {**before, **patch, 'video': before.get('video')}
    print(f'Verified preceding Internal listing text SHA-256 {previous_listing_sha} for {len(expected)} locale(s).')
    return expected, patches


def verify_internal_release_notes(release: dict, notes: list, status: str) -> None:
    expected_notes = {note['language']: note['text'] for note in notes}
    read_notes = {note['language']: note['text'] for note in release.get('releaseNotes', [])}
    if read_notes != expected_notes:
        raise SystemExit(f'Google Play {status} release notes differ from the approved notes')


def verify_committed_internal_release(token: str, base: str, version_code: str, sha256: str, listings: dict, notes: list,
                                      status: str, metadata_root='', details=None, other_tracks: tuple | None = None,
                                      listing_sha: str = '') -> None:
    read_edit = play_api.request_json('POST', base + '/edits', token=token)
    read_url = base + '/edits/' + play_api.quote(read_edit['id'])
    try:
        release = internal_release(token, read_url, version_code, (status,))
        verify_other_tracks(token, read_url, other_tracks, 'during readback')
        verify_internal_release_notes(release, notes, status)
        verify_internal_bundle(token, read_url, version_code, sha256)
        verify_listing_text(token, read_url, listings)
        if metadata_root:
            verify_listing_assets(token, read_url, metadata_root, details)
    finally:
        play_api.request_json('DELETE', read_url, token=token)
    if listing_sha:
        print(f'Verified committed Internal listing text SHA-256 {listing_sha} for {len(listings)} locale(s).')
    print(f'Verified committed Internal {status}: versionCode {version_code}, AAB SHA-256 {sha256}, '
          f'{len(notes)} release note locale(s), {len(listings)} listing locale(s).')


def approved_predecessor(environ, track, status, verify_draft) -> tuple | None:
    update_mode = environ.get('PLAY_VERIFY_INTERNAL_UPDATE', 'false')
    if update_mode not in ('true', 'false'):
        raise SystemExit('Invalid verified Internal update mode')
    previous_version = environ.get('PLAY_PREVIOUS_INTERNAL_VERSION_CODE', '')
    previous_sha = environ.get('PLAY_PREVIOUS_INTERNAL_AAB_SHA256', '')
    if update_mode == 'false':
        if previous_version or previous_sha:
            raise SystemExit('A previous AAB identity requires verified Internal update mode')
        return None
    new_version = environ.get('PLAY_VERSION_CODE', '')
    candidate_sha = environ.get('EXPECTED_AAB_SHA256', '')
    if (verify_draft or track != 'internal' or status != 'completed'
            or not re.fullmatch('[1-9][0-9]{0,9}', previous_version)
            or not re.fullmatch('[1-9][0-9]{0,9}', new_version)
            or int(new_version) <= int(previous_version)
            or not re.fullmatch('[a-f0-9]{64}', previous_sha)
            or not re.fullmatch('[a-f0-9]{64}', candidate_sha)):
        raise SystemExit('Verified Internal update requires completed status and approved previous and newer AAB identities')
    return previous_version, previous_sha


def approved_listing_sha256(environ, predecessor) -> str:
    mode = environ.get('PLAY_UPDATE_INTERNAL_DESCRIPTIONS', 'false')
    approved = environ.get('PLAY_PREVIOUS_INTERNAL_LISTING_SHA256', '')
    if mode == 'true' and predecessor and re.fullmatch('[a-f0-9]{64}', approved):
        return approved
    if mode == 'false' and not approved:
        return ''
    raise SystemExit('Internal description updates require verified Internal mode and the approved predecessor listing SHA-256')


def update_listings(metadata_root: str, notes: list) -> dict:
    root = pathlib.Path(metadata_root) / 'listings'
    if not metadata_root or not root.is_dir():
        raise SystemExit('Verified Internal update requires approved store listings')
    locales = {path.name: path for path in root.iterdir() if path.is_dir()}
    if set(locales) != {note['language'] for note in notes}:
        raise SystemExit('Verified Internal update requires release notes for each approved listing locale')
    listings = {}
    for language, directory in locales.items():
        listing = listing_text(directory)
        if not listing or 'phoneScreenshots' not in dict(listing_image_sets(directory)):
            raise SystemExit(f'Verified Internal update requires listing text and phone screenshots for {language}')
        listings[play_api.quote(language)] = listing
    return listings


def main(argv, environ=os.environ) -> None:
    service_json, aab_path, package_name, track, status, rollout_fraction, notes_path = argv
    bundle = pathlib.Path(aab_path).read_bytes()
    verify_bundle(bundle, package_name, environ)
    notes = load_release_notes(notes_path)
    verify_draft = environ.get('PLAY_VERIFY_INTERNAL_DRAFT') == 'true'
    verify_listing = environ.get('PLAY_VERIFY_INITIAL_LISTING') == 'true'
    metadata_root = environ.get('PLAY_METADATA_ROOT', '')
    if verify_draft and (track != 'internal' or status != 'draft' or not environ.get('PLAY_VERSION_CODE')):
        raise SystemExit('Internal draft verification requires the internal track, draft status and approved version code')
    if verify_listing and (not verify_draft or not metadata_root or not (pathlib.Path(metadata_root) / 'listings').is_dir()):
        raise SystemExit('Verified initial listing requires Internal draft mode and store listing files')
    predecessor = approved_predecessor(environ, track, status, verify_draft)
    previous_listing_sha = approved_listing_sha256(environ, predecessor)
    bundle_only_mode = environ.get('PLAY_VERIFY_INTERNAL_BUNDLE_ONLY', 'false')
    if bundle_only_mode not in ('true', 'false'):
        raise SystemExit('Invalid verified Internal bundle-only mode')
    verify_bundle_only = bundle_only_mode == 'true'
    approved_version = environ.get('PLAY_VERSION_CODE', '')
    if verify_bundle_only and (track != 'internal' or status != 'completed' or rollout_fraction.strip()
                               or verify_draft or verify_listing or predecessor or metadata_root
                               or not re.fullmatch(r'[1-9][0-9]{0,9}', approved_version)
                               or not re.fullmatch(SHA256, environ.get('EXPECTED_AAB_SHA256', ''))):
        raise SystemExit('Verified Internal bundle-only upload requires completed status and an approved bundle identity without listing metadata')
    expected_listings = update_listings(metadata_root, notes) if predecessor else {}
    if previous_listing_sha and set(expected_listings) != {'en-US', 'zh-TW'}:
        raise SystemExit('Internal description updates require the en-US and zh-TW listings')
    listing_sha = listing_text_sha256(expected_listings) if previous_listing_sha else ''
    guarded = verify_draft or verify_bundle_only or predecessor is not None
    token = play_api.access_token(play_api.load_service(service_json))
    base = play_api.app_url(package_name)
    edit_id = play_api.quote(play_api.request_json('POST', base + '/edits', token=token)['id'])
    print(f'Created Google Play edit: {edit_id}')
    edit_url = base + f'/edits/{edit_id}'
    track_url = edit_url + f'/tracks/{play_api.quote(track)}'
    other_tracks = None
    description_patches = {}
    listings = {}
    details = {}
    try:
        sha256 = digest(bundle) if guarded else ''
        reuse_bundle = verify_draft and has_existing_bundle(token, edit_url, environ['PLAY_VERSION_CODE'], sha256)
        if verify_bundle_only:
            other_tracks = other_track_snapshot(token, edit_url)
        if predecessor:
            previous_version, previous_sha = predecessor
            internal_release(token, edit_url, previous_version, ('draft', 'completed'))
            other_tracks = other_track_snapshot(token, edit_url)
            verify_internal_bundle(token, edit_url, previous_version, previous_sha)
            details = listing_details(metadata_root)
            if previous_listing_sha:
                expected_listings, description_patches = plan_description_update(token, edit_url, expected_listings,
                                                                                previous_listing_sha)
            else:
                verify_listing_text(token, edit_url, expected_listings)
            verify_listing_assets(token, edit_url, metadata_root, details, before_screenshot_update=True)
        draft_plan = plan_draft_listings(token, edit_url, metadata_root) if verify_draft else None
        if reuse_bundle:
            version_code = environ['PLAY_VERSION_CODE']
            print(f'Reusing approved Google Play bundle versionCode: {version_code}')
        else:
            uploaded = play_api.request_json('POST', play_api.upload_url(package_name) + f'/edits/{edit_id}/bundles?uploadType=media',
                                             token=token, data=bundle, content_type='application/octet-stream')
            version_code = str(uploaded['versionCode'])
            print(f'Uploaded bundle versionCode: {version_code}')
            if guarded:
                verify_play_bundle(uploaded, environ['PLAY_VERSION_CODE'], sha256)
        for language, patch in sorted(description_patches.items()):
            play_api.request_json('PATCH', f'{edit_url}/listings/{language}', token=token, data=patch)
            print(f'Updated Google Play descriptions for {language} ({", ".join(patch)}).')
        if not verify_bundle_only:
            listings = sync_listing_metadata(token, package_name, edit_id, metadata_root, draft_plan=draft_plan,
                                             update_phone_screenshots=predecessor is not None)
            if not predecessor:
                details = sync_app_details(token, package_name, edit_id, metadata_root) if not verify_draft or verify_listing else {}
        if verify_listing or predecessor:
            verify_listing_assets(token, edit_url, metadata_root, details)
        if predecessor:
            verify_listing_text(token, edit_url, expected_listings)
        release = track_release(version_code, status, rollout_fraction, notes)
        play_api.request_json('PUT', track_url, token=token, data={'track': track, 'releases': [release]})
        if guarded:
            play_api.request_json('POST', edit_url + ':validate', token=token)
        if verify_bundle_only:
            verified_release = internal_release(token, edit_url, approved_version, ('completed',))
            verify_internal_release_notes(verified_release, notes, status)
        if predecessor or verify_bundle_only:
            verify_other_tracks(token, edit_url, other_tracks, 'before commit')
    except (Exception, SystemExit):
        if guarded:
            play_api.discard_edit(token, edit_url, 'Play upload')
        raise
    try:
        if verify_bundle_only:
            play_api.commit_edit(token, edit_url, play_api.SUBMIT_QUERY, 'Verified Internal bundle-only upload')
        else:
            query = play_api.SUBMIT_QUERY if guarded else ''
            play_api.request_json('POST', edit_url + ':commit' + query, token=token)
    except (Exception, SystemExit):
        if predecessor or verify_bundle_only:
            play_api.discard_edit(token, edit_url, 'Play upload')
        raise
    print(f'Committed Google Play {track} release as {status}.')
    if guarded:
        verify_committed_internal_release(token, base, version_code, sha256, expected_listings if predecessor else listings,
                                          notes, status, metadata_root if verify_listing or predecessor else '',
                                          details, other_tracks, listing_sha)


if __name__ == '__main__':
    main(sys.argv[1:])
