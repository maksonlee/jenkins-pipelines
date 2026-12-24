"""Exercise the first-draft listing update against a fake Play edit service."""

import base64
import copy
import importlib
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'resources/play'))
publish = importlib.import_module('play_draft_listing')
PACKAGE = 'com.example.aeye'
BUNDLE = 'ab' * 32


class Play:
    def __init__(self, approved):
        self.calls = []
        self.committed = {
            '/tracks': {'tracks': [{'track': 'production'}, {'track': 'internal', 'releases': [
                {'status': 'draft', 'versionCodes': ['1'], 'releaseNotes': [{'language': 'en-US', 'text': 'First'}]}
            ]}]},
            '/bundles': {'bundles': [{'versionCode': 1, 'sha256': BUNDLE}]},
            '/apks': {},
            '/details': {'defaultLanguage': 'en-US', 'contactWebsite': 'https://example.org/', 'contactPhone': '+1000'},
            '/listings': {'listings': [
                {'language': name, **entry, 'video': f'https://example.org/video/{name}'}
                for name, entry in approved['listings'].items()
            ] + [{'language': 'fr-FR', 'title': 'Other locale'}]},
        }
        self.committed['/listings']['listings'][0]['fullDescription'] = 'Before update'
        self.committed['/tracks/internal'] = copy.deepcopy(self.committed['/tracks']['tracks'][1])
        icon = 'cd' * 32
        self.committed['/listings/en-US/icon'] = {'images': [{'sha256': icon.upper()}]}
        first = approved['images']['en-US']['phoneScreenshots'][0]['sha256']
        self.committed['/listings/en-US/phoneScreenshots'] = {'images': [{'sha256': self.b64(first)}]}
        self.edit = None
        self.drop_committed_contact = False

    @staticmethod
    def b64(hexdigest):
        return base64.urlsafe_b64encode(bytes.fromhex(hexdigest)).decode().rstrip('=')

    def __call__(self, method, url, token=None, data=None, content_type=None):
        path = url.split(PACKAGE, 1)[1]
        self.calls.append((method, path, data, content_type))
        if path == '/edits' and method == 'POST':
            self.edit = copy.deepcopy(self.committed)
            return {'id': 'id'}
        if path == '/edits/id' and method == 'DELETE':
            self.edit = None
            return {}
        if path == '/edits/id:commit' + publish.COMMIT_QUERY and method == 'POST':
            self.committed, self.edit = self.edit, None
            if self.drop_committed_contact:
                del self.committed['/details']['contactEmail']
            return {}
        if path == '/edits/id:validate' and method == 'POST':
            return {}
        if path == '/tracks/internal/releases' and method == 'GET':
            return {'releases': [{'activeArtifacts': [{'versionCode': 1}],
                                  'releaseLifecycleState': 'RELEASE_LIFECYCLE_STATE_PUBLISHED'}]}
        if path == '/tracks/alpha/releases' and method == 'GET':
            return {'releases': [{'activeArtifacts': [{'versionCode': 1}],
                                  'releaseLifecycleState': 'RELEASE_LIFECYCLE_STATE_DRAFT'}]}
        if path.startswith('/edits/id'):
            path = path.removeprefix('/edits/id')
            if method == 'GET':
                return copy.deepcopy(self.edit.get(path, {}))
            if method == 'PATCH' and path == '/details':
                self.edit[path].update(data)
                return self.edit[path]
            if method == 'PATCH' and path.startswith('/listings/'):
                locale = path.rsplit('/', 1)[1]
                row = next(row for row in self.edit['/listings']['listings'] if row['language'] == locale)
                row.update(data)
                return row
            if method == 'PUT' and path.startswith('/listings/'):
                self.edit['/listings']['listings'].append(data)
                return data
            if method == 'POST' and path.endswith('?uploadType=media'):
                path = path.removesuffix('?uploadType=media')
                row = {'sha256': self.b64(publish.digest(data))}
                self.edit.setdefault(path, {}).setdefault('images', []).append(row)
                return {'image': row}
        raise AssertionError(f'Unexpected interaction with Play: {method} {path}')


class DraftListingTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / 'contact-email.txt').write_text('support@example.org', encoding='utf-8')
        (self.root / 'contact-website.txt').write_text('https://example.org/aeye-support', encoding='utf-8')
        for locale in publish.LOCALES:
            listing_dir = self.root / 'listings' / locale
            listing_dir.mkdir(parents=True)
            for filename, text in (('title', 'A Eye'), ('short-description', 'On-device history'),
                                   ('full-description', 'A Eye privacy policy at https://example.org/privacy')):
                (listing_dir / f'{filename}.txt').write_text(text, encoding='utf-8')
            for name, width, height, count in (('feature-graphic', 1024, 500, 1), ('phone-screenshots', 1080, 1920, 2)):
                images = listing_dir / 'graphics' / name
                images.mkdir(parents=True)
                for number in range(count):
                    fixture = b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR' + struct.pack('>IIBB', width, height, 8, 2)
                    (images / f'{number}.png').write_bytes(fixture + locale.encode() + bytes([number]))
        self.approved = publish.plan(self.root)
        self.plan_digest = publish.digest(publish.plan_bytes(self.root))
        self.play = Play(self.approved)
        for patcher in (
            mock.patch.object(publish.play_api, 'request_json', side_effect=self.play),
            mock.patch.object(publish.play_api, 'load_service', return_value={}),
            mock.patch.object(publish.play_api, 'access_token', return_value='test'),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def update(self, status='draft'):
        publish.run('ci.json', PACKAGE, '1', BUNDLE, self.root, self.plan_digest, status, 'submit')

    def test_committed_listing_only_changes_the_approved_fields_and_missing_images(self):
        original = copy.deepcopy(self.play.committed)
        self.update()
        committed = self.play.committed
        self.assertEqual(committed['/tracks'], original['/tracks'])
        self.assertEqual(committed['/bundles'], original['/bundles'])
        self.assertEqual(committed['/details'], {**original['/details'], 'contactEmail': 'support@example.org'})
        for before, after in zip(original['/listings']['listings'], committed['/listings']['listings']):
            self.assertEqual(after, {**before, **self.approved['listings'].get(before['language'], {})})
        self.assertEqual(committed['/listings/en-US/icon'], original['/listings/en-US/icon'])
        for locale, types in self.approved['images'].items():
            for name, expected in types.items():
                actual = [publish.play_api.sha256_hex(row['sha256']) for row in committed[f'/listings/{locale}/{name}']['images']]
                self.assertEqual(actual, [image['sha256'] for image in expected])
        media = [(path, data, mime) for method, path, data, mime in self.play.calls if method == 'POST' and 'uploadType=media' in path]
        self.assertEqual(len(media), 5)
        self.assertTrue(all('/listings/' in path and mime == 'image/png' for path, _, mime in media))
        self.assertEqual(sum(path == '/edits' for _, path, _, _ in self.play.calls), 2)
        self.assertEqual(sum(path == '/edits/id:commit' + publish.COMMIT_QUERY for _, path, _, _ in self.play.calls), 1)
        self.assertIsNone(self.play.edit)

    def test_different_public_support_email_is_preserved_and_reported(self):
        self.play.committed['/details']['contactEmail'] = 'legacy@example.org'
        with self.assertRaisesRegex(SystemExit, 'contactEmail differs'):
            self.update()
        self.assertEqual(self.play.committed['/details']['contactEmail'], 'legacy@example.org')
        self.assertTrue(all(method != 'PATCH' and ':commit' not in path for method, path, _, _ in self.play.calls))
        self.assertIsNone(self.play.edit)

    def test_approved_support_website_is_added_when_missing(self):
        del self.play.committed['/details']['contactWebsite']
        self.update()
        self.assertEqual(self.play.committed['/details']['contactWebsite'], 'https://example.org/aeye-support')

    def test_asset_approval_is_checked_before_play_access(self):
        (self.root / 'contact-email.txt').write_text('different@example.org', encoding='utf-8')
        with self.assertRaisesRegex(SystemExit, 'differ from the approved plan'):
            self.update()
        self.assertEqual(self.play.calls, [])

    def test_unknown_image_blocks_append_and_is_not_deleted(self):
        path = '/listings/en-US/phoneScreenshots'
        self.play.committed[path]['images'][0]['sha256'] = '99' * 32
        with self.assertRaisesRegex(SystemExit, 'phoneScreenshots for en-US differs'):
            self.update()
        self.assertEqual(self.play.committed[path]['images'][0]['sha256'], '99' * 32)
        self.assertIsNone(self.play.edit)

    def test_existing_production_release_blocks_update(self):
        self.play.committed['/tracks']['tracks'][0]['releases'] = [{'status': 'completed', 'versionCodes': ['1']}]
        with self.assertRaisesRegex(SystemExit, 'outside the Internal track'):
            self.update()
        self.assertTrue(all(method != 'PATCH' and ':commit' not in path for method, path, _, _ in self.play.calls))
        self.assertIsNone(self.play.edit)

    def test_dedicated_track_read_verifies_when_summary_omits_version_codes(self):
        self.play.committed['/tracks']['tracks'][1]['releases'] = [{'status': 'draft'}]
        self.update()
        self.assertTrue(any(path == '/edits/id:commit' + publish.COMMIT_QUERY for _, path, _, _ in self.play.calls))

    def test_dedicated_track_status_mismatch_protects_the_live_release(self):
        self.play.committed['/tracks/internal']['releases'][0]['status'] = 'completed'
        with self.assertRaisesRegex(SystemExit, 'does not match the approved status and version'):
            self.update()
        self.assertTrue(all(method != 'PATCH' and ':commit' not in path for method, path, _, _ in self.play.calls))
        self.assertIsNone(self.play.edit)

    def test_completed_release_validates_and_discards_even_if_approved_listing_is_missing(self):
        self.play.committed['/tracks/internal']['releases'][0]['status'] = 'completed'
        self.play.committed['/tracks']['tracks'][1]['releases'][0]['status'] = 'completed'
        self.play.committed['/tracks']['tracks'].append({
            'track': 'alpha', 'releases': [{'status': 'draft', 'versionCodes': ['2'],
                                          'releaseNotes': [{'language': 'en-US', 'text': 'Second'}]}]})
        self.play.committed['/bundles']['bundles'].append({'versionCode': 2, 'sha256': 'cd' * 32})
        self.play.committed['/listings']['listings'] = [
            row for row in self.play.committed['/listings']['listings'] if row['language'] != 'zh-TW'
        ]
        original = copy.deepcopy(self.play.committed)
        publish.run('ci.json', PACKAGE, '1', BUNDLE, self.root, self.plan_digest, 'completed')
        self.assertEqual(self.play.committed, original)
        calls = [(method, path) for method, path, _, _ in self.play.calls]
        self.assertIn(('PUT', '/edits/id/listings/zh-TW'), calls)
        self.assertIn(('POST', '/edits/id:validate'), calls)
        self.assertIn(('GET', '/tracks/internal/releases'), calls)
        self.assertEqual(calls.count(('DELETE', '/edits/id')), 2)
        self.assertFalse(any(':commit' in path for _, path in calls))
        self.assertFalse(any(method != 'GET' and any(key in path for key in ('/tracks', '/bundles', '/apks'))
                             for method, path in calls))
        self.assertIsNone(self.play.edit)

    def test_invalid_operation_fails_before_play_access(self):
        with self.assertRaisesRegex(SystemExit, 'listing operation validate or submit'):
            publish.run('ci.json', PACKAGE, '1', BUNDLE, self.root, self.plan_digest, 'completed', 'unknown')
        self.assertEqual(self.play.calls, [])

    def test_completed_submit_preserves_existing_alpha_and_other_artifacts(self):
        self.play.committed['/tracks/internal']['releases'][0]['status'] = 'completed'
        self.play.committed['/tracks']['tracks'][1]['releases'][0]['status'] = 'completed'
        self.play.committed['/tracks']['tracks'].append({
            'track': 'alpha', 'releases': [{'status': 'draft', 'versionCodes': ['1'],
                                          'releaseNotes': [{'language': 'en-US', 'text': 'Alpha'}]}]})
        self.play.committed['/bundles']['bundles'].append({'versionCode': 2, 'sha256': 'cd' * 32})
        self.play.committed['/apks']['apks'] = [{'versionCode': 3, 'sha256': 'ef' * 32}]
        original = copy.deepcopy(self.play.committed)
        self.update('completed')
        calls = [(method, path) for method, path, _, _ in self.play.calls]
        self.assertEqual(calls.count(('POST', '/edits/id:commit' + publish.COMMIT_QUERY)), 1)
        self.assertIn(('GET', '/tracks/alpha/releases'), calls)
        self.assertTrue(all(method == 'GET' for method, path in calls
                            if any(part in path for part in ('/tracks', '/bundles', '/apks'))))
        for path in ('/tracks', '/tracks/internal', '/bundles', '/apks'):
            self.assertEqual(self.play.committed[path], original[path])
        for locale, types in self.approved['images'].items():
            for image_type, assets in types.items():
                images = self.play.committed[f'/listings/{locale}/{image_type}']['images']
                self.assertEqual([publish.play_api.sha256_hex(image['sha256']) for image in images],
                                 [asset['sha256'] for asset in assets])

    def test_draft_commit_does_not_create_a_missing_locale(self):
        self.play.committed['/listings']['listings'] = [
            row for row in self.play.committed['/listings']['listings'] if row['language'] != 'zh-TW'
        ]
        with self.assertRaisesRegex(SystemExit, 'listing locales to already exist'):
            self.update()
        self.assertFalse(any(method in ('PATCH', 'PUT') or ':commit' in path for method, path, _, _ in self.play.calls))

    def test_validation_of_already_matching_listing_writes_no_metadata(self):
        self.update()
        self.play.calls.clear()
        self.play.committed['/tracks/internal']['releases'][0]['status'] = 'completed'
        self.play.committed['/tracks']['tracks'][1]['releases'][0]['status'] = 'completed'
        publish.run('ci.json', PACKAGE, '1', BUNDLE, self.root, self.plan_digest, 'completed')
        calls = [(method, path) for method, path, _, _ in self.play.calls]
        self.assertIn(('POST', '/edits/id:validate'), calls)
        self.assertFalse(any(method in ('PATCH', 'PUT') or ':commit' in path or 'uploadType=' in path
                             for method, path in calls))

    def test_upload_response_cannot_replace_committed_readback(self):
        self.play.drop_committed_contact = True
        with self.assertRaisesRegex(SystemExit, 'readback differs'):
            self.update()
        self.assertIsNone(self.play.edit)

    def test_matching_listing_is_not_submitted(self):
        self.update()
        self.play.calls.clear()
        self.update()
        self.assertFalse(any(':commit' in path for _, path, _, _ in self.play.calls))
        self.assertIsNone(self.play.edit)
