"""Validate or update app support and graphics for a verified Internal release."""

import base64
import binascii
import hashlib
import json
import pathlib
import re
import struct
import sys

import play_api
from play_upload import listing_text, read_required_text, verify_play_bundle


LOCALES = ('en-US', 'zh-TW')
IMAGE_TYPES = {'feature-graphic': 'featureGraphic', 'phone-screenshots': 'phoneScreenshots'}
COMMIT_QUERY = '?changesInReviewBehavior=ERROR_IF_IN_REVIEW'


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def image_digest(value: str) -> str:
    if re.fullmatch(r'[0-9a-fA-F]{64}', value):
        return value.lower()
    try:
        decoded = base64.b64decode(value + '=' * (-len(value) % 4), altchars=b'-_', validate=True)
    except (ValueError, binascii.Error):
        decoded = b''
    if len(decoded) != 32:
        raise SystemExit('Google Play returned a malformed image SHA-256')
    return decoded.hex()


def png_asset(path: pathlib.Path, root: pathlib.Path, image_type: str) -> dict:
    data = path.read_bytes()
    if len(data) < 29 or data[:16] != b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR':
        raise SystemExit(f'Expected a PNG image: {path.name}')
    width, height, depth, color = struct.unpack('>IIBB', data[16:26])
    if depth != 8 or color != 2:
        raise SystemExit(f'Use an 8-bit-per-channel RGB PNG without alpha: {path.name}')
    if image_type == 'featureGraphic' and (width, height) != (1024, 500):
        raise SystemExit(f'Feature graphic must be 1024 by 500 pixels: {path.name}')
    if image_type == 'phoneScreenshots' and not (320 <= min(width, height) <= max(width, height) <= 3840
                                                and max(width, height) <= 2 * min(width, height)):
        raise SystemExit(f'Phone screenshot dimensions are outside Google Play limits: {path.name}')
    return {'file': path.relative_to(root).as_posix(), 'sha256': digest(data), 'dimensions': [width, height]}


def plan(root: pathlib.Path) -> dict:
    email = read_required_text(root / 'contact-email.txt')
    if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', email):
        raise SystemExit('A public support email is required in contact-email.txt')
    details = {'contactEmail': email}
    website = root / 'contact-website.txt'
    if website.is_file():
        url = read_required_text(website)
        if not re.fullmatch(r'https://[^\s/]+(?:/[^\s]*)?', url):
            raise SystemExit('The support website in contact-website.txt must be an HTTPS URL')
        details['contactWebsite'] = url
    listings = {}
    images = {}
    for locale in LOCALES:
        directory = root / 'listings' / locale
        listing = listing_text(directory)
        if not listing or len(listing['title']) > 30:
            raise SystemExit(f'Complete listing text with a title of at most 30 characters is required for {locale}')
        listings[locale] = listing
        images[locale] = {}
        for local_name, image_type in IMAGE_TYPES.items():
            image_dir = directory / 'graphics' / local_name
            paths = sorted(image_dir.glob('*.png'))
            if (image_type == 'featureGraphic' and len(paths) != 1
                    or image_type == 'phoneScreenshots' and not 2 <= len(paths) <= 8):
                raise SystemExit(f'Expected one feature graphic and 2 to 8 phone screenshots for {locale}')
            assets = [png_asset(path, root, image_type) for path in paths]
            if len({asset['sha256'] for asset in assets}) != len(assets):
                raise SystemExit(f'Duplicate {image_type} for {locale}')
            images[locale][image_type] = assets
    return {'details': details, 'listings': listings, 'images': images}


def plan_bytes(root: pathlib.Path) -> bytes:
    return (json.dumps(plan(root), ensure_ascii=False, sort_keys=True, indent=2) + '\n').encode('utf-8')


