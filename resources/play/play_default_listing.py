"""Apply an approved Default store listing with an explicit review operation.

Images missing from Play are added in the approved order. An existing image set must match the start of the approved
set, or the operation stops before writing. With `replace-graphics`, a feature graphic or phone screenshot set that
differs is replaced as a whole; the icon must still match.
"""

import pathlib
import re
import struct
import subprocess
import sys

import play_api
from play_api import SUBMIT_QUERY, safe_api_error
from play_draft_listing import png_asset, verify_release
from play_upload import (PACKAGE, PNG_HEADER, SHA256, approved_plan, digest, inside, listing_image_hashes, listing_rows,
                         listing_text, plan_json, upload_approved_image, write_listing_text)


LABEL = 'Play Default listing'
LOCALES = ('en-US', 'zh-TW', 'zh-CN')
TEXT_FILES = ('title.txt', 'short-description.txt', 'full-description.txt')
IMAGE_TYPES = {'icon': 'icon', 'feature-graphic': 'featureGraphic', 'phone-screenshots': 'phoneScreenshots'}
REPLACEABLE_IMAGE_TYPES = ('featureGraphic', 'phoneScreenshots')
REPLACE_GRAPHICS = 'replace-graphics'
SAVE_QUERY = '?changesNotSentForReview=true&' + play_api.REVIEW_PARAMETER
OPERATIONS = {
    'save': (SAVE_QUERY, 'save-only commit'),
    'submit': (SUBMIT_QUERY, 'review submission'),
}


def icon_asset(path: pathlib.Path, root: pathlib.Path) -> dict:
    data = path.read_bytes()
    if (not 29 <= len(data) <= 1024 * 1024 or not data.startswith(PNG_HEADER)
            or struct.unpack('>IIBB', data[16:26]) != (512, 512, 8, 6)):
        raise SystemExit(f'Use a 512 by 512 RGBA PNG icon no larger than 1 MiB: {path.name}')
    return {'file': path.relative_to(root).as_posix(), 'sha256': digest(data), 'dimensions': [512, 512]}


def plan(root: pathlib.Path) -> dict:
    root = root.resolve()
    listings = {}
    images = {}
    for locale in LOCALES:
        directory = root / 'listings' / locale
        for name in TEXT_FILES:
            inside(root, directory / name)
        listing = listing_text(directory)
        if not listing:
            raise SystemExit(f'Complete listing text is required for {locale}')
        listings[locale] = listing
        images[locale] = {}
        for name, image_type in IMAGE_TYPES.items():
            paths = sorted(inside(root, directory / 'graphics' / name).glob('*.png'))
            minimum, maximum = (2, 8) if image_type == 'phoneScreenshots' else (1, 1)
            if not minimum <= len(paths) <= maximum:
                raise SystemExit(f'Expected one icon, one feature graphic and 2 to 8 phone screenshots for {locale}')
            assets = []
            for path in paths:
                inside(root, path)
                asset = icon_asset(path, root) if image_type == 'icon' else png_asset(path, root, image_type)
                assets.append(asset)
            if len({asset['sha256'] for asset in assets}) != len(assets):
                raise SystemExit(f'Duplicate {image_type} for {locale}')
            images[locale][image_type] = assets
    return {'listings': listings, 'images': images}


def plan_bytes(root: pathlib.Path) -> bytes:
    return plan_json(plan(root))


def listing_state(token: str, edit_url: str) -> dict:
    details = play_api.request_json('GET', edit_url + '/details', token=token)
    if details.get('defaultLanguage') not in LOCALES:
        raise SystemExit('The actual Play Default store listing language is outside the approved locales')
    return {'details': details, 'listings': listing_rows(token, edit_url)}


def image_state(token: str, edit_url: str, listings: dict) -> dict:
    return {locale: {image_type: listing_image_hashes(token, edit_url + f'/listings/{locale}/{image_type}')
                     if locale in listings else []
                     for image_type in IMAGE_TYPES.values()}
            for locale in LOCALES}


def missing_images(approved: dict, existing: dict, replace_graphics: bool = False) -> tuple[dict, list]:
    """Return the approved images still to upload, and the (locale, type) sets to delete before uploading them."""
    remaining = {}
    replaced = []
    for locale, image_types in approved.items():
        remaining[locale] = {}
        for image_type, assets in image_types.items():
            current_hashes = existing[locale][image_type]
            approved_prefix = [asset['sha256'] for asset in assets[:len(current_hashes)]]
            if current_hashes == approved_prefix:
                remaining[locale][image_type] = assets[len(current_hashes):]
            elif replace_graphics and image_type in REPLACEABLE_IMAGE_TYPES:
                replaced.append((locale, image_type))
                remaining[locale][image_type] = assets
            else:
                raise SystemExit(f'Existing Play {image_type} for {locale} differs in content or order; preserving it')
    return remaining, replaced


def delete_image_sets(token: str, edit_url: str, replaced: list, current: dict) -> None:
    for locale, image_type in replaced:
        play_api.request_json('DELETE', edit_url + f'/listings/{locale}/{image_type}', token=token)
        print(f'Replacing Play {image_type} for {locale}: {len(current[locale][image_type])} existing image(s).')


def update_text(token: str, edit_url: str, before: dict, approved: dict) -> dict:
    expected = dict(before)
    for locale, listing in approved.items():
        expected[locale], _ = write_listing_text(token, f'{edit_url}/listings/{locale}', locale, before.get(locale),
                                                 listing)
    return expected


