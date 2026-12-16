"""Replace a published app's store listing text, phone screenshots and contact details in one reviewed edit.

`plan METADATA_ROOT` prints the approved plan: under METADATA_ROOT, `listings/<language>/` holds `title.txt`,
`short-description.txt`, `full-description.txt` and two to eight RGB PNGs in `graphics/phone-screenshots/`, taken in
file name order, and `contact-email.txt` and an optional `contact-website.txt` hold the contact details.

`apply SERVICE_JSON PACKAGE METADATA_ROOT PLAN_SHA256` refuses files that differ from the approved plan. In one edit
it writes the listing text of the plan's languages, replaces each phone screenshot set that differs, and patches the
contact details that differ. It checks the edit, that no track's releases changed and that the icon, the feature
graphic and every other language stayed as they were, then commits, sending the changes for review, and reads them
back from a fresh edit. An edit that would change nothing is discarded.
"""

import hashlib
import json
import pathlib
import re
import sys

import play_api
from play_default_listing import commit_edit, discard_edit, inside, open_edit, safe_api_error
from play_draft_listing import digest, png_asset
from play_upload import canonical_release, listing_text, read_required_text


SUBMIT_QUERY = '?changesInReviewBehavior=ERROR_IF_IN_REVIEW'
KEPT_IMAGE_TYPES = ('icon', 'featureGraphic')
LANGUAGE = re.compile(r'[a-z]{2,3}(?:-[A-Z]{2})?')


def plan(root: pathlib.Path) -> dict:
    root = root.resolve()
    email = read_required_text(inside(root, root / 'contact-email.txt'))
    if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', email):
        raise SystemExit('A public support email is required in contact-email.txt')
    details = {'contactEmail': email}
    website = root / 'contact-website.txt'
    if website.exists():
        url = read_required_text(inside(root, website))
        if not re.fullmatch(r'https://[^\s/]+(?:/\S*)?', url):
            raise SystemExit('contact-website.txt must hold one https URL')
        details['contactWebsite'] = url
    listings_root = inside(root, root / 'listings')
    languages = sorted(path for path in listings_root.iterdir() if path.is_dir()) if listings_root.is_dir() else []
    if not languages:
        raise SystemExit('No store listing language under listings/')
    listings, screenshots = {}, {}
    for directory in languages:
        language = inside(root, directory).name
        if not LANGUAGE.fullmatch(language):
            raise SystemExit(f'Not a Play listing language: {language}')
        listing = listing_text(directory)
        if not listing or len(listing['title']) > 30:
            raise SystemExit(f'Complete listing text with a title of at most 30 characters is required for {language}')
        listings[language] = listing
        paths = sorted(inside(root, directory / 'graphics' / 'phone-screenshots').glob('*.png'))
        if not 2 <= len(paths) <= 8:
            raise SystemExit(f'Expected 2 to 8 phone screenshots for {language}')
        assets = [png_asset(inside(root, path), root, 'phoneScreenshots') for path in paths]
        if len({asset['sha256'] for asset in assets}) != len(assets):
            raise SystemExit(f'Duplicate phone screenshot for {language}')
        screenshots[language] = assets
    return {'details': details, 'listings': listings, 'phoneScreenshots': screenshots}


def plan_bytes(root: pathlib.Path) -> bytes:
    return (json.dumps(plan(root), ensure_ascii=False, sort_keys=True, indent=2) + '\n').encode('utf-8')


def track_snapshot(token: str, edit_url: str) -> str:
    # Every track with its releases, in an order-independent digest: the listing edit must not change any of them.
    tracks = play_api.request_json('GET', edit_url + '/tracks', token=token).get('tracks', [])
    normalized = sorted(json.dumps({**track, 'releases': sorted(canonical_release(r) for r in track.get('releases', []))},
                                   sort_keys=True) for track in tracks)
    return hashlib.sha256(json.dumps(normalized).encode('utf-8')).hexdigest()


def state(token: str, edit_url: str) -> dict:
    details = play_api.request_json('GET', edit_url + '/details', token=token)
    rows = play_api.request_json('GET', edit_url + '/listings', token=token).get('listings', [])
    listings = {row['language']: row for row in rows}
    if len(listings) != len(rows):
        raise SystemExit('Google Play returned more than one listing for a language')
    images = {}
    for language in sorted(listings):
        for image_type in ('phoneScreenshots', *KEPT_IMAGE_TYPES):
            url = edit_url + f'/listings/{play_api.quote(language)}/{image_type}'
            rows = play_api.request_json('GET', url, token=token).get('images', [])
            images[f'{language}/{image_type}'] = [play_api.sha256_hex(row.get('sha256') or '') for row in rows]
    return {'details': details, 'listings': listings, 'images': images}


