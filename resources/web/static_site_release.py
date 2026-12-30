"""Package, stage, activate and roll back a release of a static site that is served from one directory.

The first argument names the site. Locally, `extract` selects the public files of a tracked site, and `package`
turns the resulting tree or a build into a
tarball with a manifest and a release ID derived from the commit and the manifest. On the origin it runs as root
over SSH (`status`, `stage`, `activate`, `rollback`): staging unpacks the release beside the site. For a site served
from a directory, activation copies the live files aside and then syncs the release into the live directory, and a
rollback syncs the copy back. For a site served through a link, activation points the link at the release in one
rename, and a rollback points it back. A rollback only happens while the failed release is still what is live.
"""

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path, PurePosixPath

# Each site: the live directory (or with 'link' the link nginx serves), where staged releases are kept, the owner
# their files have, and the files a release must hold.
SITES = {
    'share-notes': {
        'live': '/var/www/html/share-notes', 'store': '/var/www/html/share-notes-releases', 'owner': 'ubuntu:ubuntu',
        'required': ('index.html', 'main.dart.js', 'flutter_bootstrap.js', 'version.json', 'help.html',
                     'privacy.html', 'terms.html'),
        'pinServiceWorkerVersion': True,
    },
    'readerplay': {
        'live': '/var/www/html/readerplay', 'store': '/var/www/html/readerplay-releases', 'owner': 'root:root',
        'required': ('index.html', 'home.js', 'home.css', 'sw.js'),
    },
    'maksonlee-docs': {
        'live': '/var/www/maksonlee-docs/current', 'store': '/var/www/maksonlee-docs/releases', 'owner': 'root:root',
        'required': ('index.html', 'docs.css', 'docs.svg', 'veil/index.html', 'veil/zh-Hant/index.html',
                     'veil/zh-Hans/index.html', 'veil/account.css', 'veil/apple-touch-icon.png',
                     'veil/favicon.ico', 'veil/icon.svg', 'cloud-spend/index.html',
                     'cloud-spend/zh-Hant/index.html', 'cloud-spend/guide.css', 'cloud-spend/icon.png',
                     'cloud-spend/copy.js', 'cloud-spend/cloud_spend_setup.py'),
        'requiredDigests': {
            'cloud-spend/cloud_spend_setup.py': 'ad130664d0254e50b2c1c10da4f22babca5c37d363a590afc952734aa50bee52',
        },
        'link': True,
    },
    'calvinlee-portal': {
        'live': '/var/www/html/calvinlee', 'store': '/var/www/calvinlee-releases', 'owner': 'www-data:www-data',
        # The public pages and asset types match the portal's scripts/preview.py.
        'required': ('404.html', 'index.html', 'robots.txt', 'sitemap.xml', 'works/index.html'),
        'publicAssetExtensions': {'.css', '.js', '.jpg', '.jpeg', '.png', '.webp', '.svg', '.ico'},
    },
    # nginx serves the link `current`, and activation points it at <store>/<id>/site. The first release was deployed
    # by hand as releases/d946db018545b0004a38; that name is not a release ID, so it is never pruned.
    'typing-practice': {
        'live': '/var/www/typing-practice/current', 'store': '/var/www/typing-practice/releases', 'owner': 'root:root',
        'required': ('index.html', 'audio/correct.wav', 'audio/incorrect.wav', 'audio/complete.wav'),
        'link': True,
    },
}
RELEASE_ID = re.compile(r'[0-9a-f]{12}-[0-9a-f]{12}')
# Flutter writes a new random serviceWorkerVersion into flutter_bootstrap.js on every web build, so two builds of one
# commit never had the same release ID and stage-only always refused the release verify-only had named (share-notes,
# 2026-11-29). The value only versions Flutter's service worker; a number derived from the rest of the build is the
# same for every build of a commit and still changes whenever the app does.
SERVICE_WORKER_VERSION = re.compile(rb'(serviceWorkerVersion: )"[0-9]+"')
# Staged releases kept besides the one that is live and the one just staged or activated.
KEEP_RELEASES = 5
MAX_ARCHIVE_BYTES = 300 * 1024 * 1024


