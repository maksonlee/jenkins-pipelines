"""Private, release-configured ThingsBoard upgrade; never restores a production DB.

Run on the intended server as root. Report files contain sanitized metadata only.
The first attempted new-service start is an irreversible recovery boundary: the
native patch applier may commit changes before it updates the schema marker.
"""

import argparse
import datetime
import fcntl
import grp
import hashlib
import io
import json
import os
import pathlib
import pwd
import re
import shutil
import socket
import stat
import subprocess
import tarfile
import time
import urllib.error
import urllib.request
import zipfile

import verify_extensions


INSTALL = pathlib.Path('/usr/share/thingsboard')
JAR = INSTALL / 'bin/thingsboard.jar'
LAUNCHER = INSTALL / 'bin/thingsboard'
JAVA_ENV = INSTALL / 'bin/java-env'
EXTENSIONS = INSTALL / 'extensions'
UNIT = '/usr/lib/systemd/system/thingsboard.service'
ROOTS = ['/etc/thingsboard', '/usr/share/thingsboard/conf',
         '/usr/share/thingsboard/extensions', '/usr/share/thingsboard/data',
         str(LAUNCHER), str(JAVA_ENV),
         '/var/lib/thingsboard', '/etc/default/thingsboard',
         '/etc/systemd/system/thingsboard.service',
         '/etc/systemd/system/thingsboard.service.d',
         UNIT]
RUNTIME_CACHE = '/var/lib/thingsboard/license/instance-license.data'
COUNTS = ('devices', 'device_credentials', 'device_profiles', 'tenants', 'dashboards', 'rule_chains')
REVIEWED_OFFICIAL_REMOVALS = set()
TOMCAT_BLOCK = '''  tomcat:
    # Maximum number of GET and POST request parameters Tomcat parses per request
    max-parameter-count: "${SERVER_TOMCAT_MAX_PARAMETER_COUNT:10000}"
'''
JSON_MAPPER = 'spring.http.converters.preferred-json-mapper: "jackson2" # JSON mapper for HTTP message conversion; ThingsBoard uses Jackson 2\n'


class DeploymentError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise DeploymentError(message)


def release_input(staging, filename):
    require(isinstance(filename, str) and pathlib.Path(filename).name == filename
            and filename.endswith('.deb'), 'invalid_artifact_filename')
    path = staging / filename
    require(path.is_file() and not path.is_symlink(), 'artifact_not_regular_file')
    return path


def failure_code(error):
    if isinstance(error, DeploymentError) and re.fullmatch(r'[A-Za-z0-9_:-]+', str(error)):
        return str(error)
    return type(error).__name__


