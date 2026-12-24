"""Replace a published app's store listing with the one kept beside its code, in one reviewed edit outside any release.

The layout is the one a release upload reads (play_upload.py). Under METADATA_ROOT, `listings/<language>/` holds one
language: `title.txt`, `short-description.txt` and `full-description.txt` (all three or none) and image sets in
`graphics/<type>/`, taken in file name order. `contact-email.txt`, `contact-phone.txt`, `contact-website.txt` and
`default-language.txt` hold the app details. Whatever the directory does not hold stays as Google Play has it.

`plan METADATA_ROOT` prints the approved plan: the text, the SHA-256 and content type of every image and the details.

`summary PLAN_JSON` prints one line that names the languages, parts and app details of a plan, for the approval.

The layout, text limits, contact formats and plan rules are the ones play_upload.py keeps for every listing tool.

`apply SERVICE_JSON PACKAGE METADATA_ROOT PLAN_SHA256` refuses files that differ from the approved plan. In one edit
it writes the listing text that differs, replaces each image set that differs and patches the app details that
differ. It checks the edit, that no track's releases changed and that every other image set and language stayed as it
was, then commits, sending the changes for review, and reads them back from a fresh edit. An edit that would change
nothing is discarded.
"""

import json
import pathlib
import struct
import sys

import play_api
from play_api import SUBMIT_QUERY, safe_api_error
from play_upload import (DETAIL_FILES, EMAIL, HTTPS_URL, IMAGE_TYPES, PACKAGE, PNG_HEADER, SHA256, approved_plan,
                         canonical_release, digest, inside, listing_image_hashes, listing_rows, listing_text, plan_json,
                         read_required_text, upload_approved_image, write_listing_text)
from release_notes import LANGUAGE


LABEL = 'Play store listing'
IMAGE_TYPE_NAMES = tuple(dict.fromkeys(IMAGE_TYPES.values()))
SINGLE_IMAGE_TYPES = ('icon', 'featureGraphic', 'tvBanner')
FIXED_PNG_SIZES = {'icon': (512, 512), 'featureGraphic': (1024, 500)}
IMAGE_SUFFIXES = ('.png', '.jpg', '.jpeg')


def image_asset(path: pathlib.Path, root: pathlib.Path, image_type: str) -> dict:
    data = path.read_bytes()
    if data[:16] == PNG_HEADER and len(data) >= 24:
        content_type = 'image/png'
        size = struct.unpack('>II', data[16:24])
        if image_type in FIXED_PNG_SIZES and size != FIXED_PNG_SIZES[image_type]:
            width, height = FIXED_PNG_SIZES[image_type]
            raise SystemExit(f'The {image_type} must be {width} by {height} pixels: {path.name}')
    elif data[:3] == b'\xff\xd8\xff':
        content_type = 'image/jpeg'
        if image_type == 'icon':
            raise SystemExit(f'The icon must be a PNG image: {path.name}')
    else:
        raise SystemExit(f'Expected a PNG or JPEG image: {path.name}')
    return {'file': path.relative_to(root).as_posix(), 'sha256': digest(data), 'contentType': content_type}


def image_sets(root: pathlib.Path, directory: pathlib.Path) -> dict:
    language = directory.name
    sets = {}
    for local_name, image_type in IMAGE_TYPES.items():
        folder = inside(root, directory / 'graphics' / local_name)
        if not folder.is_dir():
            continue
        paths = sorted(p for p in folder.iterdir() if p.suffix.lower() in IMAGE_SUFFIXES)
        if not paths:
            continue
        if image_type in sets:
            raise SystemExit(f'Two image directories hold {image_type} for {language}')
        assets = [image_asset(inside(root, path), root, image_type) for path in paths]
        if image_type in SINGLE_IMAGE_TYPES and len(assets) != 1:
            raise SystemExit(f'Expected one {image_type} image for {language}')
        if image_type == 'phoneScreenshots' and not 2 <= len(assets) <= 8:
            raise SystemExit(f'Expected 2 to 8 phone screenshots for {language}')
        if len(assets) > 8:
            raise SystemExit(f'Expected at most 8 {image_type} images for {language}')
        if len({asset['sha256'] for asset in assets}) != len(assets):
            raise SystemExit(f'Duplicate {image_type} image for {language}')
        sets[image_type] = assets
    return sets


