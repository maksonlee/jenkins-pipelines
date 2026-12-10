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
  PLAY_VERIFY_INITIAL_LISTING  Verify initial-draft listing details and image hashes before and after commit.

One edit uploads the bundle, syncs listing text, graphics and app details, sets the track release and is
committed. Flutter, native Android and veil-android releases all upload through this tool.
"""

import hashlib
import json
import os
import pathlib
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
LISTING_LIMITS = (('title', 50), ('short description', 80), ('full description', 4000))
DRAFT_COMMIT_QUERY = 'changesInReviewBehavior=ERROR_IF_IN_REVIEW'


def verify_bundle(bundle: bytes, package_name: str, environ=os.environ, source_commit=None) -> None:
    sha256 = hashlib.sha256(bundle).hexdigest()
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


def sync_listing_metadata(token: str, package_name: str, edit_id: str, metadata_root: str, draft_plan=None) -> dict:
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
            play_api.request_json(method, listings_url + f'/{language}', token=token, data=listing)
            updated[language] = listing
            print(f'Updated Play listing text for {language_dir.name}.')

        for image_type, images in listing_image_sets(language_dir):
            path = f'/edits/{edit_id}/listings/{language}/{play_api.quote(image_type)}'
            if draft_plan is not None:
                if play_api.request_json('GET', base + path, token=token).get('images'):
                    print(f'Kept existing Play {image_type} image(s) for {language_dir.name}.')
                    continue
            else:
                play_api.request_json('DELETE', base + path, token=token)
            for image in images:
                play_api.request_json('POST', upload_base + path + '?uploadType=media', token=token,
                                      data=image.read_bytes(), content_type=content_type_for_image(image))
                image_count += 1
            print(f'Uploaded {len(images)} Play {image_type} image(s) for {language_dir.name}.')
    print(f'Play listing metadata sync complete: {len(updated)} language(s), {image_count} image(s).')
    return updated


def sync_app_details(token: str, package_name: str, edit_id: str, metadata_root: str) -> dict:
    """Send the contact details and default language kept beside the listings, when the project keeps any."""
    if not metadata_root:
        return {}
    details = {}
    for name, field in DETAIL_FILES:
        path = pathlib.Path(metadata_root) / name
        if path.is_file():
            details[field] = read_required_text(path)
    if not details:
        return {}
    play_api.request_json('PATCH', play_api.app_url(package_name) + f'/edits/{edit_id}/details', token=token, data=details)
    print(f'Updated Play app details: {", ".join(sorted(details))}.')
    return details


def verify_listing_assets(token: str, edit_url: str, metadata_root: str, details: dict) -> None:
    if details:
        current = play_api.request_json('GET', edit_url + '/details', token=token)
        if any(current.get(key) != value for key, value in details.items()):
            raise SystemExit('Google Play app details differ from the approved listing')
    for locale in sorted((pathlib.Path(metadata_root) / 'listings').iterdir()):
        if not locale.is_dir():
            continue
        for image_type, images in listing_image_sets(locale):
            url = edit_url + f'/listings/{play_api.quote(locale.name)}/{play_api.quote(image_type)}'
            uploaded = play_api.request_json('GET', url, token=token).get('images', [])
            actual = [play_api.sha256_hex(image.get('sha256', '')) for image in uploaded]
            expected = [hashlib.sha256(image.read_bytes()).hexdigest() for image in images]
            if actual != expected:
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


def verify_committed_draft(token: str, base: str, version_code: str, sha256: str, listings: dict, notes: list,
                           metadata_root='', details=None) -> None:
    read_edit = play_api.request_json('POST', base + '/edits', token=token)
    read_url = base + '/edits/' + play_api.quote(read_edit['id'])
    try:
        releases = play_api.request_json('GET', read_url + '/tracks/internal', token=token).get('releases', [])
        if (len(releases) != 1 or releases[0].get('status') != 'draft'
                or list(map(str, releases[0].get('versionCodes', []))) != [version_code]):
            raise SystemExit('Google Play readback did not show the expected version as the sole Internal draft')
        tracks = play_api.request_json('GET', read_url + '/tracks', token=token).get('tracks', [])
        if any(track.get('track') != 'internal' and track.get('releases') for track in tracks):
            raise SystemExit('Google Play readback found a release outside the Internal track')
        expected_notes = {note['language']: note['text'] for note in notes}
        read_notes = {note['language']: note['text'] for note in releases[0].get('releaseNotes', [])}
        if read_notes != expected_notes:
            raise SystemExit('Google Play draft release notes differ from the approved notes')
        bundles = play_api.request_json('GET', read_url + '/bundles', token=token).get('bundles', [])
        bundle = next((entry for entry in bundles if str(entry.get('versionCode')) == version_code), {})
        verify_play_bundle(bundle, version_code, sha256)
        for language, expected in listings.items():
            listing = play_api.request_json('GET', read_url + f'/listings/{language}', token=token)
            if any(listing.get(key) != value for key, value in expected.items()):
                raise SystemExit(f'Google Play listing text differs from the approved {language} listing')
        if metadata_root:
            verify_listing_assets(token, read_url, metadata_root, details)
    finally:
        play_api.request_json('DELETE', read_url, token=token)
    print(f'Verified committed Internal draft: versionCode {version_code}, AAB SHA-256 {sha256}, '
          f'{len(expected_notes)} release note locale(s), {len(listings)} listing locale(s).')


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
    token = play_api.access_token(play_api.load_service(service_json))
    base = play_api.app_url(package_name)
    edit_id = play_api.quote(play_api.request_json('POST', base + '/edits', token=token)['id'])
    print(f'Created Google Play edit: {edit_id}')
    edit_url = base + f'/edits/{edit_id}'
    track_url = edit_url + f'/tracks/{play_api.quote(track)}'
    try:
        sha256 = hashlib.sha256(bundle).hexdigest() if verify_draft else ''
        reuse_bundle = verify_draft and has_existing_bundle(token, edit_url, environ['PLAY_VERSION_CODE'], sha256)
        draft_plan = plan_draft_listings(token, edit_url, metadata_root) if verify_draft else None
        if reuse_bundle:
            version_code = environ['PLAY_VERSION_CODE']
            print(f'Reusing approved Google Play bundle versionCode: {version_code}')
        else:
            uploaded = play_api.request_json('POST', play_api.upload_url(package_name) + f'/edits/{edit_id}/bundles?uploadType=media',
                                             token=token, data=bundle, content_type='application/octet-stream')
            version_code = str(uploaded['versionCode'])
            print(f'Uploaded bundle versionCode: {version_code}')
            if verify_draft:
                verify_play_bundle(uploaded, environ['PLAY_VERSION_CODE'], sha256)
        listings = sync_listing_metadata(token, package_name, edit_id, metadata_root, draft_plan=draft_plan)
        details = sync_app_details(token, package_name, edit_id, metadata_root) if not verify_draft or verify_listing else {}
        if verify_listing:
            verify_listing_assets(token, edit_url, metadata_root, details)
        release = track_release(version_code, status, rollout_fraction, notes)
        play_api.request_json('PUT', track_url, token=token, data={'track': track, 'releases': [release]})
        if verify_draft:
            play_api.request_json('POST', edit_url + ':validate', token=token)
    except (Exception, SystemExit):
        if verify_draft:
            try:
                play_api.request_json('DELETE', edit_url, token=token)
            except (Exception, SystemExit) as cleanup_error:
                print(f'Unable to discard the temporary upload edit: {cleanup_error}', file=sys.stderr)
        raise
    commit_url = edit_url + ':commit'
    if verify_draft:
        # changesNotSentForReview applies to rejected apps. Play rejects it on an initial draft.
        commit_url += '?' + DRAFT_COMMIT_QUERY
    play_api.request_json('POST', commit_url, token=token)
    print(f'Committed Google Play {track} release as {status}.')
    if verify_draft:
        verify_committed_draft(token, base, version_code, sha256, listings, notes,
                               metadata_root if verify_listing else '', details)


if __name__ == '__main__':
    main(sys.argv[1:])
