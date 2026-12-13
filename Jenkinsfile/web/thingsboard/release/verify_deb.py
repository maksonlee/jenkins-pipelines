"""Check the Debian artifact and record its exact source, build and test inputs."""

import argparse
import hashlib
import io
import json
import shutil
import subprocess
import tarfile
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path


BASE_VERSION = '4.4.2'
APP_VERSION = f'{BASE_VERSION}+m-a'
DEB_NAME = f'thingsboard-{BASE_VERSION}-makson-a.deb'
INSTALL_PREFIX = 'usr/share/thingsboard'
CLASSES = 'BOOT-INF/classes/org/thingsboard/server'
TEST_SCOPE = {
    'common/proto': set(),
    'common/transport/transport-api': set(),
    'common/transport/lwm2m': set(),
    'common/transport/mqtt': set(),
    'dao': {'DeviceServiceTest', 'DeviceCredentialsServiceTest', 'DeviceCredentialsCacheTest'},
    'application': {
        'ProjectInfoTest',
        'DefaultDatabaseSchemaSettingsServiceTest',
        'MigrationServiceTest',
        'V4_4_2_0MigrationTest',
        'MigrationIntegrationTest',
        'DeviceProvisionServiceTest',
        'DefaultTransportApiServiceTest',
        'X509ProvisionLwM2MIntegrationTest',
        'X509_NoTrustLwM2MIntegrationTest',
        'X509_TrustLwM2MIntegrationTest',
        'MqttProvisionJsonDeviceTest',
        'MqttProvisionProtoDeviceTest',
        'MqttV5ProvisionDeviceTest',
        'TbResourceApiClientTest',
    },
}


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def digest(path):
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def properties(raw):
    return dict(line.split('=', 1) for line in raw.decode().splitlines()
                if '=' in line and not line.startswith('#'))


def verify_tests(source):
    reports = {}
    for module, required_suites in TEST_SCOPE.items():
        directory = source / module / 'target/surefire-reports'
        suites = {}
        for path in sorted(directory.glob('TEST-*.xml')):
            suite = ET.parse(path).getroot()
            name = suite.attrib['name'].rsplit('.', 1)[-1]
            counts = {field: int(suite.attrib[field]) for field in ('tests', 'failures', 'errors', 'skipped')}
            require(counts['failures'] == counts['errors'] == 0, f'Test suite failed: {module}/{name}')
            if name in required_suites:
                require(counts['tests'] > 0 and counts['skipped'] == 0, f'Focused suite did not run in full: {module}/{name}')
            require(name not in suites, f'Duplicate test report: {module}/{name}')
            suites[name] = counts
        require(required_suites <= suites.keys(), f'One or more focused suite reports are missing: {module}')
        require(any(counts['tests'] > counts['skipped'] for counts in suites.values()), f'No tests ran: {module}')
        reports[module] = suites
    return reports


def verify_deb_header(package, expected_version):
    output = subprocess.check_output(
        ['dpkg-deb', '-f', str(package), 'Package', 'Version', 'Architecture', 'Depends'],
        text=True,
    )
    fields = dict(line.split(': ', 1) for line in output.splitlines())
    expected = {'Package': 'thingsboard', 'Version': expected_version, 'Architecture': 'all'}
    require(all(fields.get(name) == value for name, value in expected.items()), 'Unexpected Debian package identity.')
    dependencies = {name.strip() for name in fields['Depends'].split(',')}
    require(any({'openjdk-25-jre', 'openjdk-25-jre-headless'} <= {name.strip() for name in field.split('|')}
                for field in dependencies),
            'Java 25 dependencies are missing.')
    require({'fontconfig', 'fonts-dejavu-core', 'libharfbuzz0b'} <= dependencies, 'Font dependencies are missing.')
    return fields


def verify_jar(jar_path, source_commit):
    with zipfile.ZipFile(jar_path) as jar:
        build = properties(jar.read('META-INF/build-info.properties'))
        git = properties(jar.read('BOOT-INF/classes/git.properties'))
        require(build.get('build.version') == APP_VERSION, 'Unexpected native application version.')
        require(git.get('git.commit.id.full') == source_commit and git.get('git.dirty') == 'true',
                'Packaged Git metadata does not identify the patched upstream checkout.')
        migration = f'{CLASSES}/service/install/lts/V4_4_2_0Migration.class'
        require(migration in jar.namelist(), 'The 4.4.2 migration class is missing.')
        provision = jar.read(f'{CLASSES}/service/device/DeviceProvisionServiceImpl.class')
        require(provision[:4] == b'\xca\xfe\xba\xbe' and int.from_bytes(provision[6:8], 'big') == 69,
                'Unexpected Java class format or runtime version.')
        require(b'LwM2MDeviceCredentials' in provision and b'X509ClientCredential' in provision,
                'The LwM2M certificate provisioning code is missing.')
        ui_names = [name for name in jar.namelist() if name.startswith('BOOT-INF/lib/ui-ngx-') and name.endswith('.jar')]
        require(len(ui_names) == 1, 'Expected exactly one ThingsBoard UI jar.')
        ai_snapshot_sha256 = hashlib.sha256(jar.read('BOOT-INF/lib/common-2.1.11-SNAPSHOT.jar')).hexdigest()
        with zipfile.ZipFile(io.BytesIO(jar.read(ui_names[0]))) as ui:
            scripts = [name for name in ui.namelist() if name.startswith('public/') and name.endswith('.js')]
            version_files = {}
            for name in scripts:
                contents = ui.read(name)
                if APP_VERSION.encode() in contents:
                    version_files[name] = hashlib.sha256(contents).hexdigest()
            require(len(scripts) > 200 and version_files, 'The built UI or its native version is missing.')
            return version_files, ai_snapshot_sha256


