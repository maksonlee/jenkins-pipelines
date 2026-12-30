"""Offline tests of the static-site release helper: temporary directories and the local rsync, no SSH or sudo."""

import json
import tarfile
import tempfile
import unittest
import importlib.util
from pathlib import Path
from unittest.mock import patch

_SPEC = importlib.util.spec_from_file_location(
    'static_site_release', Path(__file__).resolve().parents[2] / 'resources/web/static_site_release.py')
ops = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(ops)

COMMIT = 'a' * 40


class ReleaseOpsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.live = self.base / 'share-notes'
        self.site(self.live, '1.0.0', 'old')
        (self.live / 'removed-in-new.js').write_text('old only\n')
        self.origin = ops.Origin('share-notes', self.live, self.base / 'releases', self.base / 'lock', privileged=False)

    def site(self, tree, version, marker, worker_version='2429919810'):
        (tree / 'assets').mkdir(parents=True)
        for name in ops.SITES['share-notes']['required']:
            (tree / name).write_text(f'{name} {marker}\n')
        (tree / 'version.json').write_text(json.dumps({'version': version, 'build_number': '7'}))
        (tree / 'assets/font.otf').write_text(f'font {marker}\n')
        # As Flutter writes it: a random serviceWorkerVersion on every build.
        (tree / 'flutter_bootstrap.js').write_text(
            f'/* {marker} */\n_flutter.loader.load({{\n  serviceWorkerSettings: {{\n'
            f'    serviceWorkerVersion: "{worker_version}" /* deprecated */\n  }}\n}});\n')
        return tree

    def packaged(self, name='new', version='1.1.0'):
        output = self.base / f'out-{name}'
        candidate = ops.package('share-notes', self.site(self.base / f'tree-{name}', version, name), COMMIT, output)
        return candidate, output / 'site-release.tar.gz'

    def stage(self, candidate, archive):
        return self.origin.stage(candidate['releaseId'], COMMIT, archive, candidate['archiveSha256'])

    def test_package_names_the_commit_content_and_version(self):
        first, _ = self.packaged()
        again, _ = self.packaged(name='again')
        self.assertRegex(first['releaseId'], ops.RELEASE_ID)
        self.assertTrue(first['releaseId'].startswith(COMMIT[:12]))
        self.assertNotEqual(first['releaseId'], again['releaseId'])
        self.assertEqual(first['version'], '1.1.0+7')
        tree = self.site(self.base / 'tree-short', '1.1.0', 'x')
        (tree / 'main.dart.js').unlink()
        with self.assertRaisesRegex(ops.ReleaseError, 'no main.dart.js'):
            ops.package('share-notes', tree, COMMIT, self.base / 'out-short')

    def test_two_flutter_builds_of_one_commit_get_one_release_id(self):
        first = ops.package('share-notes', self.site(self.base / 'build-1', '1.1.0', 'same', '2429919810'), COMMIT,
                            self.base / 'out-build-1')
        second = ops.package('share-notes', self.site(self.base / 'build-2', '1.1.0', 'same', '87613'), COMMIT,
                             self.base / 'out-build-2')
        self.assertEqual(first['releaseId'], second['releaseId'])
        pinned = (self.base / 'build-1/flutter_bootstrap.js').read_text()
        self.assertEqual(pinned, (self.base / 'build-2/flutter_bootstrap.js').read_text())
        self.assertNotIn('2429919810', pinned)
        self.assertRegex(pinned, r'serviceWorkerVersion: "[0-9]{1,10}" /\* deprecated \*/')
        # the packaged archive carries the pinned file
        with tarfile.open(self.base / 'out-build-1/site-release.tar.gz') as tar:
            self.assertEqual(tar.extractfile('./flutter_bootstrap.js').read().decode(), pinned)

    def test_the_pinned_service_worker_version_follows_the_app(self):
        same = ops.pin_service_worker_version(self.site(self.base / 'app-1', '1.1.0', 'one'))
        other = ops.pin_service_worker_version(self.site(self.base / 'app-2', '1.1.0', 'two'))
        self.assertNotEqual(same, other)
        tree = self.site(self.base / 'no-worker', '1.1.0', 'x')
        (tree / 'flutter_bootstrap.js').write_text('_flutter.loader.load();\n')
        self.assertIsNone(ops.pin_service_worker_version(tree))
        self.assertEqual((tree / 'flutter_bootstrap.js').read_text(), '_flutter.loader.load();\n')
        (tree / 'flutter_bootstrap.js').write_text('serviceWorkerVersion: "1" serviceWorkerVersion: "2"\n')
        with self.assertRaisesRegex(ops.ReleaseError, 'at most one serviceWorkerVersion'):
            ops.pin_service_worker_version(tree)

    def test_a_site_without_a_version_file_is_named_by_its_content(self):
        tree = self.base / 'reader'
        tree.mkdir()
        for name in ops.SITES['readerplay']['required']:
            (tree / name).write_text(name)
        candidate = ops.package('readerplay', tree, COMMIT, self.base / 'out-reader')
        self.assertEqual(candidate['version'], 'content-' + candidate['releaseId'].split('-')[1])
        with self.assertRaisesRegex(ops.ReleaseError, 'Unknown site'):
            ops.package('elsewhere', tree, COMMIT, self.base / 'out-reader')

    def test_stage_leaves_the_live_site_alone(self):
        before = ops.tree_manifest(self.live)
        candidate, archive = self.packaged()
        receipt = self.stage(candidate, archive)
        self.assertEqual((receipt['state'], receipt['liveVersion']), ('staged', '1.0.0+7'))
        self.assertEqual(ops.tree_manifest(self.live), before)
        self.assertEqual(self.origin.status()['staged'], [candidate['releaseId']])
        self.assertEqual(self.stage(candidate, archive)['state'], 'already-staged')

    def test_stage_refuses_wrong_or_unsafe_archives(self):
        candidate, archive = self.packaged()
        with self.assertRaisesRegex(ops.ReleaseError, 'SHA-256 mismatch'):
            self.origin.stage(candidate['releaseId'], COMMIT, archive, '0' * 64)
        with self.assertRaisesRegex(ops.ReleaseError, 'differ from the release ID'):
            self.origin.stage('a' * 12 + '-' + 'b' * 12, COMMIT, archive, candidate['archiveSha256'])
        with self.assertRaisesRegex(ops.ReleaseError, 'Invalid release ID'):
            self.origin.stage('../x', COMMIT, archive, candidate['archiveSha256'])
        bad = self.base / 'bad.tar.gz'
        with tarfile.open(bad, 'w:gz') as tar:
            tar.add(self.base / 'tree-new', arcname='.')
            link = tarfile.TarInfo('./escape')
            link.type, link.linkname = tarfile.SYMTYPE, '/etc'
            tar.addfile(link)
        with self.assertRaisesRegex(ops.ReleaseError, 'Unsupported entry'):
            self.origin.stage(candidate['releaseId'], COMMIT, bad, ops.file_digest(bad))
        self.assertEqual(self.origin.status()['staged'], [])

    def test_activate_replaces_the_site_and_rollback_restores_every_file(self):
        before = ops.tree_manifest(self.live)
        candidate, archive = self.packaged()
        with self.assertRaisesRegex(ops.ReleaseError, 'not staged'):
            self.origin.activate(candidate['releaseId'], COMMIT)
        self.stage(candidate, archive)
        receipt = self.origin.activate(candidate['releaseId'], COMMIT)
        self.assertEqual((receipt['state'], receipt['previousVersion']), ('activated', '1.0.0+7'))
        self.assertEqual(ops.release_id(COMMIT, ops.tree_manifest(self.live)), candidate['releaseId'])
        self.assertFalse((self.live / 'removed-in-new.js').exists())
        self.assertEqual(self.origin.activate(candidate['releaseId'], COMMIT)['state'], 'unchanged')
        self.assertEqual(self.origin.rollback(candidate['releaseId'], COMMIT)['state'], 'rolled-back')
        self.assertEqual(ops.tree_manifest(self.live), before)
        self.assertEqual(self.origin.rollback(candidate['releaseId'], COMMIT)['state'], 'not-needed')

    def test_old_staged_releases_are_pruned_but_never_the_live_one(self):
        import os as _os
        staged = []
        for index in range(7):
            candidate, archive = self.packaged(name=f'r{index}', version=f'1.{index}.0')
            self.stage(candidate, archive)
            if index == 0:
                self.origin.activate(candidate['releaseId'], COMMIT)   # the oldest one is live
            _os.utime(self.base / 'releases' / candidate['releaseId'], (1_000_000 + index, 1_000_000 + index))
            staged.append(candidate)
        newest, archive = self.packaged(name='newest', version='2.0.0')
        receipt = self.stage(newest, archive)
        # Kept: the live release, the one just staged and the newest five others; r1 is the one that goes.
        self.assertEqual(receipt['pruned'], [staged[1]['releaseId']])
        self.assertEqual(self.origin.status()['staged'],
                         sorted([newest['releaseId'], staged[0]['releaseId']] + [c['releaseId'] for c in staged[2:]]))
        self.assertEqual(self.origin.rollback(staged[0]['releaseId'], COMMIT)['state'], 'rolled-back')

    def test_rollback_refuses_when_something_else_is_live(self):
        candidate, archive = self.packaged()
        self.stage(candidate, archive)
        self.origin.activate(candidate['releaseId'], COMMIT)
        (self.live / 'index.html').write_text('a later deployment\n')
        with self.assertRaisesRegex(ops.ReleaseError, 'no longer belongs'):
            self.origin.rollback(candidate['releaseId'], COMMIT)
        self.assertEqual((self.live / 'index.html').read_text(), 'a later deployment\n')

    def test_a_failed_sync_restores_the_previous_site(self):
        before = ops.tree_manifest(self.live)
        candidate, archive = self.packaged()
        self.stage(candidate, archive)
        calls = []

        def flaky(command, **options):
            calls.append(command)
            if len(calls) == 2:  # the sync of the release into the live directory
                (self.live / 'index.html').write_text('half written\n')
                raise ops.ReleaseError('rsync failed')
            return ops.run(command, **options)
        self.origin.run = flaky
        with self.assertRaisesRegex(ops.ReleaseError, 'rsync failed'):
            self.origin.activate(candidate['releaseId'], COMMIT)
        self.assertEqual(ops.tree_manifest(self.live), before)

    def test_activate_refuses_a_release_modified_after_staging_and_a_held_lock(self):
        candidate, archive = self.packaged()
        self.stage(candidate, archive)
        with self.origin.locked():
            with self.assertRaisesRegex(ops.ReleaseError, 'holds the lock'):
                self.origin.activate(candidate['releaseId'], COMMIT)
        (self.base / 'releases' / candidate['releaseId'] / 'site/index.html').write_text('tampered\n')
        with self.assertRaisesRegex(ops.ReleaseError, 'differ from the release ID'):
            self.origin.activate(candidate['releaseId'], COMMIT)
        self.assertEqual(ops.version_of(self.live), '1.0.0+7')



class CalvinleeSiteTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.live = self.base / 'calvinlee'
        self.live.mkdir()
        (self.live / 'index.html').write_text('Previous home page\n')
        (self.live / '.gitignore').write_text('local\n')
        (self.live / 'README.md').write_text('Previous checkout\n')
        self.origin = ops.Origin('calvinlee-portal', self.live, self.base / 'releases', self.base / 'lock', privileged=False)

        self.tree = self.base / 'public'
        for name in ('404.html', 'index.html', 'robots.txt', 'sitemap.xml', 'works/index.html', 'assets/styles.css'):
            path = self.tree / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f'Public {name}\n')

    def test_public_release_replaces_the_live_tree_and_rollback_restores_legacy_files(self):
        before = ops.tree_manifest(self.live)
        output = self.base / 'output'
        candidate = ops.package('calvinlee-portal', self.tree, COMMIT, output)
        identifier = candidate['releaseId']
        status = self.origin.status()
        self.assertEqual(status, {'liveContent': ops.content_id(before),
                                  'liveVersion': 'content-' + ops.content_id(before), 'staged': []})
        staged = self.origin.stage(identifier, COMMIT, output / 'site-release.tar.gz', candidate['archiveSha256'])
        self.assertEqual(staged['state'], 'staged')
        self.assertEqual(ops.tree_manifest(self.live), before)
        activated = self.origin.activate(identifier, COMMIT)
        self.assertEqual(activated['state'], 'activated')
        self.assertEqual(ops.tree_manifest(self.live), ops.tree_manifest(self.tree))
        self.assertEqual(self.origin.status()['liveVersion'], candidate['version'])
        self.assertEqual(self.origin.rollback(identifier, COMMIT)['state'], 'rolled-back')
        self.assertEqual(ops.tree_manifest(self.live), before)

    def test_non_public_files_are_refused_both_at_packaging_and_at_the_origin(self):
        (self.tree / 'README.md').write_text('Private content\n')
        before = ops.tree_manifest(self.live)
        with self.assertRaisesRegex(ops.ReleaseError, 'Non-public file in release'):
            ops.package('calvinlee-portal', self.tree, COMMIT, self.base / 'output')

        archive = self.base / 'site-release.tar.gz'
        with tarfile.open(archive, 'w:gz') as tar:
            tar.add(self.tree, arcname='.')
        identifier = ops.release_id(COMMIT, ops.tree_manifest(self.tree))
        with self.assertRaisesRegex(ops.ReleaseError, 'Non-public file in release'):
            self.origin.stage(identifier, COMMIT, archive, ops.file_digest(archive))
        self.assertEqual(self.origin.status()['staged'], [])
        self.assertEqual(ops.tree_manifest(self.live), before)