def frozen_database(database):
    return {key: value for key, value in database.items() if key != 'database_bytes'}


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def digest(path):
    with open(path, 'rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def run(args, check=True, output=None):
    result = subprocess.run(args, stdout=output or subprocess.PIPE, stderr=subprocess.PIPE,
                            text=output is None)
    if check and result.returncode:
        raise DeploymentError('command_failed:' + pathlib.Path(str(args[0])).name + ':' + str(result.returncode))
    return result


def emit(stage, **values):
    print(json.dumps({'stage': stage, **values}), flush=True)


def sync_file(path):
    with path.open('rb') as stream:
        os.fsync(stream.fileno())


def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def write_json(path, value):
    path = pathlib.Path(path)
    temporary = path.with_name(path.name + '.tmp')
    with temporary.open('w') as handle:
        os.chmod(temporary, 0o600)
        json.dump(value, handle, indent=2)
        handle.write('\n')
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    sync_directory(path.parent)


def reconcile_yml(text):
    """Add the 4.4.2 defaults to a retained 4.4.1 YAML configuration."""
    require(not re.search(r'^spring\.resources\.chain:', text, re.MULTILINE),
            'legacy_resource_configuration_requires_review')
    tomcat = list(re.finditer(r'^  tomcat:[^\n]*\n(?:^[ \t]{4,}[^\n]*\n)*', text, re.MULTILINE))
    require(len(tomcat) <= 1, 'duplicate_tomcat_configuration')
    if not tomcat:
        anchor = '  # Server SSL configuration\n'
        require(text.count(anchor) == 1, 'tomcat_configuration_anchor_missing')
        text = text.replace(anchor, TOMCAT_BLOCK + anchor, 1)
    else:
        block = tomcat[0].group()
        if not re.search(r'^    max-parameter-count:', block, re.MULTILINE):
            require(block.startswith('  tomcat:\n'), 'inline_tomcat_configuration_requires_review')
            updated = block + TOMCAT_BLOCK.splitlines(keepends=True)[-1]
            text = text[:tomcat[0].start()] + updated + text[tomcat[0].end():]
    mappers = re.findall(r'^spring\.http\.converters\.preferred-json-mapper:[^\n]*', text, re.MULTILINE)
    require(len(mappers) <= 1, 'duplicate_json_mapper_configuration')
    if mappers:
        require(re.fullmatch(r'''spring\.http\.converters\.preferred-json-mapper:\s*(?:"jackson2"|'jackson2'|jackson2)\s*(?:#.*)?''',
                             mappers[0]) is not None, 'existing_json_mapper_configuration_requires_review')
    else:
        anchor = 'spring.web.resources.chain:\n'
        require(text.count(anchor) == 1, 'json_mapper_configuration_anchor_missing')
        text = text.replace(anchor, JSON_MAPPER + anchor, 1)
    return text


class Deployment:
    def __init__(self, config, staging):
        self.config = config
        self.staging = pathlib.Path(staging).resolve()
        self.state_path = self.staging / 'state.json'
        self.incoming = self.staging / config['incoming_filename']
        self.old = self.staging / config['old_filename']

    def save(self, state):
        write_json(self.state_path, state)
        if state.get('backup_dir'):
            write_json(pathlib.Path(state['backup_dir']) / 'deployment-report.json', state)

    def save_best_effort(self, state):
        try:
            self.save(state)
        except Exception as error:
            emit('report_persistence_failed', error_type=type(error).__name__)

    def service(self):
        response = run(['systemctl', 'show', 'thingsboard',
                        '--property=ActiveState,SubState,MainPID,NRestarts,UnitFileState,ExecMainStartTimestampMonotonic'])
        return dict(line.split('=', 1) for line in response.stdout.splitlines())

    def require_exec_start(self, expected):
        response = run(['systemctl', 'show', 'thingsboard', '--property=ExecStart,User'])
        values = dict(line.split('=', 1) for line in response.stdout.splitlines())
        paths = re.findall(r'\bpath=([^; ]+)', values.get('ExecStart', ''))
        require(paths == [str(expected)], 'service_launch_path_mismatch')
        require(values.get('User') == 'thingsboard', 'service_account_mismatch')

    def java(self):
        cgroup = pathlib.Path('/sys/fs/cgroup/system.slice/thingsboard.service/cgroup.procs')
        for pid in cgroup.read_text().split():
            try:
                executable = os.readlink('/proc/' + pid + '/exe')
                if executable.endswith('/bin/java'):
                    response = subprocess.run([executable, '-version'], capture_output=True, text=True)
                    match = re.search(r'version "(\d+)', response.stderr)
                    if match:
                        process = pathlib.Path('/proc', pid)
                        values = process.joinpath('environ').read_bytes().split(b'\0')
                        loader = next((value.removeprefix(b'LOADER_PATH=') for value in values
                                       if value.startswith(b'LOADER_PATH=')), b'')
                        return {'pid': int(pid), 'executable': executable, 'major': int(match.group(1)),
                                'extension_loader_present': os.fsencode(EXTENSIONS) in loader.split(b',')}
            except (FileNotFoundError, ProcessLookupError):
                pass
        raise DeploymentError('no_java_process_in_service_cgroup')

    def queue(self):
        response = run(['docker', 'inspect', '-f', '{{.State.Running}} {{.State.Pid}} {{.Id}}',
                        self.config['queue_container']])
        running, pid, identity = response.stdout.split()
        require(running == 'true', 'queue_not_running')
        return {'running': True, 'pid': int(pid), 'container_id': identity}

    def listeners(self):
        entries = set()
        for line in run(['ss', '-lntuH']).stdout.splitlines():
            fields = line.split()
            port = fields[4].rsplit(':', 1)[-1]
            entries.add(fields[0] + ':' + port)
        return sorted(entries)

    def required_listeners(self):
        return sorted(set(self.config['required_listeners']) & set(self.listeners()))

    def health(self):
        values = {}
        for key, path in [('https_status', '/'), ('setup', '/api/noauth/setup/state'),
                          ('protected_api_status', '/api/auth/user')]:
            try:
                with urllib.request.urlopen(self.config['url'] + path, timeout=15) as response:
                    if key == 'setup':
                        values['setup_status'] = json.load(response).get('status')
                    else:
                        values[key] = response.status
            except urllib.error.HTTPError as error:
                values[key] = error.code
        require(values.get('https_status') == 200 and values.get('setup_status') == 'READY'
                and values.get('protected_api_status') == 401, 'https_readiness_failed')
        values['tls_verified'] = True
        return values

    def database(self):
        sql = """SELECT json_build_object(
          'devices',(SELECT count(*) FROM device),
          'device_credentials',(SELECT count(*) FROM device_credentials),
          'device_profiles',(SELECT count(*) FROM device_profile),
          'tenants',(SELECT count(*) FROM tenant),
          'dashboards',(SELECT count(*) FROM dashboard),
          'rule_chains',(SELECT count(*) FROM rule_chain),
          'schema_rows',(SELECT count(*) FROM tb_schema_settings),
          'schema_version',(SELECT min(schema_version) FROM tb_schema_settings),
          'schema_product',(SELECT min(product) FROM tb_schema_settings),
          'calculated_field_index_present',to_regclass('public.idx_calculated_field_tenant_id_id') IS NOT NULL,
          'ai_model_customer_access_column_present',EXISTS(SELECT 1 FROM information_schema.columns
            WHERE table_schema='public' AND table_name='ai_model' AND column_name='customer_access_enabled'
            AND data_type='boolean' AND is_nullable='NO'),
          'ai_credits_notification_template_configured',EXISTS(SELECT 1 FROM notification_template
            WHERE tenant_id='13814000-1dd2-11b2-8080-808080808080'
            AND notification_type='AI_CREDITS_LIMIT_INCREASE_REQUEST'),
          'database_bytes',pg_database_size(current_database()),
          'latest_telemetry_max_ts',(SELECT max(ts) FROM ts_kv_latest));"""
        response = run(['runuser', '-u', 'postgres', '--', 'psql', '-X', '-A', '-t',
                        '-v', 'ON_ERROR_STOP=1', '-d', self.config.get('database', 'thingsboard'), '-c', sql])
        return json.loads(response.stdout)

    def metadata(self, jar=JAR):
        def properties(archive, name):
            return dict(line.split('=', 1) for line in archive.read(name).decode().splitlines()
                        if line and not line.startswith('#') and '=' in line)
        with zipfile.ZipFile(jar) as archive:
            build = properties(archive, 'META-INF/build-info.properties')
            git = properties(archive, 'BOOT-INF/classes/git.properties')
            names = [name for name in archive.namelist()
                     if re.fullmatch(r'BOOT-INF/lib/ui-ngx-[^/]+\.jar', name)]
            require(len(names) == 1, 'expected_exactly_one_ui_jar')
            with zipfile.ZipFile(io.BytesIO(archive.read(names[0]))) as ui:
                scripts = [ui.read(name) for name in ui.namelist()
                           if name.startswith('public/') and name.endswith('.js')]
                ui_count = sum(self.config['application_version'].encode() in script for script in scripts)
                custom_label_count = sum(b'tb-build-label' in script for script in scripts)
        return {'package_version': run(['dpkg-query', '-W', '-f=${Version}', 'thingsboard']).stdout,
                'application_version': build['build.version'], 'build_label': build.get('build.buildLabel', ''),
                'source_commit': git['git.commit.id.full'], 'git_dirty': git.get('git.dirty') == 'true',
                'ui_version_js_count': ui_count,
                'custom_label_js_count': custom_label_count, 'ui_jar': names[0]}

    def manifest(self):
        paths = set()
        for root in ROOTS:
            path = pathlib.Path(root)
            if not os.path.lexists(path):
                continue
            if path.is_dir() and not path.is_symlink():
                for directory, dirs, files in os.walk(path, followlinks=False):
                    paths.add(directory)
                    paths.update(str(pathlib.Path(directory) / name) for name in dirs + files)
            paths.add(root)
        result = {}
        for name in sorted(paths):
            info = os.lstat(name)
            entry = {'mode': stat.S_IMODE(info.st_mode), 'uid': info.st_uid, 'gid': info.st_gid,
                     'xattrs': {attribute: hashlib.sha256(os.getxattr(name, attribute, follow_symlinks=False)).hexdigest()
                                for attribute in os.listxattr(name, follow_symlinks=False)}}
            if stat.S_ISLNK(info.st_mode):
                entry.update(type='symlink', target=os.readlink(name))
            elif stat.S_ISREG(info.st_mode):
                entry.update(type='file', sha256=digest(name), bytes=info.st_size)
            elif stat.S_ISDIR(info.st_mode):
                entry['type'] = 'directory'
            else:
                entry['type'] = 'other'
            result[name] = entry
        return result

    def payload(self, package):
        """Hash protected payload entries, without extracting or reporting contents."""
        account = pwd.getpwnam('thingsboard')
        group = grp.getgrnam('thingsboard')
        result = {}
        process = subprocess.Popen(['dpkg-deb', '--fsys-tarfile', str(package)],
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            with tarfile.open(fileobj=process.stdout, mode='r|*') as archive:
                for member in archive:
                    name = '/' + member.name.removeprefix('./').lstrip('/')
                    if name == '/lib/systemd/system/thingsboard.service':
                        name = UNIT
                    if not any(name == root or name.startswith(root + '/') for root in ROOTS):
                        continue
                    require('..' not in pathlib.PurePosixPath(name).parts, 'unsafe_package_path')
                    uid, gid = member.uid, member.gid
                    if name.startswith('/usr/share/thingsboard/') or name == '/usr/share/thingsboard':
                        uid, gid = account.pw_uid, group.gr_gid
                    entry = {'mode': stat.S_IMODE(member.mode), 'uid': uid, 'gid': gid, 'xattrs': {}}
                    if member.isfile():
                        entry.update(type='file', bytes=member.size,
                                     sha256=hashlib.file_digest(archive.extractfile(member), 'sha256').hexdigest())
                    elif member.issym():
                        entry.update(type='symlink', target=member.linkname)
                    elif member.isdir():
                        entry['type'] = 'directory'
                    else:
                        raise DeploymentError('unsupported_protected_package_entry')
                    result[name] = entry
            require(process.wait() == 0, 'package_payload_read_failed')
        finally:
            process.stdout.close()
            if process.poll() is None:
                process.kill()
                process.wait()
        return result

    def log_cursors(self):
        return {str(path): {'inode': path.stat().st_ino, 'size': path.stat().st_size}
                for path in pathlib.Path('/var/log/thingsboard').glob('*.log') if path.is_file()}

    def log_summary(self, cursors):
        errors = warnings = completed = failed = 0
        exception_classes = set()
        old = {value['inode']: value for value in cursors.values()}
        # Also inspect rotated plain logs to avoid missing a completion during rotation.
        for path in pathlib.Path('/var/log/thingsboard').glob('*.log*'):
            if not path.is_file() or path.name.startswith('gc.log') or path.suffix == '.gz':
                continue
            info = path.stat()
            offset = old.get(info.st_ino, {}).get('size', 0)
            if info.st_size < offset:
                offset = 0
            # A rotated file already present at start must not be replayed as new.
            if not old.get(info.st_ino) and path.name not in {p.name for p in pathlib.Path('/var/log/thingsboard').glob('*.log')}:
                continue
            with path.open('rb') as handle:
                handle.seek(offset)
                text = handle.read().decode(errors='replace')
            for line in text.splitlines():
                errors += bool(re.search(r'\bERROR\b', line))
                warnings += bool(re.search(r'\bWARN\b', line))
                completed += 'System data patch update completed successfully' in line
                failed += 'Failed to apply system data patch updates' in line
                match = re.match(r'([\w.$]+(?:Exception|Error)):', line)
                if match:
                    exception_classes.add(match.group(1))
        return {'error_lines': errors, 'warning_lines': warnings,
                'migration_completion_lines': completed, 'migration_failure_lines': failed,
                'exception_classes': sorted(exception_classes)}

    def verify_package_dependencies(self):
        result = run(['apt-get', '--simulate', '--no-download', 'install', str(self.incoming)])
        affected = [line.split()[1] for line in result.stdout.splitlines()
                    if line.startswith(('Inst ', 'Conf ', 'Remv ', 'Purg '))]
        require(affected and set(affected) == {'thingsboard'}, 'package_dependency_change_required')

    def preflight(self):
        require(not self.state_path.exists(), 'state_already_exists')
        require(socket.gethostname() == self.config['machine_hostname'], 'unexpected_target')
        require(self.config['license_eligible_for_release'] is True, 'license_update_entitlement_unconfirmed')
        require(self.incoming == release_input(self.staging, self.config['incoming_filename'])
                and self.old == release_input(self.staging, self.config['old_filename'])
                and self.incoming != self.old, 'invalid_artifact_location')
        for key in ('old_sha256', 'incoming_sha256'):
            require(re.fullmatch('[a-f0-9]{64}', self.config[key]) is not None, 'release_hash_not_finalized')
        require(re.fullmatch('[a-f0-9]{40}', self.config['source_commit']) is not None, 'source_commit_not_finalized')
        require(digest(self.incoming) == self.config['incoming_sha256'], 'incoming_checksum_mismatch')
        require(digest(self.old) == self.config['old_sha256'], 'rollback_checksum_mismatch')
        for artifact, key in [(self.incoming, 'package_version'), (self.old, 'old_package_version')]:
            fields = dict(line.split(': ', 1) for line in run(
                ['dpkg-deb', '-f', str(artifact), 'Package', 'Version', 'Architecture']).stdout.splitlines())
            require(fields == {'Package': 'thingsboard', 'Version': self.config[key], 'Architecture': 'all'},
                    'artifact_identity_mismatch')
        run(['dpkg', '--compare-versions', self.config['package_version'], 'gt', self.config['old_package_version']])
        self.verify_package_dependencies()
        installed = self.metadata()
        require(installed['package_version'] == self.config['old_package_version'], 'installed_baseline_package_mismatch')
        require(installed['source_commit'] == self.config['old_source_commit'], 'installed_baseline_source_mismatch')
        require(installed['application_version'] == self.config['old_application_version'], 'installed_baseline_application_mismatch')
        require(not installed['build_label'], 'unexpected_legacy_build_label')
        current = self.service()
        require(current['ActiveState'] == 'active' and current['SubState'] == 'running'
                and current['UnitFileState'] == 'enabled', 'baseline_not_active')
        self.require_exec_start(JAR)
        java = self.java()
        require(java['major'] == 25, 'java_25_required')
        require(not self.config['extension_hashes'] or java['extension_loader_present'], 'extension_loader_not_active')
        database = self.database()
        self.require_schema(database, self.config['baseline_schema_version'])
        require(database['calculated_field_index_present'] and database['ai_model_customer_access_column_present'],
                'baseline_4_4_1_schema_features_missing')
        # Two package copies and space for a conservative uncompressed dump.
        needed = 2 * (self.incoming.stat().st_size + self.old.stat().st_size) + database['database_bytes']
        require(shutil.disk_usage('/var/backups').free > needed, 'backup_disk_space_insufficient')
        listeners = self.required_listeners()
        require(listeners == sorted(self.config['required_listeners']), 'baseline_required_listeners_missing')
        extensions = self.verify_extension_baseline()
        extension_compatibility = {}
        if extensions:
            with zipfile.ZipFile(JAR) as old, verify_extensions.package_jar(self.incoming, self.staging) as incoming:
                extension_compatibility = verify_extensions.verify(old, incoming, extensions)
        state = {'started_utc': now(), 'release_config': self.config,
                 'baseline_metadata': installed, 'baseline_service': current, 'baseline_java': java,
                 'baseline_database': database, 'baseline_health': self.health(),
                 'baseline_queue': self.queue(), 'baseline_listeners': listeners,
                 'extension_compatibility': extension_compatibility,
                 'production_deployment_complete': False, 'database_restore_performed': False,
                 'database_migration_performed': False, 'migration_may_have_started': False,
                 'binary_rollback_performed': False, 'production_new_device_provisioning_test_performed': False}
        emit('preflight_passed', package=installed['package_version'], java_major=25,
             schema_version=database['schema_version'], database_bytes=database['database_bytes'],
             listeners=listeners, extension_compatibility=extension_compatibility)
        return state

    def verify_extension_baseline(self):
        paths = []
        for filename, checksum in self.config['extension_hashes'].items():
            require(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*\.jar', filename) is not None
                    and re.fullmatch(r'[a-f0-9]{64}', checksum) is not None, 'invalid_extension_identity')
            path = EXTENSIONS / filename
            require(path.is_file() and not path.is_symlink() and digest(path) == checksum,
                    'installed_extension_identity_mismatch')
            paths.append(path)
        require({path.name for path in EXTENSIONS.glob('*.jar')} == self.config['extension_hashes'].keys(),
                'unexpected_installed_extension')
        return paths

    def require_schema(self, database, version):
        require(database.get('schema_rows') == 1 and database.get('schema_version') == version
                and database.get('schema_product') == 'PE', 'database_schema_marker_mismatch')

    def backup(self, state):
        require(not state.get('backup_dir'), 'backup_already_started')
        directory = pathlib.Path('/var/backups/thingsboard-4.4.2-' +
                                 datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ'))
        directory.mkdir(mode=0o700)
        for name in ('incoming', 'rollback'):
            (directory / name).mkdir(mode=0o700)
        for source, dest in [(self.incoming, directory / 'incoming/thingsboard.deb'),
                             (self.old, directory / 'rollback/thingsboard.deb')]:
            shutil.copyfile(source, dest)
            os.chmod(dest, 0o600)
            checksum = digest(dest)
            require(checksum == (self.config['incoming_sha256'] if source == self.incoming else self.config['old_sha256']),
                    'package_backup_checksum_mismatch')
            checksum_file = dest.parent / (dest.name + '.sha256')
            checksum_file.write_text(checksum + '  ' + dest.name + '\n')
            sync_file(dest)
            sync_file(checksum_file)
            sync_directory(dest.parent)
        sync_directory(directory.parent)
        state['backup_dir'] = str(directory)
        # Read package manifests and plan the protected configuration while the old
        # service can still serve traffic. Revalidate the affected data after stop.
        old_payload = self.payload(directory / 'rollback/thingsboard.deb')
        incoming_payload = self.payload(directory / 'incoming/thingsboard.deb')
        configuration_plan = self.configuration_plan(self.manifest(), old_payload)
        write_json(directory / 'old-payload.json', old_payload)
        write_json(directory / 'new-payload.json', incoming_payload)
        state['service_stop_attempted'] = True
        self.save(state)
        run(['systemctl', 'stop', 'thingsboard'])
        state['stopped_service'] = self.service()
        require(state['stopped_service']['ActiveState'] == 'inactive', 'service_not_stopped')
        state['service_stopped_utc'] = now()
        state['database_before'] = self.database()
        self.require_schema(state['database_before'], self.config['baseline_schema_version'])
        before = self.manifest()
        require(self.configuration_plan(before, old_payload) == configuration_plan, 'configuration_changed_while_stopping')
        state['configuration_plan'] = configuration_plan
        write_json(directory / 'protected-files-before.json', before)
        archive = directory / 'config-state-and-service.tar.gz'
        run(['tar', '--acls', '--xattrs', '-czf', str(archive), '-C', '/'] +
            [path.lstrip('/') for path in ROOTS if os.path.lexists(path)])
        members = run(['tar', '-tzf', str(archive)]).stdout.splitlines()
        state['config_backup'] = {'bytes': archive.stat().st_size, 'sha256': digest(archive),
                                  'archive_members': len(members), 'protected_entry_count': len(before)}
        dump = directory / 'thingsboard.pgdump'
        with dump.open('wb') as handle:
            run(['runuser', '-u', 'postgres', '--', 'pg_dump', '-Fc', '-d',
                 self.config.get('database', 'thingsboard')], output=handle)
        toc = run(['pg_restore', '--list', str(dump)]).stdout
        run(['pg_restore', '--file=/dev/null', str(dump)])
        state['database_backup'] = {'bytes': dump.stat().st_size, 'sha256': digest(dump),
            'toc_entries': sum(bool(line) and not line.startswith(';') for line in toc.splitlines()),
            'full_read_validation': True, 'isolated_restore_test_performed': False,
            'ownership_and_acl_metadata_preserved': True}
        globals_backup = directory / 'postgres-globals-no-passwords.sql'
        with globals_backup.open('wb') as handle:
            run(['runuser', '-u', 'postgres', '--', 'pg_dumpall', '--globals-only', '--no-role-passwords'], output=handle)
        for path in (archive, dump, globals_backup):
            sync_file(path)
        sync_directory(directory)
        state['backups_verified'] = True
        state['backup_completed_utc'] = now()
        state['recovery_plan'] = {'database_restore_automatic': False,
            'before_new_start': 'verified_old_package_and_config_restore_only',
            'after_new_start': 'no_binary_rollback_or_db_restore; preserve_service_for_observation_failures; stop_on_confirmed_migration_failure',
            'database_archive': str(dump), 'old_package': str(directory / 'rollback/thingsboard.deb')}
        write_json(directory / 'recovery-plan.json', state['recovery_plan'])
        self.save(state)
        emit('backup_complete', backup_dir=str(directory), database_bytes=dump.stat().st_size,
             configuration_bytes=archive.stat().st_size, archive_full_read_verified=True)

    def configuration_plan(self, before, old_payload):
        path = str(pathlib.Path('/usr/share/thingsboard/conf/thingsboard.yml').resolve())
        require(path in before and before[path]['type'] == 'file', 'configuration_path_not_protected')
        original = pathlib.Path(path).read_text()
        packaged = old_payload.get(path)
        pristine = packaged is not None and same_payload(before[path], packaged)
        reconciled = original if pristine else reconcile_yml(original)
        return {'path': path, 'before_sha256': before[path]['sha256'],
                'reconciled_sha256': hashlib.sha256(reconciled.encode()).hexdigest(),
                'reconciled_bytes': len(reconciled.encode()),
                'compatibility_transform_required': reconciled != original,
                'pristine_packaged_yaml': pristine}

    def install(self, state):
        require(state.get('backups_verified'), 'verified_backups_required')
        require(not state.get('installation_attempted'), 'installation_already_attempted')
        require(not state.get('migration_may_have_started'), 'new_start_boundary_already_crossed')
        require(self.service()['ActiveState'] == 'inactive', 'service_not_stopped')
        directory = pathlib.Path(state['backup_dir'])
        incoming = directory / 'incoming/thingsboard.deb'
        require(digest(incoming) == self.config['incoming_sha256'], 'incoming_checksum_mismatch')
        self.verify_extension_baseline()
        state['startup_log_cursors'] = self.log_cursors()
        state['installation_attempted'] = True
        self.save(state)
        with (directory / 'dpkg-install.log').open('wb') as handle:
            result = run(['dpkg', '--force-confold', '-i', str(incoming)], output=handle, check=False)
            if result.stderr:
                handle.write(result.stderr)
        state['dpkg_install_exit'] = result.returncode
        self.require_no_install_start(state)
        self.save(state)
        require(result.returncode == 0, 'package_install_failed')
        self.verify_install(state)

    def verify_install(self, state):
        """Resume verification of a successful dpkg run; never reinstall or start."""
        require(state.get('backups_verified'), 'verified_backups_required')
        require(state.get('installation_attempted') and state.get('dpkg_install_exit') == 0,
                'successful_package_install_required')
        require(not state.get('migration_may_have_started'), 'new_start_boundary_already_crossed')
        self.require_no_install_start(state)
        require(frozen_database(self.database()) == frozen_database(state['database_before']),
                'database_changed_before_install_verification')
        directory = pathlib.Path(state['backup_dir'])
        require(digest(directory / 'incoming/thingsboard.deb') == self.config['incoming_sha256'],
                'incoming_checksum_mismatch')
        installed = self.metadata()
        for key, expected in [('package_version', self.config['package_version']),
                              ('application_version', self.config['application_version']),
                              ('source_commit', self.config['source_commit']),
                              ('git_dirty', self.config['git_dirty'])]:
            require(installed[key] == expected, 'installed_' + key + '_mismatch')
        require(not installed['build_label'] and installed['ui_version_js_count'] > 0
                and installed['custom_label_js_count'] == 0, 'native_ui_version_verification_failed')
        self.require_exec_start(LAUNCHER)
        for option, path in [('-x', LAUNCHER), ('-r', JAVA_ENV), ('-r', JAR),
                             ('-r', INSTALL / 'conf/thingsboard.conf'), ('-r', INSTALL / 'conf/thingsboard.yml')]:
            require(run(['runuser', '-u', 'thingsboard', '--', 'test', option, str(path)],
                        check=False).returncode == 0, 'packaged_service_file_unavailable_to_service_user')
        with JAR.open('rb') as stream:
            require(stream.read(4) == b'PK\x03\x04', 'packaged_jar_not_plain_zip')
        plan = state['configuration_plan']
        path = pathlib.Path(plan['path'])
        if digest(path) == plan['before_sha256'] and plan['compatibility_transform_required']:
            reconciled = reconcile_yml(path.read_text())
            require(hashlib.sha256(reconciled.encode()).hexdigest() == plan['reconciled_sha256'], 'configuration_plan_mismatch')
            with path.open('w') as handle:
                handle.write(reconciled)
                handle.flush()
                os.fsync(handle.fileno())
            state['configuration_reconciled'] = True
        state['installed_metadata'] = installed
        self.restore_extension_owners(state)
        self.verify_files(state, runtime=False)
        state['install_completed_utc'] = now()
        self.save(state)
        emit('install_complete', **installed)

    def require_no_install_start(self, state):
        actual = self.service()
        before = state['stopped_service']
        if (actual['ActiveState'] != 'inactive'
                or int(actual['ExecMainStartTimestampMonotonic']) > int(before['ExecMainStartTimestampMonotonic'])):
            state['migration_may_have_started'] = True
            self.save_best_effort(state)
            raise DeploymentError('unexpected_service_start_during_install')

    def restore_extension_owners(self, state):
        """Undo the package postinst's recursive chown for reviewed external JARs."""
        directory = pathlib.Path(state['backup_dir'])
        before = json.loads((directory / 'protected-files-before.json').read_text())
        after = self.manifest()
        account = pwd.getpwnam('thingsboard')
        group = grp.getgrnam('thingsboard')
        restored = []
        for filename, checksum in self.config['extension_hashes'].items():
            path = str(EXTENSIONS / filename)
            original, current = before.get(path, {}), after.get(path, {})
            require(original.get('type') == 'file' and original.get('sha256') == checksum,
                    'extension_backup_identity_mismatch')
            if current == original:
                continue
            require(current == {**original, 'uid': account.pw_uid, 'gid': group.gr_gid},
                    'extension_content_or_permissions_changed')
            os.chown(path, original['uid'], original['gid'], follow_symlinks=False)
            restored.append(filename)
        state['extension_owners_restored'] = restored

    def verify_files(self, state, runtime=False):
        directory = pathlib.Path(state['backup_dir'])
        before = json.loads((directory / 'protected-files-before.json').read_text())
        old = json.loads((directory / 'old-payload.json').read_text())
        incoming = json.loads((directory / 'new-payload.json').read_text())
        after = self.manifest()
        unexpected, expected = assess_files(before, after, old, incoming, state['configuration_plan'], runtime)
        state['approved_package_file_changes'] = expected
        state['unexpected_protected_file_changes'] = unexpected
        require(not unexpected, 'protected_file_changes_require_review')
        if not runtime:
            write_json(directory / 'protected-files-installed.json', after)
        else:
            installed = json.loads((directory / 'protected-files-installed.json').read_text())
            unexpected_runtime = unchanged_differences(installed, after, runtime=True)
            state['unexpected_runtime_file_changes'] = unexpected_runtime
            require(not unexpected_runtime, 'runtime_static_file_changes_require_review')
        return after

    def start(self, state):
        require(state.get('install_completed_utc'), 'verified_installation_required')
        self.require_no_install_start(state)
        require(self.metadata()['source_commit'] == self.config['source_commit'], 'new_source_not_installed')
        state['startup_log_cursors'] = self.log_cursors()
        state['service_start_attempted_utc'] = now()
        state['migration_may_have_started'] = True
        # Persist and fsync BEFORE any command capable of starting the new binary.
        self.save(state)
        run(['systemctl', 'daemon-reload'])
        self.require_exec_start(LAUNCHER)
        run(['systemctl', 'start', 'thingsboard'])
        state['service_start_requested_utc'] = now()
        self.save(state)
        emit('service_start_requested', migration_may_have_started=True)

    def migration_complete(self, state):
        current = self.database()
        logs = self.log_summary(state['startup_log_cursors'])
        require(logs['migration_failure_lines'] == 0, 'automatic_database_migration_failed')
        if state.get('migration_completion_verified'):
            self.require_schema(current, self.config['target_schema_version'])
        else:
            require(current.get('schema_rows') == 1 and current.get('schema_product') == 'PE'
                    and current.get('schema_version') in {
                        self.config['baseline_schema_version'], self.config['target_schema_version']},
                    'database_schema_marker_mismatch')
        complete = (current.get('schema_version') == self.config['target_schema_version']
                    and current.get('calculated_field_index_present')
                    and current.get('ai_model_customer_access_column_present')
                    and current.get('ai_credits_notification_template_configured')
                    and logs['migration_completion_lines'] > 0)
        return complete, current, logs

    def check(self, state, final=False):
        require(state.get('migration_may_have_started'), 'new_service_start_required')
        if not final:
            deadline = time.monotonic() + self.config.get('readiness_timeout_seconds', 600)
            attempt = 0
            while True:
                try:
                    complete, current_db, logs = self.migration_complete(state)
                    if complete:
                        ready = self.health()
                        break
                except (urllib.error.URLError, json.JSONDecodeError, TimeoutError, ConnectionError):
                    pass
                except DeploymentError as error:
                    if str(error) != 'https_readiness_failed':
                        raise
                if time.monotonic() >= deadline:
                    raise DeploymentError('startup_or_migration_completion_timeout')
                attempt += 1
                if attempt == 1 or attempt % 6 == 0:
                    emit('waiting_for_startup_and_migration', attempt=attempt, service=self.service())
                time.sleep(5)
        else:
            ready = self.health()
            complete, current_db, logs = self.migration_complete(state)
            require(complete, 'migration_not_complete')
        state['migration_completion_verified'] = True
        state['migration_completion_verified_utc'] = now()
        state['database_migration_performed'] = True
        self.save(state)
        current = self.service()
        require(current['ActiveState'] == 'active' and current['SubState'] == 'running', 'service_not_running')
        java = self.java()
        require(java['major'] == 25, 'java_25_required')
        require(not self.config['extension_hashes'] or java['extension_loader_present'], 'extension_loader_not_active')
        require(not set(state['baseline_listeners']) - set(self.listeners()), 'listeners_missing')
        self.require_exec_start(LAUNCHER)
        require(self.queue() == state['baseline_queue'], 'queue_container_changed')
        before = state['database_before']
        require(all(current_db[key] >= before[key] for key in COUNTS), 'record_count_decreased')
        self.require_schema(current_db, self.config['target_schema_version'])
        self.verify_files(state, runtime=True)
        require(logs['error_lines'] == 0 and not logs['exception_classes'], 'new_application_errors')
        state.update(health_after=ready, service_after=current, database_after=current_db,
                     startup_log_summary=logs, database_migration_performed=True,
                     record_counts_not_decreased=True,
                     record_counts_unchanged=all(current_db[key] == before[key] for key in COUNTS))
        if final:
            require(current['MainPID'] == state['service_first_pass']['MainPID'], 'service_pid_changed')
            require(current['NRestarts'] == state['service_first_pass']['NRestarts'] == '0', 'service_restarted')
            old_ts, new_ts = before['latest_telemetry_max_ts'], current_db['latest_telemetry_max_ts']
            require(old_ts is not None and new_ts is not None and new_ts > old_ts, 'fresh_telemetry_not_observed')
            elapsed = (datetime.datetime.now(datetime.timezone.utc) -
                       datetime.datetime.fromisoformat(state['runtime_first_pass_utc'])).total_seconds()
            require(elapsed >= self.config.get('stable_observation_seconds', 120), 'stability_observation_not_long_enough')
            state.update(service_stable_observation_seconds=round(elapsed), telemetry_progress_observed=True,
                         production_deployment_complete=True, completed_utc=now(),
                         manual_recovery_required=False, database_restore_decision_required=False)
        else:
            state['service_first_pass'] = current
            state['runtime_first_pass_utc'] = now()
        self.save(state)
        emit('final_checks_passed' if final else 'first_checks_passed',
             package=self.config['package_version'], schema_version=current_db['schema_version'],
             schema_product=current_db['schema_product'], service_pid=current['MainPID'],
             stable_observation_seconds=state.get('service_stable_observation_seconds'),
             telemetry_progress_observed=state.get('telemetry_progress_observed', False), logs=logs)

    def rollback_prestart(self, state):
        require(not state.get('migration_may_have_started'), 'binary_rollback_forbidden_after_new_start')
        require(state.get('backups_verified'), 'verified_backups_required')
        self.require_no_install_start(state)
        require(frozen_database(self.database()) == frozen_database(state['database_before']), 'database_changed_before_rollback')
        directory = pathlib.Path(state['backup_dir'])
        artifact = directory / 'rollback/thingsboard.deb'
        require(digest(artifact) == self.config['old_sha256'], 'rollback_checksum_mismatch')
        # New protected paths must be exact package payloads before they can be removed.
        before = json.loads((directory / 'protected-files-before.json').read_text())
        incoming = json.loads((directory / 'new-payload.json').read_text())
        current = self.manifest()
        additions = sorted(set(current) - set(before), key=lambda path: len(path), reverse=True)
        for path in additions:
            expected = incoming.get(path) or incoming.get(path.removesuffix('.dpkg-dist'))
            require(expected is not None and same_payload(current[path], expected), 'unowned_new_path_prevents_rollback')
        with (directory / 'dpkg-rollback.log').open('wb') as handle:
            run(['dpkg', '--force-confold', '-i', str(artifact)], output=handle)
        require(self.service()['ActiveState'] == 'inactive', 'unexpected_service_start_during_rollback')
        for name in additions:
            path = pathlib.Path(name)
            if path.is_dir() and not path.is_symlink():
                path.rmdir()
            elif os.path.lexists(path):
                path.unlink()
        archive = directory / 'config-state-and-service.tar.gz'
        require(digest(archive) == state['config_backup']['sha256'], 'config_backup_checksum_mismatch')
        run(['tar', '--acls', '--xattrs', '--same-owner', '-xzf', str(archive), '-C', '/'])
        require(not unchanged_differences(before, self.manifest()), 'rollback_configuration_not_restored')
        installed = self.metadata()
        require(installed['package_version'] == self.config['old_package_version'] and
                installed['source_commit'] == self.config['old_source_commit'], 'rollback_binary_verification_failed')
        state['binary_rollback_performed'] = True
        self.save_best_effort(state)
        run(['systemctl', 'daemon-reload'])
        self.require_exec_start(JAR)
        run(['systemctl', 'enable', 'thingsboard'])
        run(['systemctl', 'start', 'thingsboard'])
        emit('original_service_start_requested', binary_rollback_performed=True)

    def recover(self, state, error):
        state.update(failure_type=type(error).__name__, failure_code=failure_code(error), failure_utc=now())
        if state.get('migration_may_have_started'):
            state.update(manual_recovery_required=True, automatic_binary_rollback_refused=True,
                         database_restore_decision_required=False, production_deployment_complete=False)
            self.save_best_effort(state)
            fatal_codes = {'automatic_database_migration_failed', 'database_schema_marker_mismatch',
                           'unexpected_service_start_during_install'}
            stop_required = isinstance(error, DeploymentError) and str(error) in fatal_codes
            if not stop_required and not state.get('migration_completion_verified'):
                # A timeout or failed probe can coincide with a legitimate migration
                # still running. Only positive evidence makes that a recovery stop.
                try:
                    complete, observed_db, _ = self.migration_complete(state)
                    if complete:
                        state['migration_completion_verified'] = True
                        state['database_migration_performed'] = True
                    elif (observed_db.get('schema_rows') != 1 or observed_db.get('schema_product') != 'PE'
                          or observed_db.get('schema_version') not in {
                              self.config['baseline_schema_version'], self.config['target_schema_version']}):
                        stop_required = True
                except DeploymentError as observed_error:
                    stop_required = str(observed_error) in fatal_codes
                except Exception:
                    pass
            if stop_required:
                state['database_restore_decision_required'] = True
                try:
                    run(['systemctl', 'stop', 'thingsboard'])
                    state['new_service_stopped_after_failure'] = True
                finally:
                    self.save_best_effort(state)
                emit('migration_recovery_decision_required', backup_dir=state.get('backup_dir'),
                     database_restore_performed=False, binary_rollback_performed=False)
            else:
                # Observation/report problems must not take a serving, migrated
                # production instance offline. Keep verification incomplete.
                state['new_service_preserved_pending_review'] = True
                self.save_best_effort(state)
                emit('verification_incomplete_service_preserved',
                     migration_completion_verified=state.get('migration_completion_verified', False),
                     database_restore_performed=False, binary_rollback_performed=False)
        elif state.get('installation_attempted'):
            self.save_best_effort(state)
            self.rollback_prestart(state)
        elif state.get('service_stop_attempted'):
            self.save_best_effort(state)
            run(['systemctl', 'start', 'thingsboard'])
            emit('original_service_start_requested', binary_rollback_performed=False)
        else:
            self.save_best_effort(state)


def same_payload(actual, expected):
    return (stat.S_IMODE(actual.get('mode', 0)) == stat.S_IMODE(expected.get('mode', 0))
            and all(actual.get(key) == expected.get(key) for key in ('type', 'sha256', 'bytes', 'target')))


def normalize_payload(payload):
    # Older saved payload manifests retained tar type bits in directory modes.
    # Normalize those records in memory so a verified install can resume safely.
    return {path: {**entry, 'mode': stat.S_IMODE(entry['mode'])} for path, entry in payload.items()}


def unchanged_differences(before, after, runtime=False):
    changes = []
    for path in sorted(set(before) | set(after)):
        left, right = before.get(path), after.get(path)
        if runtime and path == RUNTIME_CACHE and left and right:
            left = {key: value for key, value in left.items() if key not in {'sha256', 'bytes'}}
            right = {key: value for key, value in right.items() if key not in {'sha256', 'bytes'}}
        if left != right:
            changes.append(path)
    return changes


def assess_files(before, after, old, incoming, plan, runtime=False):
    old, incoming = normalize_payload(old), normalize_payload(incoming)
    unexpected, expected_changes = [], []
    for path in sorted(set(before) | set(after)):
        left, right = before.get(path), after.get(path)
        if left == right:
            continue
        if runtime and path == RUNTIME_CACHE and left and right:
            if not unchanged_differences({path: left}, {path: right}, runtime=True):
                continue
        target = incoming.get(path)
        if left is None and path.endswith('.dpkg-dist'):
            target = incoming.get(path.removesuffix('.dpkg-dist'))
        # Never authorize an unexpected removal or metadata/security changes.
        if right is None:
            pristine = old.get(path)
            if (path in REVIEWED_OFFICIAL_REMOVALS and pristine is not None and path not in incoming
                    and same_payload(left, pristine)
                    and all(left.get(key) == pristine.get(key) for key in ('uid', 'gid', 'xattrs'))):
                expected_changes.append(path)
            else:
                unexpected.append(path)
            continue
        if left is not None:
            security = ('type', 'mode', 'uid', 'gid', 'xattrs')
            if any(left.get(key) != right.get(key) for key in security):
                # Both packages carry this empty directory marker with their build-time mode.
                if (path == str(EXTENSIONS / '.gitkeep') and left == old.get(path) and right == target
                        and left.get('type') == 'file' and left.get('bytes') == 0
                        and left.get('sha256') == hashlib.sha256(b'').hexdigest()
                        and left.get('mode') == 0o664 and right == {**left, 'mode': 0o600}):
                    expected_changes.append(path)
                else:
                    unexpected.append(path)
                continue
            if path == plan.get('path') and right.get('sha256') == plan.get('reconciled_sha256'):
                expected_changes.append(path)
                continue
            # A modified site file is never replaced merely because its replacement
            # happens to be an authentic package default.
            pristine = old.get(path)
            if pristine is None or not same_payload(left, pristine):
                unexpected.append(path)
                continue
        if target is not None and same_payload(right, target):
            if left is None and (right.get('uid'), right.get('gid'), right.get('xattrs')) != (
                    target.get('uid'), target.get('gid'), target.get('xattrs')):
                unexpected.append(path)
                continue
            expected_changes.append(path)
        else:
            unexpected.append(path)
    return unexpected, expected_changes


def deploy(deployment):
    state = deployment.preflight()
    deployment.save(state)
    stage = 'backup'
    try:
        deployment.backup(state)
        stage = 'install'
        deployment.install(state)
        stage = 'start'
        deployment.start(state)
        stage = 'check'
        deployment.check(state)
        stage = 'observation'
        time.sleep(deployment.config['stable_observation_seconds'])
        stage = 'final'
        deployment.check(state, final=True)
    except Exception as error:
        emit('deployment_step_failed', mode=stage, reason=failure_code(error))
        try:
            deployment.recover(state, error)
        except Exception as recovery_error:
            state['manual_recovery_required'] = True
            deployment.save_best_effort(state)
            emit('automatic_recovery_failed', reason=failure_code(recovery_error))
        raise SystemExit(1)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=('preflight', 'run'))
    parser.add_argument('--config', required=True)
    arguments = parser.parse_args()
    os.umask(0o077)
    try:
        require(os.geteuid() == 0, 'root_required_on_target_server')
        config_path = pathlib.Path(arguments.config).absolute()
        require(config_path.is_file() and not config_path.is_symlink(), 'configuration_not_regular_file')
        staging = config_path.parent
        require(staging.resolve() == staging and staging.stat().st_uid == 0
                and stat.S_IMODE(staging.stat().st_mode) == 0o700, 'staging_directory_not_root_private')
        deployment = Deployment(json.loads(config_path.read_text()), staging)
        descriptor = os.open('/run/lock/thingsboard-package-upgrade.lock',
                             os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        with os.fdopen(descriptor) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if arguments.mode == 'preflight':
                deployment.preflight()
            else:
                deploy(deployment)
    except Exception as error:
        reason = str(error) if isinstance(error, verify_extensions.LinkageError) else failure_code(error)
        emit('deployment_invocation_failed', mode=arguments.mode, reason=reason)
        raise SystemExit(1)


if __name__ == '__main__':
    main()