def expected_state(before: dict, approved: dict) -> dict:
    listings = dict(before['listings'])
    for language, listing in approved['listings'].items():
        listings[language] = {**listings.get(language, {'language': language}), **listing}
    images = dict(before['images'])
    for language, assets in approved['phoneScreenshots'].items():
        images[f'{language}/phoneScreenshots'] = [asset['sha256'] for asset in assets]
        for image_type in KEPT_IMAGE_TYPES:
            images.setdefault(f'{language}/{image_type}', [])
    return {'details': {**before['details'], **approved['details']}, 'listings': listings, 'images': images}


def apply_changes(token: str, edit_url: str, upload_edit_url: str, root: pathlib.Path, before: dict,
                  approved: dict) -> list:
    changes = []
    for language, listing in approved['listings'].items():
        url = edit_url + f'/listings/{play_api.quote(language)}'
        current = before['listings'].get(language)
        if current is None:
            play_api.request_json('PUT', url, token=token, data={'language': language, **listing})
            changes.append(f'{language} listing text added')
            continue
        patch = {key: value for key, value in listing.items() if current.get(key) != value}
        if patch:
            play_api.request_json('PATCH', url, token=token, data=patch)
            changes.append(f'{language} {", ".join(sorted(patch))}')
    for language, assets in approved['phoneScreenshots'].items():
        hashes = [asset['sha256'] for asset in assets]
        current = before['images'].get(f'{language}/phoneScreenshots', [])
        if current == hashes:
            continue
        path = f'/listings/{play_api.quote(language)}/phoneScreenshots'
        if current:
            play_api.request_json('DELETE', edit_url + path, token=token)
        for asset in assets:
            data = inside(root, root / asset['file']).read_bytes()
            if digest(data) != asset['sha256']:
                raise SystemExit(f'Image changed after approval: {asset["file"]}')
            uploaded = play_api.request_json('POST', upload_edit_url + path + '?uploadType=media',
                                             token=token, data=data, content_type='image/png')
            returned = uploaded.get('image', {}).get('sha256')
            if not returned or play_api.sha256_hex(returned) != asset['sha256']:
                raise SystemExit(f'Play did not confirm the SHA-256 of {asset["file"]}')
        changes.append(f'{language} phone screenshots ({len(assets)})')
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
    if (not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+', package)
            or not re.fullmatch(r'[a-f0-9]{64}', approved_digest)):
        raise SystemExit('Invalid approved package or listing plan SHA-256')
    root = root.resolve()
    prepared = plan_bytes(root)
    if digest(prepared) != approved_digest:
        raise SystemExit('Play listing files differ from the approved plan')
    approved = json.loads(prepared)
    token = play_api.access_token(play_api.load_service(service_path))
    base = play_api.app_url(package)
    edit_path = open_edit(token, base)
    edit_url = base + edit_path
    committed = False
    try:
        before = state(token, edit_url)
        tracks = track_snapshot(token, edit_url)
        expected = expected_state(before, approved)
        changes = apply_changes(token, edit_url, play_api.upload_url(package) + edit_path, root, before, approved)
        verify(token, edit_url, expected, tracks, 'edit')
        if not changes:
            print('Play store listing already matches the approved plan; nothing was committed.')
            return
        for change in changes:
            print(f'Play store listing change: {change}.')
        play_api.request_json('POST', edit_url + ':validate', token=token)
        commit_edit(token, edit_url, SUBMIT_QUERY, 'review submission')
        committed = True
        print('Play store listing committed and sent for review.')
    finally:
        if not committed:
            discard_edit(token, edit_url)

    read_url = base + open_edit(token, base)
    try:
        verify(token, read_url, expected, tracks, 'readback')
    finally:
        discard_edit(token, read_url)
    print(f'Play store listing readback verified: {", ".join(approved["listings"])}, '
          f'listing plan SHA-256 {approved_digest}.')


def main(argv: list[str]) -> None:
    if len(argv) == 2 and argv[0] == 'plan':
        sys.stdout.buffer.write(plan_bytes(pathlib.Path(argv[1])))
        return
    if len(argv) != 5 or argv[0] != 'apply':
        raise SystemExit('Use plan METADATA_ROOT or apply SERVICE_JSON PACKAGE METADATA_ROOT PLAN_SHA256')
    _, service_path, package, metadata_root, approved_digest = argv
    try:
        run(service_path, package, pathlib.Path(metadata_root), approved_digest)
    except SystemExit as error:
        if str(error).startswith('Google Play API '):
            raise SystemExit(f'Play store listing operation stopped: {safe_api_error(error)}') from None
        raise
    except (OSError, ValueError, KeyError) as error:
        raise SystemExit(f'Play store listing operation stopped: {safe_api_error(error)}') from None


if __name__ == '__main__':
    main(sys.argv[1:])