class ReleaseError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise ReleaseError(message)


def file_digest(path):
    with open(path, 'rb') as file:
        return hashlib.file_digest(file, 'sha256').hexdigest()


def tree_manifest(tree):
    entries = {}
    for path in sorted(Path(tree).rglob('*')):
        require(not path.is_symlink(), f'Symbolic links are not part of a release: {path.name}')
        if path.is_file():
            entries[path.relative_to(tree).as_posix()] = file_digest(path)
    return entries


def manifest_text(entries):
    return ''.join(f'{digest}  {path}\n' for path, digest in sorted(entries.items()))


def content_id(entries):
    return hashlib.sha256(manifest_text(entries).encode()).hexdigest()[:12]


def release_id(commit, entries):
    require(re.fullmatch(r'[0-9a-f]{40}', commit or '') is not None, 'Expected a full commit SHA')
    return f'{commit[:12]}-{content_id(entries)}'


def version_of(tree):
    """The Flutter build's version, or for a site without one the content ID of its files."""
    try:
        data = json.loads((Path(tree) / 'version.json').read_text(encoding='utf-8'))
        return f"{data['version']}+{data['build_number']}"
    except (OSError, ValueError, KeyError, TypeError):
        return 'content-' + content_id(tree_manifest(tree))


def site_settings(site):
    require(site in SITES, 'Unknown site')
    return SITES[site]


def is_public_file(settings, name):
    path = PurePosixPath(name)
    return name in settings['required'] or (
        path.parts[:1] == ('assets',)
        and path.suffix.lower() in settings['publicAssetExtensions']
        and all(not part.startswith('.') and part.lower() != 'originals' for part in path.parts)
        and '\n' not in name and '\r' not in name
    )


def check_public_files(settings, entries):
    for name, digest in settings.get('requiredDigests', {}).items():
        require(entries.get(name) == digest, f'{name} does not match the reviewed SHA-256')
    if 'publicAssetExtensions' in settings:
        for name in entries:
            require(is_public_file(settings, name), f'Non-public file in release: {name!r}')


def extract_public(site, source, commit, tree):
    settings = site_settings(site)
    require('publicAssetExtensions' in settings, 'This site has no tracked public-file rules')
    require(re.fullmatch(r'[0-9a-f]{40}', commit or '') is not None, 'Expected a full commit SHA')
    git = ['git', '-C', source]
    listing = subprocess.check_output([*git, 'ls-tree', '-rz', '--full-tree', commit])
    tree = Path(tree)
    tree.mkdir(parents=True)
    for entry in listing.split(b'\0')[:-1]:
        metadata, raw_name = entry.split(b'\t', 1)
        name = os.fsdecode(raw_name)
        if not is_public_file(settings, name):
            continue
        mode, _, oid = metadata.decode('ascii').split()
        require(mode in ('100644', '100755'), f'Public path is not a regular Git file: {name!r}')
        target = tree / name
        target.parent.mkdir(parents=True, exist_ok=True)
        # Read Git's blob bytes directly, independently of the checkout and Git archive attributes.
        with target.open('xb') as file:
            subprocess.run([*git, 'cat-file', 'blob', oid], stdout=file, check=True)


def pin_service_worker_version(tree):
    """Replace the build's random serviceWorkerVersion with one derived from the other files; returns it, or None
    when flutter_bootstrap.js has none (Flutter plans to remove its service worker)."""
    bootstrap = Path(tree) / 'flutter_bootstrap.js'
    data = bootstrap.read_bytes()
    found = len(SERVICE_WORKER_VERSION.findall(data))
    require(found <= 1, f'Expected at most one serviceWorkerVersion in flutter_bootstrap.js, found {found}')
    if not found:
        return None
    others = {path: digest for path, digest in tree_manifest(tree).items() if path != 'flutter_bootstrap.js'}
    version = str(int(hashlib.sha256(manifest_text(others).encode()).hexdigest()[:8], 16))
    bootstrap.write_bytes(SERVICE_WORKER_VERSION.sub(rb'\g<1>"' + version.encode() + rb'"', data))
    return version