def app_details(root: pathlib.Path) -> dict:
    details = {}
    for name, field in DETAIL_FILES:
        path = root / name
        if not path.exists() and not path.is_symlink():
            continue
        value = read_required_text(inside(root, path))
        if '\n' in value:
            raise SystemExit(f'{name} must hold one line')
        details[field] = value
    if 'contactEmail' in details and not EMAIL.fullmatch(details['contactEmail']):
        raise SystemExit('contact-email.txt must hold one public support email')
    if 'contactWebsite' in details and not HTTPS_URL.fullmatch(details['contactWebsite']):
        raise SystemExit('contact-website.txt must hold one https URL')
    if 'defaultLanguage' in details and not LANGUAGE.fullmatch(details['defaultLanguage']):
        raise SystemExit('default-language.txt must hold one Play listing language')
    return details


def plan(root: pathlib.Path) -> dict:
    root = root.resolve()
    details = app_details(root)
    listings_root = inside(root, root / 'listings')
    languages = sorted(path for path in listings_root.iterdir() if path.is_dir()) if listings_root.is_dir() else []
    listings, images = {}, {}
    for directory in languages:
        language = inside(root, directory).name
        if not LANGUAGE.fullmatch(language):
            raise SystemExit(f'Not a Play listing language: {language}')
        text = listing_text(directory)
        sets = image_sets(root, directory)
        if not text and not sets:
            raise SystemExit(f'No listing text or images for {language}')
        if text:
            listings[language] = text
        if sets:
            images[language] = sets
    if not listings and not images and not details:
        raise SystemExit('No store listing under listings/ and no app details')
    return {'details': details, 'listings': listings, 'images': images}


def plan_bytes(root: pathlib.Path) -> bytes:
    return plan_json(plan(root))


def summary(approved: dict) -> str:
    parts = []
    for language in sorted(set(approved['listings']) | set(approved['images'])):
        names = ['text'] if language in approved['listings'] else []
        for image_type, assets in sorted(approved['images'].get(language, {}).items()):
            names.append(image_type if image_type in SINGLE_IMAGE_TYPES else f'{image_type} ({len(assets)})')
        parts.append(f'{language}: {", ".join(names)}')
    if approved['details']:
        parts.append(f'app details: {", ".join(sorted(approved["details"]))}')
    return '; '.join(parts)


def track_snapshot(token: str, edit_url: str) -> str:
    # Every track with its releases, in an order-independent digest: the listing edit must not change any of them.
    tracks = play_api.request_json('GET', edit_url + '/tracks', token=token).get('tracks', [])
    normalized = sorted(json.dumps({**track, 'releases': sorted(canonical_release(r) for r in track.get('releases', []))},
                                   sort_keys=True) for track in tracks)
    return digest(json.dumps(normalized).encode('utf-8'))


def state(token: str, edit_url: str) -> dict:
    details = play_api.request_json('GET', edit_url + '/details', token=token)
    listings = listing_rows(token, edit_url)
    images = {f'{language}/{image_type}':
              listing_image_hashes(token, edit_url + f'/listings/{play_api.quote(language)}/{image_type}')
              for language in sorted(listings) for image_type in IMAGE_TYPE_NAMES}
    return {'details': details, 'listings': listings, 'images': images}


def expected_state(before: dict, approved: dict) -> dict:
    listings = dict(before['listings'])
    for language, listing in approved['listings'].items():
        listings[language] = {**listings.get(language, {'language': language}), **listing}
    images = {}
    for language in listings:
        for image_type in IMAGE_TYPE_NAMES:
            key = f'{language}/{image_type}'
            planned = approved['images'].get(language, {}).get(image_type)
            images[key] = [asset['sha256'] for asset in planned] if planned else before['images'].get(key, [])
    return {'details': {**before['details'], **approved['details']}, 'listings': listings, 'images': images}


