"""The store listing that a release sends with its bundle: text always, images only where Google Play has others."""

import base64
import contextlib
import hashlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'resources/play'))
import play_api  # noqa: E402
import play_upload  # noqa: E402

EDIT = '/edits/edit-1/listings/'


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Play:
    """The image sets of one edit, by language and type."""

    def __init__(self, images):
        self.images, self.calls = {key: list(value) for key, value in images.items()}, []

    def request(self, method, url, token=None, data=None, content_type='application/json', timeout=300):
        path = url.split(EDIT)[1]
        self.calls.append((method, path))
        key = path.split('?')[0]
        if method == 'PUT':
            return {}
        if method == 'GET':
            rows = [{'sha256': base64.b64encode(bytes.fromhex(sha(data))).decode()} for data in self.images.get(key, [])]
            return {'images': rows} if rows else {}
        if method == 'DELETE':
            self.images[key] = []
            return {}
        self.images.setdefault(key, []).append(data)
        return {'image': {'sha256': sha(data)}}


class ReleaseListingTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.wanted = {}
        for language in ('en-US', 'zh-TW'):
            directory = self.root / 'listings' / language
            directory.mkdir(parents=True)
            for name in ('title', 'short-description', 'full-description'):
                (directory / f'{name}.txt').write_text(f'{name} {language}')
            for local, kind, names in (('feature-graphic', 'featureGraphic', ('feature.png',)),
                                       ('phone-screenshots', 'phoneScreenshots', ('1.png', '2.png', '3.png'))):
                graphics = directory / 'graphics' / local
                graphics.mkdir(parents=True)
                for name in names:
                    (graphics / name).write_bytes(f'{language} {kind} {name}'.encode())
                self.wanted[f'{language}/{kind}'] = [(graphics / name).read_bytes() for name in names]

    def sync(self, images):
        play = Play(images)
        with mock.patch.object(play_api, 'request_json', play.request), contextlib.redirect_stdout(io.StringIO()):
            play_upload.sync_listing_metadata('token', 'com.example.app', 'edit-1', str(self.root))
        self.assertEqual(self.wanted, {key: value for key, value in play.images.items() if key in self.wanted})
        return [call for call in play.calls if call[0] in ('DELETE', 'POST')], play

    def test_images_that_play_has_are_not_sent_again(self):
        writes, play = self.sync(self.wanted)
        self.assertEqual([], writes)
        self.assertEqual(['en-US', 'zh-TW'], [path for method, path in play.calls if method == 'PUT'], 'The text is sent as before')

    def test_only_a_set_that_differs_is_replaced(self):
        for name, other in {
            'another image': lambda images: [b'old', *images[1:]],
            'another order': lambda images: images[::-1],
            'one missing': lambda images: images[:-1],
            'one too many': lambda images: [*images, b'extra'],
        }.items():
            with self.subTest(name):
                key = 'zh-TW/phoneScreenshots'
                writes, _ = self.sync({**self.wanted, key: other(self.wanted[key])})
                self.assertEqual([('DELETE', key)] + [('POST', key + '?uploadType=media')] * 3, writes)

    def test_a_new_language_gets_all_its_images(self):
        writes, _ = self.sync({key: value for key, value in self.wanted.items() if key.startswith('en-US')})
        self.assertEqual([('POST', 'zh-TW/featureGraphic?uploadType=media')] + [('POST', 'zh-TW/phoneScreenshots?uploadType=media')] * 3, writes)


if __name__ == '__main__':
    unittest.main()