def package(site, tree, commit, output):
    tree, output = Path(tree).resolve(), Path(output).resolve()
    settings = site_settings(site)
    for name in settings['required']:
        require((tree / name).is_file(), f'The release has no {name}')
    if settings.get('pinServiceWorkerVersion'):
        pin_service_worker_version(tree)
    entries = tree_manifest(tree)
    check_public_files(settings, entries)
    output.mkdir(parents=True, exist_ok=True)
    archive = output / 'site-release.tar.gz'
    with tarfile.open(archive, 'w:gz') as tar:
        tar.add(tree, arcname='.', recursive=True)
    (output / 'manifest.sha256').write_text(manifest_text(entries), encoding='utf-8')
    candidate = {
        'releaseId': release_id(commit, entries), 'commit': commit, 'version': version_of(tree),
        'files': len(entries), 'indexSha256': entries['index.html'],
        'archiveSha256': file_digest(archive), 'archiveBytes': archive.stat().st_size,
    }
    (output / 'candidate.json').write_text(json.dumps(candidate, indent=2) + '\n', encoding='utf-8')
    return candidate


def run(command, **options):
    result = subprocess.run(command, capture_output=True, text=True, **options)
    require(result.returncode == 0, f'{command[0]} failed: {(result.stderr or result.stdout).strip()[-300:]}')
    return result.stdout