def apply_changes(token: str, edit_url: str, upload_edit_url: str, root: pathlib.Path, before: dict,
                  approved: dict) -> list:
    changes = []
    for language, listing in approved['listings'].items():
        current = before['listings'].get(language)
        _, written = write_listing_text(token, edit_url + f'/listings/{play_api.quote(language)}', language, current,
                                        listing)
        if current is None:
            changes.append(f'{language} listing text added')
        elif written:
            changes.append(f'{language} {", ".join(written)}')
    for language, sets in approved['images'].items():
        for image_type, assets in sets.items():
            hashes = [asset['sha256'] for asset in assets]
            current = before['images'].get(f'{language}/{image_type}', [])
            if current == hashes:
                continue
            path = f'/listings/{play_api.quote(language)}/{image_type}'
            if current:
                play_api.request_json('DELETE', edit_url + path, token=token)
            for asset in assets:
                upload_approved_image(token, upload_edit_url + path, root, asset, asset['contentType'])
            changes.append(f'{language} {image_type} ({len(assets)})')
    patch = {key: value for key, value in approved['details'].items() if before['details'].get(key) != value}
    if patch:
        play_api.request_json('PATCH', edit_url + '/details', token=token, data=patch)
        changes.append(f'app details {", ".join(sorted(patch))}')
    return changes


def verify(token: str, edit_url: str, expected: dict, tracks: str, label: str) -> None:
    if state(token, edit_url) != expected:
        raise SystemExit(f'Play {label} listing, images or app details differ from the approved state')
    if track_snapshot(token, edit_url) != tracks:
        raise SystemExit(f'Play tracks or releases changed in the {label}')


def run(service_path: str, package: str, root: pathlib.Path, approved_digest: str) -> None:
    if not PACKAGE.fullmatch(package) or not SHA256.fullmatch(approved_digest):
        raise SystemExit('Invalid approved package or listing plan SHA-256')
    root = root.resolve()
    approved = approved_plan(plan_bytes(root), approved_digest)
    token = play_api.access_token(play_api.load_service(service_path))
    base = play_api.app_url(package)
    edit_path = play_api.open_edit(token, base)
    edit_url = base + edit_path
    committed = False
    try:
        before = state(token, edit_url)
        tracks = track_snapshot(token, edit_url)
        added = sorted(set(approved['images']) - set(before['listings']) - set(approved['listings']))
        if added:
            raise SystemExit(f'Listing text is required to add a language to Google Play: {", ".join(added)}')
        expected = expected_state(before, approved)
        changes = apply_changes(token, edit_url, play_api.upload_url(package) + edit_path, root, before, approved)
        verify(token, edit_url, expected, tracks, 'edit')
        if not changes:
            print('Play store listing already matches the approved plan; nothing was committed.')
            return
        for change in changes:
            print(f'Play store listing change: {change}.')
        play_api.request_json('POST', edit_url + ':validate', token=token)
        play_api.commit_edit(token, edit_url, SUBMIT_QUERY, f'{LABEL} review submission')
        committed = True
        print('Play store listing committed and sent for review.')
    finally:
        if not committed:
            play_api.discard_edit(token, edit_url, LABEL)

    read_url = base + play_api.open_edit(token, base)
    try:
        verify(token, read_url, expected, tracks, 'readback')
    finally:
        play_api.discard_edit(token, read_url, LABEL)
    print(f'Play store listing readback verified: {summary(approved)}; listing plan SHA-256 {approved_digest}.')


def main(argv: list[str]) -> None:
    if len(argv) == 2 and argv[0] == 'plan':
        sys.stdout.buffer.write(plan_bytes(pathlib.Path(argv[1])))
        return
    if len(argv) == 2 and argv[0] == 'summary':
        print(summary(json.loads(pathlib.Path(argv[1]).read_text(encoding='utf-8'))))
        return
    if len(argv) != 5 or argv[0] != 'apply':
        raise SystemExit('Use plan METADATA_ROOT, summary PLAN_JSON or apply SERVICE_JSON PACKAGE METADATA_ROOT PLAN_SHA256')
    _, service_path, package, metadata_root, approved_digest = argv
    try:
        run(service_path, package, pathlib.Path(metadata_root), approved_digest)
    except SystemExit as error:
        if str(error).startswith('Google Play API '):
            raise SystemExit(f'{LABEL} operation stopped: {safe_api_error(error)}') from None
        raise
    except (OSError, ValueError, KeyError) as error:
        raise SystemExit(f'{LABEL} operation stopped: {safe_api_error(error)}') from None


if __name__ == '__main__':
    main(sys.argv[1:])