class DocumentationSiteTest(unittest.TestCase):
    SETUP_SCRIPT = 'cloud-spend/cloud_spend_setup.py'

    def site(self, tree):
        for name in ops.SITES['maksonlee-docs']['required']:
            path = tree / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(f'Public {name}\n'.encode())
        return tree

    def test_docs_origin_uses_a_link_into_the_release_store(self):
        origin = ops.Origin('maksonlee-docs')
        self.assertTrue(origin.link)
        self.assertEqual(origin.live, Path('/var/www/maksonlee-docs/current'))
        self.assertEqual(origin.store, Path('/var/www/maksonlee-docs/releases'))
        self.assertEqual(origin.owner, 'root:root')

    def test_package_and_origin_reject_a_changed_setup_script(self):
        pin = ops.SITES['maksonlee-docs']['requiredDigests']
        self.assertEqual(pin, {
            self.SETUP_SCRIPT: 'ad130664d0254e50b2c1c10da4f22babca5c37d363a590afc952734aa50bee52',
        })
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            candidate = root / 'candidate'
            tree = self.site(candidate / 'site')
            script = tree / self.SETUP_SCRIPT
            digest = ops.file_digest(script)
            script.write_bytes(script.read_bytes().replace(b'\n', b'\r\n'))
            identifier = ops.release_id(COMMIT, ops.tree_manifest(tree))
            origin = ops.Origin('maksonlee-docs', root / 'current', root / 'releases', root / 'lock',
                                privileged=False)
            with patch.dict(pin, {self.SETUP_SCRIPT: digest}):
                with self.assertRaisesRegex(ops.ReleaseError, 'does not match the reviewed SHA-256'):
                    ops.package('maksonlee-docs', tree, COMMIT, root / 'output')
                with self.assertRaisesRegex(ops.ReleaseError, 'does not match the reviewed SHA-256'):
                    origin.verify(candidate, identifier, COMMIT)

    def test_package_refuses_a_missing_documentation_file(self):
        expected = (
            'veil/zh-Hant/index.html',
            'cloud-spend/index.html',
            'cloud-spend/zh-Hant/index.html',
            'cloud-spend/guide.css',
            'cloud-spend/icon.png',
            'cloud-spend/copy.js',
            self.SETUP_SCRIPT,
        )
        settings = ops.SITES['maksonlee-docs']
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tree = self.site(root / 'public')
            digest = ops.file_digest(tree / self.SETUP_SCRIPT)
            with patch.dict(settings['requiredDigests'], {self.SETUP_SCRIPT: digest}):
                ops.package('maksonlee-docs', tree, COMMIT, root / 'output')
                for name in expected:
                    with self.subTest(missing=name):
                        self.assertIn(name, settings['required'])
                        path = tree / name
                        fixture = path.read_bytes()
                        path.unlink()
                        with self.assertRaises(ops.ReleaseError) as failure:
                            ops.package('maksonlee-docs', tree, COMMIT, root / 'missing')
                        self.assertEqual(str(failure.exception), f'The release has no {name}')
                        path.write_bytes(fixture)