class Origin:
    def __init__(self, site, live=None, store=None, lock=None, runner=run, privileged=True):
        settings = site_settings(site)
        self.site, self.owner, self.required = site, settings['owner'], settings['required']
        self.live, self.store = Path(live or settings['live']), Path(store or settings['store'])
        self.link = settings.get('link', False)
        self.lock = Path(lock or f'/var/lock/{site}-deploy.lock')
        self.run, self.privileged = runner, privileged

    def locked(self):
        handle = open(self.lock, 'a')
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            raise ReleaseError(f'Another {self.site} deployment holds the lock') from None
        return handle

    def release(self, identifier):
        require(RELEASE_ID.fullmatch(identifier or '') is not None, 'Invalid release ID')
        return self.store / identifier

    def live_tree(self):
        """The files that are live: the live directory, or the directory the live link points at."""
        if not self.link:
            require(self.live.is_dir() and not self.live.is_symlink(), 'The live directory is missing')
            return self.live
        require(self.live.is_symlink(), 'The live link is missing')
        target = self.live.resolve(strict=True)
        require(target.is_dir(), 'The live link does not point at a directory')
        self.release_name(target)
        return target

    def release_name(self, tree):
        """The directory of the store that holds tree: a release ID, or the name of a release deployed by hand."""
        store, tree = self.store.resolve(), Path(tree)
        require(store in tree.parents, 'The live link points outside the releases')
        return tree.relative_to(store).parts[0]

    def previous_link(self, destination):
        """Where the live link pointed before this release was activated, or None."""
        record = destination / 'previous-link'
        if not record.is_file():
            return None
        previous = Path(record.read_text(encoding='utf-8').strip())
        require(previous.is_absolute() and previous.is_dir(), 'The previous release is missing')
        self.release_name(previous)
        return previous

    def point(self, target):
        """Point the live link at target in one rename."""
        temporary = self.live.with_name(f'.{self.live.name}.next')
        if temporary.is_symlink() or temporary.exists():
            temporary.unlink()
        temporary.symlink_to(target, target_is_directory=True)
        os.replace(temporary, self.live)

    def live_state(self):
        tree = self.live_tree()
        state = {'liveVersion': version_of(tree), 'liveContent': content_id(tree_manifest(tree))}
        if self.link:
            state['liveRelease'] = self.release_name(tree)
        return state

    def verify(self, directory, identifier, commit):
        entries = tree_manifest(directory / 'site')
        check_public_files(site_settings(self.site), entries)
        require(release_id(commit, entries) == identifier, 'Release files differ from the release ID')
        return entries

    def prune(self, *protected):
        """Remove old staged releases: all but the newest KEEP_RELEASES, never the live one or a given one, and for a
        linked site never the one the live release would roll back to."""
        tree = self.live_tree()
        live = content_id(tree_manifest(tree))
        keep = {Path(p).name for p in protected}
        if self.link:
            keep.add(self.release_name(tree))
            if RELEASE_ID.fullmatch(self.release_name(tree)):
                previous = self.previous_link(self.store / self.release_name(tree))
                if previous is not None:
                    keep.add(self.release_name(previous))
        others = sorted((p for p in self.store.iterdir() if p.is_dir() and RELEASE_ID.fullmatch(p.name)
                         and p.name not in keep and not p.name.endswith('-' + live)),
                        key=lambda p: p.stat().st_mtime, reverse=True)
        removed = []
        for release in others[KEEP_RELEASES:]:
            shutil.rmtree(release)
            removed.append(release.name)
        return sorted(removed)

    def status(self):
        staged = sorted(p.name for p in self.store.iterdir() if RELEASE_ID.fullmatch(p.name)) if self.store.is_dir() else []
        return {**self.live_state(), 'staged': staged}

    def stage(self, identifier, commit, archive, archive_sha256):
        destination, archive = self.release(identifier), Path(archive)
        with self.locked():
            if (destination / 'release.json').is_file():
                self.verify(destination, identifier, commit)
                return {'state': 'already-staged', 'releaseId': identifier, **self.live_state()}
            require(archive.is_file() and archive.stat().st_size <= MAX_ARCHIVE_BYTES, 'Release archive is missing or too large')
            require(file_digest(archive) == archive_sha256, 'Release archive SHA-256 mismatch')
            self.store.mkdir(mode=0o755, exist_ok=True)
            staging = self.store / f'.staging-{identifier}'
            for leftover in (staging, destination):
                if leftover.exists():
                    shutil.rmtree(leftover)
            (staging / 'site').mkdir(parents=True)
            try:
                with tarfile.open(archive, 'r:gz') as tar:
                    for member in tar.getmembers():
                        name = PurePosixPath(member.name)
                        require(not name.is_absolute() and '..' not in name.parts, f'Unsafe path in archive: {member.name}')
                        require(member.isfile() or member.isdir(), f'Unsupported entry: {member.name}')
                    tar.extractall(staging / 'site', filter='data')
                for name in self.required:
                    require((staging / 'site' / name).is_file(), f'The release has no {name}')
                self.verify(staging, identifier, commit)
                if self.privileged:
                    self.run(['chown', '-R', self.owner, str(staging)])
                self.run(['chmod', '-R', 'u=rwX,go=rX', str(staging)])
                record = {'releaseId': identifier, 'commit': commit, 'version': version_of(staging / 'site'),
                          'stagedAtUtc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}
                (staging / 'release.json').write_text(json.dumps(record, indent=2) + '\n', encoding='utf-8')
                os.rename(staging, destination)
            except BaseException:
                shutil.rmtree(staging, ignore_errors=True)
                raise
            return {'state': 'staged', 'releaseId': identifier, **self.live_state(), 'pruned': self.prune(destination)}

    def sync(self, source, destination):
        # The way the site was deployed by hand: new files appear together at the end, then removed files go.
        # Files are compared by content: a size and time match must not leave an old file in place.
        self.run(['rsync', '-a', '--checksum', '--delete', '--delay-updates', f'{source}/', f'{destination}/'])

    def activate(self, identifier, commit):
        destination = self.release(identifier)
        with self.locked():
            require((destination / 'release.json').is_file(), 'The release is not staged')
            wanted = self.verify(destination, identifier, commit)
            before = self.live_state()
            if self.link:
                return self.activate_link(destination, identifier, before)
            if tree_manifest(self.live) == wanted:
                return {'state': 'unchanged', 'releaseId': identifier, 'previousVersion': before['liveVersion']}
            previous = destination / 'previous'
            if previous.exists():
                shutil.rmtree(previous)
            previous.mkdir()
            self.sync(self.live, previous)
            require(content_id(tree_manifest(previous)) == before['liveContent'], 'The copy of the live site is incomplete')
            try:
                self.sync(destination / 'site', self.live)
                require(tree_manifest(self.live) == wanted, 'The live site differs from the release after the sync')
            except BaseException:
                self.sync(previous, self.live)
                raise
            return {'state': 'activated', 'releaseId': identifier, 'previousVersion': before['liveVersion'],
                    'previousContent': before['liveContent'], 'pruned': self.prune(destination)}

    def activate_link(self, destination, identifier, before):
        target, current = (destination / 'site').resolve(), self.live_tree()
        if current == target:
            return {'state': 'unchanged', 'releaseId': identifier, 'previousVersion': before['liveVersion']}
        (destination / 'previous-link').write_text(f'{current}\n', encoding='utf-8')
        self.point(target)
        return {'state': 'activated', 'releaseId': identifier, 'previousVersion': before['liveVersion'],
                'previousContent': before['liveContent'], 'previousRelease': before['liveRelease'],
                'pruned': self.prune(destination)}

    def rollback_link(self, destination, identifier):
        previous = self.previous_link(destination)
        require(previous is not None, 'This release kept no record of the previous link')
        current = self.live_tree()
        if current == previous:
            return {'state': 'not-needed', **self.live_state()}
        require(current == (destination / 'site').resolve(), 'The live site no longer belongs to this deployment; not changing it')
        self.point(previous)
        return {'state': 'rolled-back', 'failedRelease': identifier, **self.live_state()}

    def rollback(self, identifier, commit):
        destination = self.release(identifier)
        previous = destination / 'previous'
        if self.link:
            with self.locked():
                return self.rollback_link(destination, identifier)
        with self.locked():
            require(previous.is_dir(), 'This release kept no copy of the previous site')
            live = tree_manifest(self.live)
            if live == tree_manifest(previous):
                return {'state': 'not-needed', **self.live_state()}
            require(release_id(commit, live) == identifier, 'The live site no longer belongs to this deployment; not changing it')
            self.sync(previous, self.live)
            return {'state': 'rolled-back', 'failedRelease': identifier, **self.live_state()}


def main(argv):
    try:
        if len(argv) == 6 and argv[2] == 'extract':
            extract_public(argv[1], argv[3], argv[4], argv[5])
            return 0
        if len(argv) == 6 and argv[2] == 'package':
            result = package(argv[1], argv[3], argv[4], argv[5])
        elif len(argv) >= 3:
            origin = Origin(argv[1])
            if argv[2:] == ['status']:
                result = origin.status()
            elif len(argv) == 7 and argv[2] == 'stage':
                result = origin.stage(argv[3], argv[4], argv[5], argv[6])
            elif len(argv) == 5 and argv[2] in ('activate', 'rollback'):
                result = getattr(origin, argv[2])(argv[3], argv[4])
            else:
                raise ReleaseError('Unknown command')
        else:
            raise ReleaseError('Usage: static_site_release.py SITE extract SOURCE COMMIT TREE | '
                               'SITE package TREE COMMIT OUTPUT | SITE status | '
                               'SITE stage ID COMMIT ARCHIVE SHA256 | SITE activate ID COMMIT | SITE rollback ID COMMIT')
    except (ReleaseError, OSError, subprocess.CalledProcessError, tarfile.TarError, UnicodeError) as error:
        print(f'site release refused: {error}', file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