def verify_release(token: str, edit_url: str, version: str, sha256: str, status: str, only_internal_draft: bool) -> dict:
    tracks = sorted(play_api.request_json('GET', edit_url + '/tracks', token=token).get('tracks', []),
                    key=lambda track: track['track'])
    internal = play_api.request_json('GET', edit_url + '/tracks/internal', token=token)
    direct_releases = internal.get('releases', [])
    listed_releases = [release for track in tracks if track['track'] == 'internal'
                       for release in track.get('releases', [])]
    print(f'Play Internal release summary: list={release_summary(listed_releases)}, '
          f'detail={release_summary(direct_releases)}, requested {status} versionCode={version}.')
    other_tracks = [track for track in tracks if track['track'] != 'internal' and track.get('releases')]
    if other_tracks:
        if only_internal_draft:
            raise SystemExit('A Play release exists outside the Internal track')
        for track in other_tracks:
            track_name = track['track'] if track['track'] in {'alpha', 'beta', 'production'} else 'custom'
            print(f'Play other release summary: track={track_name}, releases={release_summary(track["releases"])}.')
    if internal.get('track', 'internal') != 'internal' or release_summary(direct_releases) != [(status, [version])]:
        raise SystemExit('The existing Internal release does not match the approved status and version')
    if listed_releases and (len(listed_releases) != 1 or listed_releases[0].get('status') not in (None, status)
                            or list(map(str, listed_releases[0].get('versionCodes', []))) not in ([], [version])):
        raise SystemExit('The Play track list conflicts with the verified Internal release')
    bundles = play_api.request_json('GET', edit_url + '/bundles', token=token).get('bundles', [])
    if only_internal_draft and len(bundles) != 1:
        raise SystemExit('Expected exactly one existing App Bundle')
    expected_bundles = [bundle for bundle in bundles if str(bundle.get('versionCode')) == version]
    if len(expected_bundles) != 1:
        raise SystemExit('Expected exactly one App Bundle for the approved Internal version')
    verify_play_bundle(expected_bundles[0], version, sha256)
    apks = play_api.request_json('GET', edit_url + '/apks', token=token).get('apks', [])
    if apks and only_internal_draft:
        raise SystemExit('An APK exists outside the approved App Bundle')
    return {'tracks': tracks, 'internal': internal,
            'bundles': sorted(bundles, key=lambda bundle: str(bundle['versionCode'])),
            'apks': sorted(apks, key=lambda apk: str(apk['versionCode']))}


def release_summary(releases: list) -> list:
    statuses = {'draft', 'inProgress', 'halted', 'completed'}
    return [(row['status'] if row.get('status') in statuses else '(missing or unrecognized)',
             [value if re.fullmatch(r'[0-9]+', value) else '(invalid)' for value in map(str, row.get('versionCodes', []))])
            for row in releases]


def listing_state(token: str, edit_url: str, approved: dict) -> dict:
    details = play_api.request_json('GET', edit_url + '/details', token=token)
    rows = play_api.request_json('GET', edit_url + '/listings', token=token).get('listings', [])
    listings = {row['language']: row for row in rows}
    images = {}
    for locale, image_types in approved['images'].items():
        images[locale] = {}
        for image_type in (*image_types, 'icon'):
            path = f'/listings/{locale}/{image_type}'
            rows = (play_api.request_json('GET', edit_url + path, token=token).get('images', [])
                    if locale in listings else [])
            images[locale][image_type] = [image_digest(row.get('sha256', '')) for row in rows]
    return {'details': details, 'listings': listings, 'images': images}


def report_listing(state: dict, approved: dict, label: str) -> None:
    details = state['details']
    default = details.get('defaultLanguage')
    print(f'Play {label} default listing language: {default if default in LOCALES else "other or unset"}.')
    for field, expected in approved['details'].items():
        current = details.get(field)
        summary = 'matches plan' if current == expected else ('different' if current else 'missing')
        print(f'Play {label} {field}: {summary}.')
    for locale, listing in approved['listings'].items():
        current = state['listings'].get(locale, {})
        text_fields = ', '.join(
            f'{key}={"matches plan" if current.get(key) == value else ("different" if current.get(key) else "missing")}'
            for key, value in listing.items() if key != 'language')
        approved_links = re.findall(r'^https://[^\s]+$', listing['fullDescription'], re.MULTILINE)
        link_state = 'not in plan'
        if approved_links:
            current_description = current.get('fullDescription', '')
            link_state = 'present' if all(link in current_description for link in approved_links) else 'missing'
        images = ', '.join(f'{kind}={len(rows)}' for kind, rows in state['images'][locale].items())
        print(f'Play {label} {locale}: {text_fields}; approved description links={link_state}; {images}.')