def verify_payload(package, target, source_commit):
    expected_files = {
        f'{INSTALL_PREFIX}/bin/thingsboard.jar',
        f'{INSTALL_PREFIX}/bin/thingsboard',
        f'{INSTALL_PREFIX}/bin/java-env',
        f'{INSTALL_PREFIX}/data/upgrade/lts/4.4.1.0/schema_update.sql',
        'lib/systemd/system/thingsboard.service',
    }
    with tempfile.TemporaryDirectory(dir=package.parent) as temp:
        directory = Path(temp)
        jar_path = directory / 'thingsboard.jar'
        with subprocess.Popen(['dpkg-deb', '--fsys-tarfile', str(package)], stdout=subprocess.PIPE) as proc:
            with tarfile.open(fileobj=proc.stdout, mode='r|') as archive:
                for member in archive:
                    name = member.name.removeprefix('./')
                    if name not in expected_files:
                        continue
                    require(member.isfile(), f'Unexpected packaged file type: {name}')
                    expected_files.remove(name)
                    if name.endswith('/thingsboard.jar'):
                        with jar_path.open('wb') as handle:
                            shutil.copyfileobj(archive.extractfile(member), handle)
                    elif name.endswith(('/thingsboard', '/java-env')):
                        subprocess.run(['bash', '-n'], input=archive.extractfile(member).read(), check=True)
                    elif name.endswith('/thingsboard.service'):
                        unit = archive.extractfile(member).read().decode().splitlines()
                        require(f'ExecStart=/{INSTALL_PREFIX}/bin/thingsboard' in unit, 'Unexpected systemd launcher.')
            require(proc.wait() == 0, 'Debian archive decompression failed.')
        require(not expected_files, 'The Debian package lacks required launcher, JAR or upgrade files.')
        require(digest(jar_path) == digest(target / f'thingsboard-{BASE_VERSION}-boot.jar'),
                'The packaged JAR differs from the verified reactor build.')
        ui_files, ai_snapshot_sha256 = verify_jar(jar_path, source_commit)
        subprocess.run(['dpkg-deb', '-e', str(package), str(directory / 'control')], check=True)
        controls = {}
        for name in ('preinst', 'postinst', 'prerm', 'postrm'):
            script = directory / 'control' / name
            require(script.is_file(), f'Missing package control script: {name}')
            subprocess.run(['bash', '-n', str(script)], check=True)
            controls[name] = digest(script)
        return ui_files, controls, ai_snapshot_sha256


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('upstream_commit')
    parser.add_argument('patch_sha256')
    parser.add_argument('source_tree')
    parser.add_argument('build_image')
    parser.add_argument('ai_snapshot')
    parser.add_argument('ai_sha256')
    args = parser.parse_args()

    target = Path('source/application/target')
    package = target / 'thingsboard.deb'
    expected_version = f'{BASE_VERSION}-1+makson.a+p{args.patch_sha256[:12]}'
    test_reports = verify_tests(Path('source'))
    fields = verify_deb_header(package, expected_version)
    ui_files, controls, ai_snapshot_sha256 = verify_payload(package, target, args.upstream_commit)
    require(ai_snapshot_sha256 == args.ai_sha256, 'The packaged AI dependency differs from the reviewed snapshot.')

    output = Path('release')
    artifact = output / DEB_NAME
    shutil.copyfile(package, artifact)
    sha256 = digest(artifact)
    (output / f'{DEB_NAME}.sha256').write_text(f'{sha256}  {DEB_NAME}\n')
    result = {
        'upstream_tag': f'v{BASE_VERSION}',
        'upstream_commit': args.upstream_commit,
        'source_commit': args.upstream_commit,
        'source_patch_sha256': args.patch_sha256,
        'source_tree': args.source_tree,
        'git_dirty': True,
        'included_pr': 16179,
        'pipeline_commit': (output / 'pipeline-commit.txt').read_text().strip(),
        'application_version': APP_VERSION,
        'package_version': fields['Version'],
        'expected_schema_version': 4004002000,
        'focused_tests': test_reports,
        'focused_test_count': sum(counts['tests'] - counts['skipped'] for suites in test_reports.values()
                                  for counts in suites.values()),
        'ui_version_files': ui_files,
        'control_script_sha256': controls,
        'ai_snapshot_version': args.ai_snapshot,
        'ai_snapshot_sha256': ai_snapshot_sha256,
        'build_image': args.build_image,
        'artifact': str(artifact),
        'bytes': artifact.stat().st_size,
        'sha256': sha256,
        'build_complete': True,
    }
    (output / 'release.json').write_text(json.dumps(result, indent=2) + '\n')
    print(f"Verified {fields['Version']}, SHA-256 {sha256}, {result['focused_test_count']} focused tests.")


if __name__ == '__main__':
    main()
