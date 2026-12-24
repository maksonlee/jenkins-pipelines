"""Exercise the store listing replacement of a published app with a fake Google Play edit."""

import base64
import contextlib
import copy
import importlib
import io
import shutil
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'resources/play'))
listing = importlib.import_module('play_store_listing')
PACKAGE = 'com.example.messenger'
LANGUAGES = ('en-US', 'zh-CN', 'zh-TW')


def png(width, height, tail, color=2):
    return b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR' + struct.pack('>IIBB', width, height, 8, color) + tail


def b64(hexdigest):
    return base64.urlsafe_b64encode(bytes.fromhex(hexdigest)).decode().rstrip('=')


class Play:
    """One committed state; an edit is a copy of it until it is committed or deleted."""

    def __init__(self, zh_tw_screenshots):
        self.committed = {
            '/tracks': {'tracks': [
                {'track': 'alpha', 'releases': [{'versionCodes': ['41'], 'status': 'completed',
                                                 'releaseNotes': [{'language': 'en-US', 'text': 'Notes'}]}]},
                {'track': 'internal', 'releases': []},
            ]},
            '/details': {'defaultLanguage': 'en-US', 'contactEmail': 'support@example.invalid',
                         'contactWebsite': 'https://example.invalid/help/'},
            '/listings': {'listings': [
                {'language': 'en-US', 'title': 'Messenger', 'shortDescription': 'Old short',
                 'fullDescription': 'Old full', 'video': 'https://example.invalid/video'},
                {'language': 'zh-TW', 'title': 'Messenger', 'shortDescription': '舊的簡介', 'fullDescription': '舊的說明'},
                {'language': 'fr-FR', 'title': 'Messagerie'},
            ]},
            '/listings/en-US/phoneScreenshots': {'images': [{'sha256': b64('11' * 32)}, {'sha256': b64('12' * 32)}]},
            '/listings/en-US/icon': {'images': [{'sha256': '13' * 32}]},
            '/listings/en-US/featureGraphic': {'images': [{'sha256': b64('14' * 32)}]},
            '/listings/zh-TW/phoneScreenshots': {'images': [{'sha256': b64(h)} for h in zh_tw_screenshots]},
            '/listings/fr-FR/phoneScreenshots': {'images': [{'sha256': b64('15' * 32)}]},
        }
        self.calls = []
        self.uploads = []
        self.edit = None
        self.commit_error = None
        self.bad_upload_hash = False
        self.change_release_in_edit = False
        self.change_after_commit = False

    def __call__(self, method, url, token=None, data=None, content_type=None):
        path = url.split(PACKAGE, 1)[1]
        self.calls.append((method, path))
        if (method, path) == ('POST', '/edits'):
            self.edit = copy.deepcopy(self.committed)
            return {'id': 'test-edit'}
        if (method, path) == ('DELETE', '/edits/test-edit'):
            self.edit = None
            return {}
        if (method, path) == ('POST', '/edits/test-edit:validate'):
            return {}
        if (method, path) == ('POST', '/edits/test-edit:commit' + listing.SUBMIT_QUERY):
            if self.commit_error:
                raise SystemExit(f'Google Play API POST {url} failed: HTTP 400\n{self.commit_error}')
            self.committed, self.edit = self.edit, None
            if self.change_after_commit:
                self.committed['/details']['contactWebsite'] = 'https://example.invalid/changed'
            return {}
        assert path.startswith('/edits/test-edit/'), (method, path)
        resource = path.removeprefix('/edits/test-edit')
        if method == 'GET':
            return copy.deepcopy(self.edit.get(resource, {}))
        if resource == '/details' and method == 'PATCH':
            assert set(data) <= {'contactEmail', 'contactWebsite'}
            self.edit['/details'].update(data)
            return {}
        if method in {'PUT', 'PATCH'}:
            assert set(data) <= {'language', 'title', 'shortDescription', 'fullDescription'}
            rows = self.edit['/listings']['listings']
            if method == 'PUT':
                rows.append(data)
            else:
                language = resource.rsplit('/', 1)[1]
                next(row for row in rows if row['language'] == language).update(data)
            return {}
        if method == 'DELETE':
            assert resource.rsplit('/', 1)[1] in listing.IMAGE_TYPE_NAMES, resource
            self.edit[resource] = {'images': []}
            return {}
        if method == 'POST' and resource.endswith('?uploadType=media'):
            assert resource.removesuffix('?uploadType=media').rsplit('/', 1)[1] in listing.IMAGE_TYPE_NAMES, resource
            assert content_type in {'image/png', 'image/jpeg'}, content_type
            self.uploads.append((resource.removesuffix('?uploadType=media'), content_type))
            row = {'sha256': b64(listing.digest(data))}
            self.edit.setdefault(resource.removesuffix('?uploadType=media'), {'images': []})['images'].append(row)
            if self.change_release_in_edit:
                self.edit['/tracks']['tracks'][0]['releases'][0]['status'] = 'halted'
            return {'image': {'sha256': '99' * 32} if self.bad_upload_hash else row}
        raise AssertionError((method, resource))

    def commits(self):
        return [path for method, path in self.calls if ':commit' in path]

    def writes(self):
        return [(method, path) for method, path in self.calls
                if method in {'PUT', 'PATCH', 'DELETE'} and path != '/edits/test-edit' or 'uploadType' in path]


class StoreListingTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / 'play'
        for language in LANGUAGES:
            folder = self.root / 'listings' / language
            shots = folder / 'graphics' / 'phone-screenshots'
            shots.mkdir(parents=True)
            for name, value in (('title.txt', 'Messenger'), ('short-description.txt', f'Short {language}'),
                                ('full-description.txt', f'Full description for {language}')):
                (folder / name).write_text(value, encoding='utf-8')
            for index in range(1, 5):
                (shots / f'screenshot-{index}.png').write_bytes(png(1080, 1920, f'{language}{index}'.encode()))
        (self.root / 'contact-email.txt').write_text('support@example.invalid\n', encoding='utf-8')
        (self.root / 'contact-website.txt').write_text('https://example.invalid/\n', encoding='utf-8')
        self.approved = listing.plan(self.root)
        self.digest = listing.digest(listing.plan_bytes(self.root))
        self.play = Play([asset['sha256'] for asset in self.approved['images']['zh-TW']['phoneScreenshots']])
        for name, options in (('request_json', {'side_effect': self.play}), ('load_service', {'return_value': {}}),
                              ('access_token', {'return_value': 'fake'})):
            patcher = mock.patch.object(listing.play_api, name, **options)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_listing(self, digest=None):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            listing.main(['apply', 'ignored', PACKAGE, str(self.root), digest or self.digest])
        return output.getvalue()

    def screenshots(self, language):
        return [listing.play_api.sha256_hex(row['sha256'])
                for row in self.play.committed[f'/listings/{language}/phoneScreenshots']['images']]

    def test_the_plan_names_the_text_the_screenshots_and_the_contact_details(self):
        self.assertEqual(sorted(self.approved['listings']), list(LANGUAGES))
        self.assertEqual(self.approved['details'], {'contactEmail': 'support@example.invalid',
                                                    'contactWebsite': 'https://example.invalid/'})
        en = self.approved['images']['en-US']['phoneScreenshots']
        self.assertEqual([asset['file'] for asset in en],
                         [f'listings/en-US/graphics/phone-screenshots/screenshot-{i}.png' for i in range(1, 5)])
        self.assertEqual({asset['contentType'] for asset in en}, {'image/png'})
        self.assertEqual(listing.plan_bytes(self.root), listing.plan_bytes(self.root))
        self.assertEqual(listing.summary(self.approved),
                         'en-US: text, phoneScreenshots (4); zh-CN: text, phoneScreenshots (4); '
                         'zh-TW: text, phoneScreenshots (4); app details: contactEmail, contactWebsite')

    def test_the_plan_refuses_incomplete_or_unsafe_files(self):
        shots = self.root / 'listings/zh-CN/graphics/phone-screenshots'
        outside = self.root.parent / 'outside.png'
        outside.write_bytes(png(1080, 1920, b'outside'))
        graphics = self.root / 'listings/en-US/graphics'

        def image(folder, name, data):
            (graphics / folder).mkdir(exist_ok=True)
            (graphics / folder / name).write_bytes(data)

        cases = {
            'support email': lambda: (self.root / 'contact-email.txt').write_text('nobody', encoding='utf-8'),
            'one https URL': lambda: (self.root / 'contact-website.txt').write_text('http://x/', encoding='utf-8'),
            'one Play listing language': lambda: (self.root / 'default-language.txt').write_text('English'),
            'must hold one line': lambda: (self.root / 'contact-phone.txt').write_text('+1 555\n+1 556'),
            '2 to 8 phone screenshots': lambda: [p.unlink() for p in sorted(shots.glob('*.png'))[1:]],
            'PNG or JPEG image': lambda: (shots / 'screenshot-1.png').write_bytes(b'GIF89a not a png'),
            'exceeds 30 characters': lambda: (self.root / 'listings/zh-CN/title.txt').write_text('x' * 31),
            'Missing Play listing metadata file': lambda: (self.root / 'listings/zh-CN/title.txt').unlink(),
            'Not a Play listing language': lambda: (self.root / 'listings/../listings/xx_YY').mkdir(),
            'No listing text or images': lambda: (self.root / 'listings/fr-FR').mkdir(),
            'leaves the approved source': lambda: (shots / 'screenshot-9.png').symlink_to(outside),
            'Duplicate phoneScreenshots': lambda: (shots / 'screenshot-5.png').write_bytes(
                (shots / 'screenshot-1.png').read_bytes()),
            'icon must be 512 by 512': lambda: image('icon', 'icon.png', png(1024, 1024, b'big', 6)),
            'icon must be a PNG': lambda: image('icon', 'icon.jpg', b'\xff\xd8\xff jpeg icon'),
            'Expected one icon': lambda: [image('icon', f'icon-{i}.png', png(512, 512, bytes([i]), 6)) for i in (1, 2)],
            'featureGraphic must be 1024 by 500': lambda: image('feature-graphic', 'f.png', png(1024, 512, b'f')),
            'Two image directories hold sevenInchScreenshots': lambda: [
                image('seven-inch-screenshots', 'a.png', png(1200, 1920, b'a')),
                image('tablet-screenshots', 'b.png', png(1200, 1920, b'b'))],
            'at most 8 tenInchScreenshots': lambda: [
                image('ten-inch-screenshots', f'{i}.png', png(1600, 2560, bytes([i]))) for i in range(9)],
        }
        for message, change in cases.items():
            with self.subTest(message), tempfile.TemporaryDirectory() as copy_dir:
                saved = self.root.rename(Path(copy_dir) / 'saved')
                try:
                    shutil.copytree(saved, self.root, symlinks=True)
                    change()
                    with self.assertRaisesRegex(SystemExit, message):
                        listing.plan(self.root)
                finally:
                    shutil.rmtree(self.root)
                    saved.rename(self.root)

    def test_it_replaces_only_what_differs_and_reads_it_back(self):
        original = copy.deepcopy(self.play.committed)
        output = self.run_listing()
        committed = self.play.committed
        rows = {row['language']: row for row in committed['/listings']['listings']}
        self.assertEqual(rows['en-US'], {**original['/listings']['listings'][0], **self.approved['listings']['en-US']})
        self.assertEqual(rows['zh-CN'], {'language': 'zh-CN', **self.approved['listings']['zh-CN']})
        self.assertEqual(rows['fr-FR'], {'language': 'fr-FR', 'title': 'Messagerie'})
        for language in LANGUAGES:
            self.assertEqual(self.screenshots(language),
                             [asset['sha256'] for asset in self.approved['images'][language]['phoneScreenshots']])
        self.assertEqual(committed['/details'], {**original['/details'], 'contactWebsite': 'https://example.invalid/'})
        for kept in ('/tracks', '/listings/en-US/icon', '/listings/en-US/featureGraphic',
                     '/listings/fr-FR/phoneScreenshots'):
            self.assertEqual(committed[kept], original[kept])
        writes = self.play.writes()
        # zh-TW already had the approved screenshots: its set is neither deleted nor uploaded again.
        self.assertNotIn(('DELETE', '/edits/test-edit/listings/zh-TW/phoneScreenshots'), writes)
        self.assertFalse(any('zh-TW/phoneScreenshots?uploadType' in path for _, path in writes))
        self.assertIn(('DELETE', '/edits/test-edit/listings/en-US/phoneScreenshots'), writes)
        self.assertNotIn(('DELETE', '/edits/test-edit/listings/zh-CN/phoneScreenshots'), writes)
        self.assertEqual(sum('uploadType' in path for _, path in writes), 8)
        self.assertEqual(self.play.commits(), ['/edits/test-edit:commit' + listing.SUBMIT_QUERY])
        self.assertEqual(sum(path == '/edits' for _, path in self.play.calls), 2)
        self.assertIsNone(self.play.edit)
        self.assertIn('readback verified', output)
        self.assertIn('app details contactWebsite', output)

    def test_a_listing_that_already_matches_commits_nothing(self):
        self.run_listing()
        self.play.calls.clear()
        output = self.run_listing()
        self.assertEqual(self.play.writes(), [])
        self.assertEqual(self.play.commits(), [])
        self.assertIsNone(self.play.edit)
        self.assertIn('nothing was committed', output)

    def test_files_changed_after_approval_stop_before_play(self):
        (self.root / 'listings/en-US/full-description.txt').write_text('Changed', encoding='utf-8')
        with self.assertRaisesRegex(SystemExit, 'differ from the approved plan'):
            self.run_listing()
        self.assertEqual(self.play.calls, [])

    def test_a_release_changed_within_the_edit_stops_without_commit(self):
        self.play.change_release_in_edit = True
        with self.assertRaisesRegex(SystemExit, 'tracks or releases changed in the edit'):
            self.run_listing()
        self.assertEqual(self.play.commits(), [])
        self.assertIsNone(self.play.edit)
        self.assertEqual(self.play.committed['/tracks']['tracks'][0]['releases'][0]['status'], 'completed')

    def test_an_unconfirmed_upload_stops_without_commit(self):
        self.play.bad_upload_hash = True
        with self.assertRaisesRegex(SystemExit, 'returned a different SHA-256'):
            self.run_listing()
        self.assertEqual(self.play.commits(), [])
        self.assertIsNone(self.play.edit)

    def test_a_refused_commit_names_its_reason_only(self):
        self.play.commit_error = 'changes_already_in_review private-response'
        with self.assertRaises(SystemExit) as raised:
            self.run_listing()
        self.assertIn('reason=changes_already_in_review', str(raised.exception))
        self.assertNotIn('private-response', str(raised.exception))
        self.assertIsNone(self.play.edit)

    def test_a_readback_that_differs_fails_after_the_commit(self):
        self.play.change_after_commit = True
        with self.assertRaisesRegex(SystemExit, 'readback'):
            self.run_listing()
        self.assertEqual(len(self.play.commits()), 1)
        self.assertIsNone(self.play.edit)

    def use_graphics_only_listing(self, language='en-US'):
        # The layout of a project that keeps only graphics: no text, no app details, JPEG screenshots.
        shutil.rmtree(self.root)
        graphics = self.root / 'listings' / language / 'graphics'
        for folder, name, data in (('icon', 'icon.png', png(512, 512, b'new icon', 6)),
                                   ('feature-graphic', 'feature.png', png(1024, 500, b'new feature')),
                                   ('phone-screenshots', '1.jpg', b'\xff\xd8\xff first'),
                                   ('phone-screenshots', '2.jpg', b'\xff\xd8\xff second')):
            (graphics / folder).mkdir(parents=True, exist_ok=True)
            (graphics / folder / name).write_bytes(data)
        self.approved = listing.plan(self.root)
        self.digest = listing.digest(listing.plan_bytes(self.root))

    def test_a_graphics_only_listing_replaces_those_sets_and_keeps_text_and_details(self):
        self.use_graphics_only_listing()
        self.assertEqual(self.approved['listings'], {})
        self.assertEqual(self.approved['details'], {})
        self.assertEqual(listing.summary(self.approved), 'en-US: featureGraphic, icon, phoneScreenshots (2)')
        original = copy.deepcopy(self.play.committed)
        output = self.run_listing()
        committed = self.play.committed
        self.assertEqual(committed['/listings'], original['/listings'])
        self.assertEqual(committed['/details'], original['/details'])
        for image_type in ('icon', 'featureGraphic', 'phoneScreenshots'):
            self.assertEqual(
                [listing.play_api.sha256_hex(row['sha256']) for row in committed[f'/listings/en-US/{image_type}']['images']],
                [asset['sha256'] for asset in self.approved['images']['en-US'][image_type]])
        for kept in ('/tracks', '/listings/zh-TW/phoneScreenshots', '/listings/fr-FR/phoneScreenshots'):
            self.assertEqual(committed[kept], original[kept])
        self.assertEqual(sorted(self.play.uploads), [
            ('/listings/en-US/featureGraphic', 'image/png'),
            ('/listings/en-US/icon', 'image/png'),
            ('/listings/en-US/phoneScreenshots', 'image/jpeg'),
            ('/listings/en-US/phoneScreenshots', 'image/jpeg'),
        ])
        self.assertFalse(any(method in {'PUT', 'PATCH'} for method, _ in self.play.writes()))
        self.assertEqual(len(self.play.commits()), 1)
        self.assertIn('en-US icon (1)', output)
        self.assertIn('readback verified: en-US: featureGraphic, icon, phoneScreenshots (2)', output)

    def test_images_for_a_language_without_text_on_play_stop_before_any_write(self):
        self.use_graphics_only_listing('de-DE')
        with self.assertRaisesRegex(SystemExit, 'Listing text is required to add a language to Google Play: de-DE'):
            self.run_listing()
        self.assertEqual(self.play.writes(), [])
        self.assertEqual(self.play.commits(), [])
        self.assertIsNone(self.play.edit)

    def test_the_summary_command_reads_a_plan_file(self):
        plan_file = self.root.parent / 'plan.json'
        plan_file.write_bytes(listing.plan_bytes(self.root))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            listing.main(['summary', str(plan_file)])
        self.assertEqual(output.getvalue().strip(), listing.summary(self.approved))

    def test_a_bad_package_or_digest_is_refused(self):
        for package, digest in (('not a package', self.digest), (PACKAGE, 'ab')):
            with self.subTest(package=package), self.assertRaisesRegex(SystemExit, 'Invalid approved package'):
                listing.run('ignored', package, self.root, digest)
        self.assertEqual(self.play.calls, [])


if __name__ == '__main__':
    unittest.main()
