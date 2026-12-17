"""Exercise Default store listing operations with a fake Google Play edit."""

import base64
import contextlib
import copy
import importlib
import io
import json
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'resources/play'))
listing = importlib.import_module('play_default_listing')
PACKAGE = 'com.example.almanac'
BUNDLE = 'ab' * 32


class Play:
    def __init__(self, approved: dict):
        internal = {'track': 'internal', 'releases': [
            {'versionCodes': ['1'], 'status': 'completed', 'releaseNotes': [{'language': 'en-US', 'text': 'First'}]},
        ]}
        self.committed = {
            '/tracks': {'tracks': [internal, {'track': 'production', 'releases': [
                {'versionCodes': ['2'], 'status': 'completed'},
            ]}]},
            '/tracks/internal': internal,
            '/bundles': {'bundles': [{'versionCode': 1, 'sha256': BUNDLE}, {'versionCode': 2, 'sha256': 'ef' * 32}]},
            '/apks': {'apks': [{'versionCode': 3}]},
            '/details': {'defaultLanguage': 'zh-TW', 'contactEmail': 'original@example.invalid',
                         'contactWebsite': 'https://example.invalid/'},
            '/listings': {'listings': [
                {'language': 'en-US', 'shortDescription': 'Original', 'video': 'https://example.invalid/video'},
                {'language': 'zh-TW', 'title': 'Original'},
                {'language': 'fr-FR', 'title': 'Unscoped listing'},
            ]},
            '/listings/fr-FR/phoneScreenshots': {'images': [{'sha256': 'dd' * 32}]},
            '/listings/en-US/wearScreenshots': {'images': [{'sha256': 'aa' * 32}]},
            '/listings/en-US/icon': {'images': [
                {'sha256': approved['images']['en-US']['icon'][0]['sha256'].upper()},
            ]},
            '/listings/zh-TW/phoneScreenshots': {'images': [
                {'sha256': self.b64(approved['images']['zh-TW']['phoneScreenshots'][0]['sha256'])},
            ]},
        }
        self.calls = []
        self.edit = None
        self.commit_error = None
        self.get_error = None
        self.bad_upload_hash = False
        self.change_release_in_edit = False
        self.change_contact_after_save = False

    @staticmethod
    def b64(hexdigest):
        return base64.urlsafe_b64encode(bytes.fromhex(hexdigest)).decode().rstrip('=')

    def __call__(self, method, url, token=None, data=None, content_type=None):
        path = url.split(PACKAGE, 1)[1]
        self.calls.append((method, path, data, content_type))
        if (method, path) == ('POST', '/edits'):
            self.edit = copy.deepcopy(self.committed)
            return {'id': 'test-edit'}
        if (method, path) == ('DELETE', '/edits/test-edit'):
            self.edit = None
            return {}
        if (method, path) == ('POST', '/edits/test-edit:validate'):
            return {}
        if method == 'POST' and path in {
            '/edits/test-edit:commit' + listing.SAVE_QUERY,
            '/edits/test-edit:commit' + listing.SUBMIT_QUERY,
        }:
            if self.commit_error:
                raise SystemExit(f'Google Play API POST {url} failed: HTTP 400\n{self.commit_error}')
            self.committed, self.edit = self.edit, None
            if self.change_contact_after_save:
                self.committed['/details']['contactWebsite'] = 'https://example.invalid/changed'
            return {}
        assert path.startswith('/edits/test-edit/')
        resource = path.removeprefix('/edits/test-edit')
        if method == 'GET':
            if resource == self.get_error:
                raise SystemExit(f'Google Play API GET {url} failed: HTTP 403\nprivate-response')
            return copy.deepcopy(self.edit.get(resource, {}))
        assert resource.startswith('/listings/'), (method, resource)
        if method == 'DELETE':
            assert resource.rsplit('/', 1)[1] in listing.IMAGE_TYPES.values(), resource
            deleted = self.edit.pop(resource, {'images': []})['images']
            return {'deleted': deleted}
        if method in {'PUT', 'PATCH'}:
            assert set(data) <= {'language', 'title', 'shortDescription', 'fullDescription'}
            current = self.edit['/listings']['listings']
            if method == 'PUT':
                current.append(data)
            else:
                locale = resource.rsplit('/', 1)[1]
                next(row for row in current if row['language'] == locale).update(data)
            return {}
        if method == 'POST' and resource.endswith('?uploadType=media'):
            assert content_type == 'image/png'
            assert resource.rsplit('/', 1)[1].split('?', 1)[0] in listing.IMAGE_TYPES.values()
            row = {'sha256': self.b64(listing.digest(data))}
            self.edit.setdefault(resource.removesuffix('?uploadType=media'), {'images': []})['images'].append(row)
            if self.change_release_in_edit:
                self.edit['/tracks']['tracks'][0]['releases'][0]['releaseNotes'][0]['text'] = 'Unexpected'
            return {'image': {'sha256': '99' * 32} if self.bad_upload_hash else row}
        raise AssertionError((method, resource))

    def commits(self):
        return [(method, path) for method, path, _, _ in self.calls if ':commit' in path]


class DefaultListingTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for locale in listing.LOCALES:
            folder = self.root / 'listings' / locale
            folder.mkdir(parents=True)
            for name, value in zip(listing.TEXT_FILES, ('Almanac', 'Dates', f'Full description for {locale}')):
                (folder / name).write_text(value, encoding='utf-8')
            for name, width, height, color, count in (
                ('icon', 512, 512, 6, 1),
                ('feature-graphic', 1024, 500, 2, 1),
                ('phone-screenshots', 1080, 1920, 2, 2),
            ):
                images = folder / 'graphics' / name
                images.mkdir(parents=True)
                for index in range(count):
                    header = b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR' + struct.pack('>IIBB', width, height, 8, color)
                    (images / f'{index}.png').write_bytes(header + locale.encode() + bytes([index]))
        self.approved = listing.plan(self.root)
        self.plan_digest = listing.digest(listing.plan_bytes(self.root))
        self.play = Play(self.approved)
        for name, options in (
            ('request_json', {'side_effect': self.play}),
            ('load_service', {'return_value': {}}),
            ('access_token', {'return_value': 'fake'}),
        ):
            patcher = mock.patch.object(listing.play_api, name, **options)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_listing(self, *, cli=False, operation=None, options=()):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            if cli:
                mode = [operation] if operation is not None else []
                listing.main(['apply', 'ignored', PACKAGE, '1', BUNDLE, str(self.root),
                              self.plan_digest, 'completed', *mode, *options])
            else:
                listing.run('ignored', PACKAGE, '1', BUNDLE, self.root, self.plan_digest, 'completed',
                            operation=operation or 'save', replace_graphics=listing.REPLACE_GRAPHICS in options)
        return output.getvalue()

    def committed_hashes(self, locale, image_type):
        return [listing.play_api.sha256_hex(row['sha256'])
                for row in self.play.committed.get(f'/listings/{locale}/{image_type}', {}).get('images', [])]

    def approved_hashes(self, locale, image_type):
        return [asset['sha256'] for asset in self.approved['images'][locale][image_type]]

    def test_plan_requires_all_locales_and_all_asset_groups(self):
        self.assertEqual(list(self.approved['listings']), list(listing.LOCALES))
        self.assertEqual(sum(len(assets) for groups in self.approved['images'].values()
                             for assets in groups.values()), 12)
        self.assertEqual(listing.plan_bytes(self.root), listing.plan_bytes(self.root))
        icon = self.root / 'listings/zh-CN/graphics/icon/0.png'
        icon.unlink()
        with self.assertRaisesRegex(SystemExit, 'one icon.*zh-CN'):
            listing.plan(self.root)

    def test_saves_only_approved_listing_fields_and_appends_missing_images(self):
        original = copy.deepcopy(self.play.committed)
        self.run_listing()
        committed = self.play.committed
        for path in ('/details', '/tracks', '/tracks/internal', '/bundles', '/apks',
                     '/listings/fr-FR/phoneScreenshots', '/listings/en-US/wearScreenshots'):
            self.assertEqual(committed[path], original[path])
        for row in original['/listings']['listings']:
            locale = row['language']
            self.assertIn({**row, **self.approved['listings'].get(locale, {})}, committed['/listings']['listings'])
        self.assertIn({'language': 'zh-CN', **self.approved['listings']['zh-CN']}, committed['/listings']['listings'])
        for locale, image_types in self.approved['images'].items():
            for kind, assets in image_types.items():
                actual = committed[f'/listings/{locale}/{kind}']['images']
                self.assertEqual([listing.play_api.sha256_hex(row['sha256']) for row in actual],
                                 [asset['sha256'] for asset in assets])
        self.assertEqual(sum('?uploadType=media' in path for _, path, _, _ in self.play.calls), 10)
        self.assertEqual(self.play.commits(), [('POST', '/edits/test-edit:commit' + listing.SAVE_QUERY)])
        self.assertEqual(sum(path == '/edits' for _, path, _, _ in self.play.calls), 2)
        self.assertIsNone(self.play.edit)

    def test_existing_matching_metadata_is_a_noop(self):
        self.run_listing()
        self.play.calls.clear()
        self.run_listing()
        self.assertFalse(any(method in {'PATCH', 'PUT'} or '?uploadType=media' in path
                             or ':validate' in path or ':commit' in path for method, path, _, _ in self.play.calls))
        self.assertIsNone(self.play.edit)

    def test_explicit_submit_uses_guarded_review_commit_and_verifies_readback(self):
        self.play.committed['/tracks']['tracks'].append({
            'track': 'alpha', 'releases': [{'versionCodes': ['1'], 'status': 'draft'}],
        })
        original = copy.deepcopy(self.play.committed)
        output = self.run_listing(cli=True, operation='submit')
        commit_path = '/edits/test-edit:commit?changesInReviewBehavior=ERROR_IF_IN_REVIEW'
        self.assertEqual(self.play.commits(), [('POST', commit_path)])
        self.assertIn('Play Default listing review submission accepted.', output)
        self.assertRegex(output, r'Play Default listing readback verified: .*Internal completed versionCode 1')
        self.assertNotIn('save-only commit accepted', output)
        self.assertEqual(sum(path == '/edits' for _, path, _, _ in self.play.calls), 2)
        for path in ('/details', '/tracks', '/tracks/internal', '/bundles', '/apks'):
            self.assertEqual(self.play.committed[path], original[path])
        self.assertIsNone(self.play.edit)

    def test_submit_matching_saved_metadata_does_not_send_other_queued_changes(self):
        self.run_listing()
        self.play.calls.clear()
        output = self.run_listing(cli=True, operation='submit')
        self.assertIn('Play Default listing review submission skipped: no approved listing changes.', output)
        self.assertNotIn('review submission accepted', output)
        self.assertEqual(self.play.commits(), [])
        self.assertFalse(any(':validate' in path for _, path, _, _ in self.play.calls))
        self.assertIsNone(self.play.edit)

    def test_refused_review_does_not_retry_or_switch_to_save(self):
        for response, reason in (
            ({'error': {'details': [{'reason': 'CHANGES_ALREADY_IN_REVIEW'}]}}, 'changes_already_in_review'),
            ({'error': {'message': 'Changes cannot be sent for review automatically. Please set '
                                   'changesNotSentForReview to true.'}}, 'review_must_be_sent_from_console'),
            ({'error': {'message': 'The privacy policy and Data safety form are required.'}},
             'legal_declaration_required'),
        ):
            with self.subTest(reason=reason):
                original = copy.deepcopy(self.play.committed)
                self.play.calls.clear()
                self.play.commit_error = json.dumps(response)
                with self.assertRaisesRegex(SystemExit,
                                            f'review submission unconfirmed: HTTP 400, reason={reason}'):
                    self.run_listing(cli=True, operation='submit')
                self.assertEqual(self.play.commits(), [('POST', '/edits/test-edit:commit' + listing.SUBMIT_QUERY)])
                self.assertEqual(self.play.calls[-1][:2], ('DELETE', '/edits/test-edit'))
                self.assertEqual(self.play.committed, original)
                self.assertIsNone(self.play.edit)

    def test_unknown_review_operation_fails_before_the_api(self):
        with self.assertRaisesRegex(SystemExit, 'operation must be save or submit'):
            self.run_listing(cli=True, operation='publish')
        self.assertEqual(self.play.calls, [])

    def test_rejected_save_discards_edit_without_retrying_or_echoing_response(self):
        for response, reason in (
            ({'error': {'message': 'The query parameter changesNotSentForReview must not be set. '
                                   'Changes are sent for review automatically.'}}, 'save_without_review_not_allowed'),
            ({'error': {'details': [{'reason': 'CHANGES_ALREADY_IN_REVIEW'}]}}, 'changes_already_in_review'),
            ({'error': {'message': 'private-response'}}, 'unknown'),
        ):
            with self.subTest(reason=reason):
                original = copy.deepcopy(self.play.committed)
                self.play.calls.clear()
                self.play.commit_error = json.dumps(response)
                with self.assertRaisesRegex(SystemExit, f'HTTP 400, reason={reason}') as failure:
                    self.run_listing(cli=True)
                self.assertNotIn('private-response', str(failure.exception))
                self.assertEqual(self.play.commits(), [('POST', '/edits/test-edit:commit' + listing.SAVE_QUERY)])
                self.assertEqual([call[:2] for call in self.play.calls[-2:]],
                                 [('POST', '/edits/test-edit:commit' + listing.SAVE_QUERY),
                                  ('DELETE', '/edits/test-edit')])
                self.assertEqual(self.play.committed, original)
                self.assertIsNone(self.play.edit)

    def test_preserves_nonmatching_or_out_of_order_images_without_writes(self):
        path = '/listings/zh-TW/phoneScreenshots'
        second = self.approved['images']['zh-TW']['phoneScreenshots'][1]['sha256']
        self.play.committed[path]['images'] = [{'sha256': second}]
        with self.assertRaisesRegex(SystemExit, 'differs in content or order'):
            self.run_listing()
        self.assertEqual(self.play.committed[path]['images'], [{'sha256': second}])
        self.assertFalse(any('/listings/' in path and method != 'GET' for method, path, _, _ in self.play.calls))
        self.assertEqual(self.play.commits(), [])

    def test_replace_graphics_replaces_differing_sets_and_keeps_matching_ones(self):
        self.run_listing()
        self.play.committed['/listings/zh-TW/phoneScreenshots']['images'] = [{'sha256': 'cc' * 32}] * 2
        self.play.committed['/listings/en-US/featureGraphic']['images'] = [{'sha256': 'ce' * 32}]
        original = copy.deepcopy(self.play.committed)
        self.play.calls.clear()
        output = self.run_listing(cli=True, operation='submit', options=[listing.REPLACE_GRAPHICS])
        deletes = [path for method, path, _, _ in self.play.calls
                   if method == 'DELETE' and '/listings/' in path]
        self.assertCountEqual(deletes, ['/edits/test-edit/listings/en-US/featureGraphic',
                                        '/edits/test-edit/listings/zh-TW/phoneScreenshots'])
        self.assertEqual(sum('?uploadType=media' in path for _, path, _, _ in self.play.calls), 3)
        self.assertIn('2 image sets replaced', output)
        self.assertIn('Play Default listing review submission accepted.', output)
        self.assertRegex(output, r'Play Default listing readback verified: ')
        for locale in listing.LOCALES:
            for image_type in listing.IMAGE_TYPES.values():
                self.assertEqual(self.committed_hashes(locale, image_type), self.approved_hashes(locale, image_type))
        for path in ('/details', '/tracks', '/tracks/internal', '/bundles', '/apks', '/listings',
                     '/listings/fr-FR/phoneScreenshots', '/listings/en-US/wearScreenshots'):
            self.assertEqual(self.play.committed[path], original[path])
        self.assertEqual(self.play.commits(), [('POST', '/edits/test-edit:commit' + listing.SUBMIT_QUERY)])
        self.assertIsNone(self.play.edit)

    def test_replace_graphics_still_preserves_a_differing_icon(self):
        self.run_listing()
        self.play.committed['/listings/zh-CN/icon']['images'] = [{'sha256': 'cd' * 32}]
        self.play.committed['/listings/zh-TW/phoneScreenshots']['images'] = [{'sha256': 'cc' * 32}]
        original = copy.deepcopy(self.play.committed)
        self.play.calls.clear()
        with self.assertRaisesRegex(SystemExit, 'Existing Play icon for zh-CN differs'):
            self.run_listing(options=[listing.REPLACE_GRAPHICS])
        self.assertFalse(any('/listings/' in path and method != 'GET' for method, path, _, _ in self.play.calls))
        self.assertEqual(self.play.commits(), [])
        self.assertEqual(self.play.committed, original)
        self.assertIsNone(self.play.edit)

    def test_replace_graphics_with_matching_images_is_a_noop(self):
        self.run_listing()
        self.play.calls.clear()
        output = self.run_listing(cli=True, operation='submit', options=[listing.REPLACE_GRAPHICS])
        self.assertIn('review submission skipped: no approved listing changes', output)
        self.assertFalse(any(method != 'GET' and '/listings/' in path for method, path, _, _ in self.play.calls))
        self.assertEqual(self.play.commits(), [])

    def test_unknown_cli_option_fails_before_the_api(self):
        for options in (['replace-icons'], [listing.REPLACE_GRAPHICS, 'extra']):
            with self.subTest(options=options):
                with self.assertRaisesRegex(SystemExit, 'Use plan METADATA_ROOT or apply'):
                    self.run_listing(cli=True, operation='submit', options=options)
        self.assertEqual(self.play.calls, [])

    def test_unapproved_default_or_bundle_stops_before_writes(self):
        with self.subTest('default language'):
            self.play.committed['/details']['defaultLanguage'] = 'fr-FR'
            with self.assertRaisesRegex(SystemExit, 'Default store listing language'):
                self.run_listing()
        with self.subTest('release bundle'):
            self.play.committed['/details']['defaultLanguage'] = 'zh-TW'
            self.play.committed['/bundles']['bundles'][0]['sha256'] = '95' * 32
            with self.assertRaisesRegex(SystemExit, 'SHA-256'):
                self.run_listing()
        self.assertFalse(any('/listings/' in path and method != 'GET' for method, path, _, _ in self.play.calls))
        self.assertEqual(self.play.commits(), [])

    def test_changed_approved_inputs_fail_before_the_api(self):
        (self.root / 'listings/en-US/title.txt').write_text('Changed', encoding='utf-8')
        with self.assertRaisesRegex(SystemExit, 'differ from the approved plan'):
            self.run_listing()
        self.assertEqual(self.play.calls, [])

    def test_precommit_guard_detects_unrelated_release_change(self):
        self.play.change_release_in_edit = True
        with self.assertRaisesRegex(SystemExit, 'changed within the listing edit'):
            self.run_listing()
        self.assertEqual(self.play.commits(), [])
        self.assertIsNone(self.play.edit)

    def test_rejects_an_upload_hash_mismatch(self):
        self.play.bad_upload_hash = True
        with self.assertRaisesRegex(SystemExit, 'different SHA-256'):
            self.run_listing()
        self.assertEqual(self.play.commits(), [])
        self.assertIsNone(self.play.edit)

    def test_readback_failure_does_not_retry_the_accepted_commit(self):
        self.play.change_contact_after_save = True
        with self.assertRaisesRegex(SystemExit, 'readback details'):
            self.run_listing()
        self.assertEqual(len(self.play.commits()), 1)
        self.assertIsNone(self.play.edit)

    def test_accepted_submission_reports_readback_failure_without_retry(self):
        self.play.change_contact_after_save = True
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            with self.assertRaisesRegex(SystemExit, 'readback details'):
                listing.run('ignored', PACKAGE, '1', BUNDLE, self.root, self.plan_digest, 'completed', 'submit')
        self.assertIn('Play Default listing review submission accepted.', output.getvalue())
        self.assertNotIn('Play Default listing readback verified:', output.getvalue())
        self.assertEqual(self.play.commits(), [('POST', '/edits/test-edit:commit' + listing.SUBMIT_QUERY)])
        self.assertIsNone(self.play.edit)

    def test_masks_api_error_during_preflight_in_cli(self):
        self.play.get_error = '/details'
        with self.assertRaisesRegex(SystemExit, 'operation stopped: HTTP 403, reason=unknown') as failure:
            self.run_listing(cli=True)
        self.assertNotIn('private-response', str(failure.exception))
        self.assertEqual(self.play.commits(), [])


if __name__ == '__main__':
    unittest.main()