class LinkedSiteTest(unittest.TestCase):
    """typing-practice: nginx serves the link `current`, which first points at a release deployed by hand."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name).resolve()
        self.store = self.base / 'releases'
        self.manual = self.site(self.store / 'd946db018545b0004a38', 'manual')
        self.live = self.base / 'current'
        self.live.symlink_to(self.manual, target_is_directory=True)
        self.origin = ops.Origin('typing-practice', self.live, self.store, self.base / 'lock', privileged=False)

    def site(self, tree, marker):
        (tree / 'assets').mkdir(parents=True)
        for name in ops.SITES['typing-practice']['required']:
            (tree / name).parent.mkdir(parents=True, exist_ok=True)
            (tree / name).write_text(f'{name} {marker}\n')
        (tree / f'assets/index-{marker}.js').write_text(f'app {marker}\n')
        return tree

    def staged(self, name):
        output = self.base / f'out-{name}'
        candidate = ops.package('typing-practice', self.site(self.base / f'tree-{name}', name), COMMIT, output)
        receipt = self.origin.stage(candidate['releaseId'], COMMIT, output / 'site-release.tar.gz',
                                    candidate['archiveSha256'])
        self.assertEqual(receipt['state'], 'staged')
        return candidate['releaseId']

    def test_status_names_the_release_the_link_points_at(self):
        status = self.origin.status()
        self.assertEqual((status['liveRelease'], status['staged']), ('d946db018545b0004a38', []))
        self.assertEqual(status['liveContent'], ops.content_id(ops.tree_manifest(self.manual)))
        self.assertTrue(status['liveVersion'].startswith('content-'))

    def test_activate_points_the_link_at_the_release_and_rollback_points_it_back(self):
        release = self.staged('new')
        self.assertEqual(self.live.resolve(), self.manual)
        receipt = self.origin.activate(release, COMMIT)
        self.assertEqual((receipt['state'], receipt['previousRelease']), ('activated', 'd946db018545b0004a38'))
        self.assertTrue(self.live.is_symlink())
        self.assertEqual(self.live.resolve(), self.store / release / 'site')
        self.assertEqual(self.origin.status()['liveRelease'], release)
        self.assertEqual(self.origin.activate(release, COMMIT)['state'], 'unchanged')
        self.assertEqual(self.origin.rollback(release, COMMIT)['state'], 'rolled-back')
        self.assertEqual(self.live.resolve(), self.manual)
        self.assertEqual(self.origin.rollback(release, COMMIT)['state'], 'not-needed')
        self.assertEqual(sorted(p.name for p in self.base.iterdir()), ['current', 'lock', 'out-new', 'releases', 'tree-new'])

    def test_rollback_refuses_when_something_else_is_live(self):
        first, second = self.staged('first'), self.staged('second')
        self.origin.activate(first, COMMIT)
        self.origin.activate(second, COMMIT)
        with self.assertRaisesRegex(ops.ReleaseError, 'no longer belongs'):
            self.origin.rollback(first, COMMIT)
        self.assertEqual(self.live.resolve(), self.store / second / 'site')
        self.assertEqual(self.origin.rollback(second, COMMIT)['state'], 'rolled-back')
        self.assertEqual(self.live.resolve(), self.store / first / 'site')
        with self.assertRaisesRegex(ops.ReleaseError, 'kept no record'):
            self.origin.rollback(self.staged('never-live'), COMMIT)

    def test_pruning_keeps_the_live_release_and_its_rollback_target(self):
        import os as _os
        releases = []
        for index in range(9):
            releases.append(self.staged(f'r{index}'))
            _os.utime(self.store / releases[-1], (1_000_000 + index, 1_000_000 + index))
            if index < 2:
                self.origin.activate(releases[-1], COMMIT)   # r1 is live and would roll back to r0, the oldest
        # Kept: r1, r0, r8 just staged, the five newest others (r3 to r7) and the release deployed by hand.
        self.assertEqual(sorted(p.name for p in self.store.iterdir()),
                         sorted(['d946db018545b0004a38', releases[0], releases[1]] + releases[3:]))
        self.assertEqual(self.origin.rollback(releases[1], COMMIT)['state'], 'rolled-back')
        self.assertEqual(self.live.resolve(), self.store / releases[0] / 'site')

    def test_a_link_outside_the_releases_or_a_missing_link_is_refused(self):
        outside = self.site(self.base / 'elsewhere', 'outside')
        self.live.unlink()
        self.live.symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ops.ReleaseError, 'outside the releases'):
            self.origin.status()
        self.live.unlink()
        self.live.mkdir()
        with self.assertRaisesRegex(ops.ReleaseError, 'live link is missing'):
            self.origin.status()


if __name__ == '__main__':
    unittest.main()