def report_lifecycle(token: str, base: str, track: str, version: str) -> None:
    track_label = track if track in {'internal', 'alpha', 'beta', 'production'} else 'custom'
    try:
        response = play_api.request_json('GET', base + f'/tracks/{play_api.quote(track)}/releases', token=token)
    except (OSError, SystemExit):
        print(f'Play {track_label} release lifecycle is unavailable from the releases endpoint.')
        return
    lifecycle_states = {
        'RELEASE_LIFECYCLE_STATE_DRAFT', 'RELEASE_LIFECYCLE_STATE_NOT_SENT_FOR_REVIEW',
        'RELEASE_LIFECYCLE_STATE_IN_REVIEW', 'RELEASE_LIFECYCLE_STATE_APPROVED_NOT_PUBLISHED',
        'RELEASE_LIFECYCLE_STATE_NOT_APPROVED', 'RELEASE_LIFECYCLE_STATE_PUBLISHED',
    }
    states = {row.get('releaseLifecycleState') for row in response.get('releases', [])
              if any(str(artifact.get('versionCode')) == version for artifact in row.get('activeArtifacts', []))}
    print(f'Play {track_label} versionCode {version} lifecycle: {", ".join(sorted(states & lifecycle_states)) or "unavailable"}.')


def update_listing(token: str, edit_url: str, upload_edit_url: str, existing: dict, approved: dict,
                   root: pathlib.Path, validate_only: bool) -> dict:
    expected_details = dict(existing['details'])
    for field, value in approved['details'].items():
        if expected_details.get(field) and expected_details[field] != value:
            if field == 'contactWebsite':
                print('Kept existing Play contactWebsite.')
                continue
            raise SystemExit(f'Existing Play {field} differs from the approved contact; preserving it')
        expected_details[field] = value
    expected_images = {}
    for locale, image_types in existing['images'].items():
        expected_images[locale] = dict(image_types)
        for image_type, assets in approved['images'][locale].items():
            hashes = [asset['sha256'] for asset in assets]
            if image_types[image_type] != hashes[:len(image_types[image_type])]:
                raise SystemExit(f'Existing Play {image_type} for {locale} differs; preserving it')
            expected_images[locale][image_type] = hashes

    expected_listings = dict(existing['listings'])
    if not validate_only and any(locale not in expected_listings for locale in approved['listings']):
        raise SystemExit('Expected both approved Play listing locales to already exist')
    for locale, listing in approved['listings'].items():
        current = expected_listings.get(locale, {})
        for field in ('title', 'shortDescription'):
            if current.get(field) != listing[field] and (not validate_only or current.get(field)):
                raise SystemExit(f'The existing {locale} title or short description differs from the approved listing')
    details_patch = {key: value for key, value in expected_details.items()
                     if existing['details'].get(key) != value}
    if details_patch:
        play_api.request_json('PATCH', edit_url + '/details', token=token, data=details_patch)

    for locale, listing in approved['listings'].items():
        locale_url = edit_url + f'/listings/{locale}'
        if locale not in expected_listings:
            expected_listings[locale] = {'language': locale, **listing}
            play_api.request_json('PUT', locale_url, token=token, data=expected_listings[locale])
        else:
            current = expected_listings[locale]
            patch = {field: value for field, value in listing.items() if current.get(field) != value}
            if patch:
                play_api.request_json('PATCH', locale_url, token=token, data=patch)
                expected_listings[locale] = {**current, **patch}

        for image_type, assets in approved['images'][locale].items():
            count = len(existing['images'][locale][image_type])
            for asset in assets[count:]:
                data = (root / asset['file']).read_bytes()
                if digest(data) != asset['sha256']:
                    raise SystemExit(f'Image changed after approval: {asset["file"]}')
                uploaded = play_api.request_json('POST',
                    upload_edit_url + f'/listings/{locale}/{image_type}?uploadType=media', token=token,
                    data=data, content_type='image/png')
                if image_digest(uploaded.get('image', {}).get('sha256', '')) != asset['sha256']:
                    raise SystemExit(f'Play returned a different SHA-256 for {asset["file"]}')
            print(f'Play {locale} {image_type}: {len(assets)} approved image(s), {len(assets) - count} uploaded.')
    return {'details': expected_details, 'listings': expected_listings, 'images': expected_images}


