"""Update app support and graphics for an already verified Internal draft."""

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


def verify_draft(token: str, edit_url: str, version: str, sha256: str) -> dict:
    tracks = sorted(play_api.request_json('GET', edit_url + '/tracks', token=token).get('tracks', []),
                    key=lambda track: track['track'])
    internal = play_api.request_json('GET', edit_url + '/tracks/internal', token=token)
    direct_releases = internal.get('releases', [])
    listed_releases = [release for track in tracks if track['track'] == 'internal'
                       for release in track.get('releases', [])]
    print(f'Play Internal release summary: list={release_summary(listed_releases)}, '
          f'detail={release_summary(direct_releases)}, requested versionCode={version}.')
    if any(track['track'] != 'internal' and track.get('releases') for track in tracks):
        raise SystemExit('A Play release exists outside the Internal track')
    if internal.get('track', 'internal') != 'internal' or release_summary(direct_releases) != [('draft', [version])]:
        raise SystemExit('The existing Internal release does not match the approved draft version')
    if listed_releases and (len(listed_releases) != 1 or listed_releases[0].get('status') not in (None, 'draft')
                            or list(map(str, listed_releases[0].get('versionCodes', []))) not in ([], [version])):
        raise SystemExit('The Play track list conflicts with the verified Internal draft')
    bundles = play_api.request_json('GET', edit_url + '/bundles', token=token).get('bundles', [])
    if len(bundles) != 1:
        raise SystemExit('Expected exactly one existing App Bundle')
    verify_play_bundle(bundles[0], version, sha256)
    apks = play_api.request_json('GET', edit_url + '/apks', token=token).get('apks', [])
    if apks:
        raise SystemExit('An APK exists outside the approved App Bundle')
    return {'tracks': tracks, 'internal': internal, 'bundles': bundles}


def release_summary(releases: list) -> list:
    statuses = {'draft', 'inProgress', 'halted', 'completed'}
    return [(row['status'] if row.get('status') in statuses else '(missing or unrecognized)',
             [value if re.fullmatch(r'[0-9]+', value) else '(invalid)' for value in map(str, row.get('versionCodes', []))])
            for row in releases]


def listing_state(token: str, edit_url: str, approved: dict) -> dict:
    details = play_api.request_json('GET', edit_url + '/details', token=token)
    listings = play_api.request_json('GET', edit_url + '/listings', token=token).get('listings', [])
    images = {}
    for locale, image_types in approved['images'].items():
        images[locale] = {}
        for image_type in (*image_types, 'icon'):
            path = f'/listings/{locale}/{image_type}'
            rows = play_api.request_json('GET', edit_url + path, token=token).get('images', [])
            images[locale][image_type] = [image_digest(row.get('sha256', '')) for row in rows]
    return {'details': details, 'listings': {row['language']: row for row in listings}, 'images': images}


def update_listing(token: str, edit_url: str, upload_edit_url: str, existing: dict, approved: dict,
                   root: pathlib.Path) -> dict:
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
    if any(locale not in expected_listings for locale in approved['listings']):
        raise SystemExit('Expected both approved Play listing locales to already exist')
    details_patch = {key: value for key, value in expected_details.items()
                     if existing['details'].get(key) != value}
    if details_patch:
        play_api.request_json('PATCH', edit_url + '/details', token=token, data=details_patch)

    for locale, listing in approved['listings'].items():
        current = expected_listings[locale]
        if any(current.get(field) != listing[field] for field in ('title', 'shortDescription')):
            raise SystemExit(f'The existing {locale} title or short description differs from the approved listing')
        description = listing['fullDescription']
        if current.get('fullDescription') != description:
            patch = {'fullDescription': description}
            play_api.request_json('PATCH', edit_url + f'/listings/{locale}', token=token, data=patch)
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


def run(service_path: str, package: str, version: str, sha256: str, root: pathlib.Path, approved_digest: str) -> None:
    prepared = plan_bytes(root)
    if digest(prepared) != approved_digest:
        raise SystemExit('Play listing files differ from the approved plan')
    approved = json.loads(prepared)
    token = play_api.access_token(play_api.load_service(service_path))
    base = play_api.app_url(package)
    edit_id = play_api.quote(play_api.request_json('POST', base + '/edits', token=token)['id'])
    edit_url = base + f'/edits/{edit_id}'
    committed = False
    try:
        baseline = verify_draft(token, edit_url, version, sha256)
        existing = listing_state(token, edit_url, approved)
        target = update_listing(token, edit_url, play_api.upload_url(package) + f'/edits/{edit_id}',
                                existing, approved, root)
        if listing_state(token, edit_url, approved) != target:
            raise SystemExit('Listing edit does not match the approved data')
        if target != existing:
            play_api.request_json('POST', edit_url + ':validate', token=token)
            play_api.request_json('POST', edit_url + ':commit' + COMMIT_QUERY, token=token)
            committed = True
    finally:
        if not committed:
            try:
                play_api.request_json('DELETE', edit_url, token=token)
            except (SystemExit, OSError) as error:
                print(f'Unable to discard the temporary listing edit: {error}', file=sys.stderr)

    edit = play_api.request_json('POST', base + '/edits', token=token)
    read_url = base + '/edits/' + play_api.quote(edit['id'])
    try:
        if verify_draft(token, read_url, version, sha256) != baseline:
            raise SystemExit('Play tracks, release notes or bundle changed during listing update')
        if listing_state(token, read_url, approved) != target:
            raise SystemExit('Google Play readback differs from the verified listing edit')
    finally:
        play_api.request_json('DELETE', read_url, token=token)
    print(f'Play verified {package} Internal draft versionCode {version}, AAB SHA-256 {sha256}.')
    print(f'Play verified both listings, support contact, existing icons and all approved image digests. '
          f'Listing plan SHA-256 {approved_digest}.')


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == 'plan':
        sys.stdout.buffer.write(plan_bytes(pathlib.Path(sys.argv[2])))
    elif len(sys.argv) == 8 and sys.argv[1] == 'apply':
        _, _, service_path, package, version, sha256, metadata_root, approved_digest = sys.argv
        run(service_path, package, version, sha256, pathlib.Path(metadata_root), approved_digest)
    else:
        raise SystemExit('Use plan METADATA_ROOT or apply SERVICE_JSON PACKAGE VERSION SHA256 METADATA_ROOT PLAN_SHA256')