def upload_images(token: str, upload_edit_url: str, root: pathlib.Path, missing: dict) -> int:
    count = 0
    for locale, image_types in missing.items():
        for image_type, assets in image_types.items():
            for asset in assets:
                upload_approved_image(token, upload_edit_url + f'/listings/{locale}/{image_type}', root, asset)
                count += 1
    return count


def verify_listing(token: str, edit_url: str, expected: dict, expected_images: dict, label: str) -> None:
    state = listing_state(token, edit_url)
    if state != expected:
        raise SystemExit(f'Play {label} details or listing text differ from the approved state')
    if image_state(token, edit_url, state['listings']) != expected_images:
        raise SystemExit(f'Play {label} image SHA-256 values or order differ from the approved state')


def run(service_path: str, package: str, version: str, sha256: str, root: pathlib.Path,
        approved_digest: str, status: str, operation: str = 'save', replace_graphics: bool = False) -> None:
    if (not PACKAGE.fullmatch(package)
            or not re.fullmatch(r'[1-9][0-9]*', version)
            or not SHA256.fullmatch(sha256)
            or not SHA256.fullmatch(approved_digest)
            or status not in {'completed', 'draft'}):
        raise SystemExit('Invalid approved package, Internal release status, version or SHA-256')
    if operation not in OPERATIONS:
        raise SystemExit('The approved Default listing operation must be save or submit')
    query, action = OPERATIONS[operation]
    root = root.resolve()
    approved = approved_plan(plan_bytes(root), approved_digest)
    approved_images = {locale: {kind: [asset['sha256'] for asset in assets] for kind, assets in groups.items()}
                       for locale, groups in approved['images'].items()}
    token = play_api.access_token(play_api.load_service(service_path))
    base = play_api.app_url(package)
    edit_path = play_api.open_edit(token, base)
    edit_url = base + edit_path
    committed = False
    try:
        before = listing_state(token, edit_url)
        print(f'Play Default listing language: {before["details"]["defaultLanguage"]}.')
        baseline = verify_release(token, edit_url, version, sha256, status, False)
        before_images = image_state(token, edit_url, before['listings'])
        missing_images(approved['images'], before_images, replace_graphics)
        expected = {**before, 'listings': update_text(token, edit_url, before['listings'], approved['listings'])}
        current_images = image_state(token, edit_url, expected['listings']) if expected != before else before_images
        if any(current_images[locale] != before_images[locale] for locale in LOCALES
               if locale in before['listings']):
            raise SystemExit('Play image data changed while updating listing text')
        missing, replaced = missing_images(approved['images'], current_images, replace_graphics)
        delete_image_sets(token, edit_url, replaced, current_images)
        uploaded = upload_images(token, play_api.upload_url(package) + edit_path, root, missing)
        verify_listing(token, edit_url, expected, approved_images, 'edit')
        if verify_release(token, edit_url, version, sha256, status, False) != baseline:
            raise SystemExit('Play tracks, release notes or artifacts changed within the listing edit')
        print(f'Play Default listing verified edit: {len(LOCALES)} locales, {uploaded} images uploaded, '
              f'{len(replaced)} image sets replaced, Internal {status} versionCode {version}.')
        if expected == before and not uploaded:
            if operation == 'submit':
                print('Play Default listing review submission skipped: no approved listing changes.')
            else:
                print('Play Default listing already matches the approved plan.')
            return
        play_api.request_json('POST', edit_url + ':validate', token=token)
        play_api.commit_edit(token, edit_url, query, f'{LABEL} {action}')
        committed = True
        print(f'Play Default listing {action} accepted.')
    finally:
        if not committed:
            play_api.discard_edit(token, edit_url, LABEL)

    read_url = base + play_api.open_edit(token, base)
    try:
        verify_listing(token, read_url, expected, approved_images, 'readback')
        if verify_release(token, read_url, version, sha256, status, False) != baseline:
            raise SystemExit('Play tracks, release notes or artifacts changed during the listing operation')
    finally:
        play_api.discard_edit(token, read_url, LABEL)
    print(f'Play Default listing readback verified: {", ".join(LOCALES)}, '
          f'Internal {status} versionCode {version}, listing plan SHA-256 {approved_digest}.')


def main(argv: list[str]) -> None:
    if len(argv) == 2 and argv[0] == 'plan':
        sys.stdout.buffer.write(plan_bytes(pathlib.Path(argv[1])))
        return
    if (len(argv) not in {8, 9, 10} or argv[0] != 'apply'
            or (len(argv) == 10 and argv[9] != REPLACE_GRAPHICS)):
        raise SystemExit('Use plan METADATA_ROOT or apply SERVICE_JSON PACKAGE VERSION SHA256 '
                         f'METADATA_ROOT PLAN_SHA256 STATUS [save|submit [{REPLACE_GRAPHICS}]]')
    _, service_path, package, version, sha256, metadata_root, approved_digest, status, *options = argv
    operation = options[0] if options else 'save'
    try:
        run(service_path, package, version, sha256, pathlib.Path(metadata_root), approved_digest, status, operation,
            replace_graphics=len(options) == 2)
    except SystemExit as error:
        if str(error).startswith('Google Play API '):
            raise SystemExit(f'Play Default listing operation stopped: {safe_api_error(error)}') from None
        raise
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        raise SystemExit(f'Play Default listing operation stopped: {safe_api_error(error)}') from None


if __name__ == '__main__':
    main(sys.argv[1:])