def run(service_path: str, package: str, version: str, sha256: str, root: pathlib.Path,
        approved_digest: str, status: str = 'draft', operation: str = 'validate') -> None:
    if status not in {'draft', 'completed'} or operation not in {'validate', 'submit'}:
        raise SystemExit('Expected Internal status draft or completed and listing operation validate or submit')
    validate_only = operation == 'validate'
    only_internal_draft = status == 'draft' and not validate_only
    prepared = plan_bytes(root)
    if digest(prepared) != approved_digest:
        raise SystemExit('Play listing files differ from the approved plan')
    approved = json.loads(prepared)
    token = play_api.access_token(play_api.load_service(service_path))
    base = play_api.app_url(package)
    if validate_only:
        report_lifecycle(token, base, 'internal', version)
    edit_id = play_api.quote(play_api.request_json('POST', base + '/edits', token=token)['id'])
    edit_url = base + f'/edits/{edit_id}'
    committed = False
    try:
        existing = listing_state(token, edit_url, approved)
        report_listing(existing, approved, 'before')
        baseline = verify_release(token, edit_url, version, sha256, status, only_internal_draft)
        target = update_listing(token, edit_url, play_api.upload_url(package) + f'/edits/{edit_id}',
                                existing, approved, root, validate_only)
        if listing_state(token, edit_url, approved) != target:
            raise SystemExit('Listing edit does not match the approved data')
        if verify_release(token, edit_url, version, sha256, status, only_internal_draft) != baseline:
            raise SystemExit('Play tracks, release notes or artifacts changed within the listing edit')
        if validate_only or target != existing:
            play_api.request_json('POST', edit_url + ':validate', token=token)
        if not validate_only and target != existing:
            play_api.request_json('POST', edit_url + ':commit' + COMMIT_QUERY, token=token)
            committed = True
            print('Play accepted the listing commit. Changes queued in Play Console are also sent for review.')
        if not validate_only and not committed:
            print('The approved listing already matched Play. No edit was committed.')
        if validate_only:
            report_listing(target, approved, 'validated')
    finally:
        if not committed:
            failed = sys.exc_info()[0] is not None
            try:
                play_api.request_json('DELETE', edit_url, token=token)
                print('Play discarded the temporary listing edit.')
            except (SystemExit, OSError) as error:
                if not failed:
                    raise
                print(f'Unable to discard the temporary listing edit: {error}', file=sys.stderr)

    edit = play_api.request_json('POST', base + '/edits', token=token)
    read_url = base + '/edits/' + play_api.quote(edit['id'])
    try:
        readback = listing_state(token, read_url, approved)
        report_listing(readback, approved, 'readback')
        if readback != (existing if validate_only else target):
            raise SystemExit('Google Play readback differs from the verified listing edit')
        after = verify_release(token, read_url, version, sha256, status, only_internal_draft)
    finally:
        play_api.request_json('DELETE', read_url, token=token)
    if not validate_only:
        report_lifecycle(token, base, 'internal', version)
        active_tracks = {track['track']: track['releases'] for track in after['tracks']
                         if track['track'] != 'internal' and track.get('releases')}
        for track, releases in active_tracks.items():
            versions = {value for _, values in release_summary(releases) for value in values if value.isdecimal()}
            for track_version in sorted(versions):
                report_lifecycle(token, base, track, track_version)
    if after != baseline:
        raise SystemExit('Play tracks, release notes or artifacts changed during listing update')
    print(f'Play verified {package} Internal {status} versionCode {version}, AAB SHA-256 {sha256}.')
    result = ('validated both listings and confirmed the previous committed state in a fresh edit'
              if validate_only else 'verified both committed listings, support contact, icons and image digests')
    print(f'Play {result}. '
          f'Listing plan SHA-256 {approved_digest}.')


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == 'plan':
        sys.stdout.buffer.write(plan_bytes(pathlib.Path(sys.argv[2])))
    elif len(sys.argv) == 10 and sys.argv[1] == 'apply':
        _, _, service_path, package, version, sha256, metadata_root, approved_digest, status, operation = sys.argv
        run(service_path, package, version, sha256, pathlib.Path(metadata_root), approved_digest,
            status=status, operation=operation)
    else:
        raise SystemExit('Use plan METADATA_ROOT or apply SERVICE_JSON PACKAGE VERSION SHA256 METADATA_ROOT PLAN_SHA256 STATUS OPERATION')
