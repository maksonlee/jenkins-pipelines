"""Isolated recovery/acceptance contracts; all external commands are forbidden.

Fixtures contain synthetic metadata only. No SSH, production DB, systemd, Docker,
network request, or real package installation is used.
"""

import copy
import hashlib
import importlib.util
import io
import json
import pathlib
import tempfile
import stat
import tarfile
import types
import unittest
from unittest.mock import Mock, patch

import prepare_config
import verify_extensions

DIRECTORY = pathlib.Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location('upgrade_deployment', DIRECTORY / 'deploy.py')
deployment = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(deployment)


def file_entry(checksum, size=10):
    return {'type': 'file', 'mode': 0o754, 'uid': 1001, 'gid': 1001,
            'xattrs': {}, 'sha256': checksum, 'bytes': size}


def database(version=4004002000, telemetry=200):
    return {**{key: 3 for key in deployment.COUNTS}, 'schema_rows': 1,
            'schema_version': version, 'schema_product': 'PE',
            'calculated_field_index_present': True,
            'ai_model_customer_access_column_present': True,
            'ai_credits_notification_template_configured': version >= 4004002000,
            'database_bytes': 100000,
            'latest_telemetry_max_ts': telemetry}


def logs(completed=1, failed=0):
    return {'error_lines': failed, 'warning_lines': 0, 'migration_completion_lines': completed,
            'migration_failure_lines': failed, 'exception_classes': []}


class DeploymentContractTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='isolated-test-', dir=DIRECTORY)
        self.addCleanup(self.directory.cleanup)
        self.config = {
            'incoming_filename': 'synthetic.deb', 'old_filename': 'old.deb',
            'source_commit': 'a' * 40, 'application_version': '4.4.2+m-a', 'git_dirty': True,
            'package_version': '4.4.2-1+makson.a+p' + 'a' * 12,
            'baseline_schema_version': 4004001000, 'target_schema_version': 4004002000,
            'extension_hashes': {},
            'readiness_timeout_seconds': 0, 'stable_observation_seconds': 120,
        }
        self.subject = deployment.Deployment(self.config, self.directory.name)
        self.commands = []

        def fake_run(arguments, **kwargs):
            self.commands.append(tuple(str(argument) for argument in arguments))
            return types.SimpleNamespace(returncode=0, stdout='', stderr=b'')

        self.run_patch = patch.object(deployment, 'run', side_effect=fake_run)
        self.run_patch.start()
        self.addCleanup(self.run_patch.stop)
        for name in ('run', 'Popen'):
            guard = patch.object(deployment.subprocess, name, side_effect=AssertionError('real subprocess forbidden'))
            guard.start()
            self.addCleanup(guard.stop)
        guard = patch.object(deployment.urllib.request, 'urlopen', side_effect=AssertionError('network forbidden'))
        guard.start()
        self.addCleanup(guard.stop)
        self.subject.save = Mock()
        self.stopped_service = {'ActiveState': 'inactive', 'ExecMainStartTimestampMonotonic': '1'}
        self.subject.service = Mock(return_value=self.stopped_service)
        self.subject.metadata = Mock(return_value={'source_commit': self.config['source_commit']})
        self.subject.log_cursors = Mock(return_value={'synthetic.log': {'inode': 1, 'size': 10}})
        self.subject.require_exec_start = Mock()
        self.events = []
        emitter = patch.object(deployment, 'emit', side_effect=lambda stage, **values: self.events.append((stage, values)))
        emitter.start()
        self.addCleanup(emitter.stop)

    def check_state(self):
        return {'migration_may_have_started': True, 'database_before': database(4004001000, 100),
                'baseline_listeners': ['tcp:443'], 'baseline_queue': {'running': True},
                'startup_log_cursors': {}, 'backup_dir': self.directory.name}

    def configure_check(self):
        self.subject.health = Mock(return_value={'https_status': 200, 'setup_status': 'READY', 'protected_api_status': 401})
        self.subject.service = Mock(return_value={'ActiveState': 'active', 'SubState': 'running',
                                                  'MainPID': '123', 'NRestarts': '0'})
        self.subject.java = Mock(return_value={'major': 25})
        self.subject.queue = Mock(return_value={'running': True})
        self.subject.listeners = Mock(return_value=['tcp:443'])
        self.subject.database = Mock(return_value=database())
        self.subject.log_summary = Mock(return_value=logs())
        self.subject.verify_files = Mock()

    def test_migration_risk_is_persisted_before_first_start_capable_command(self):
        events = []
        self.subject.save.side_effect = lambda state: events.append(('save', copy.deepcopy(state)))
        with patch.object(deployment, 'run', side_effect=lambda arguments, **kwargs: events.append(('command', arguments))):
            state = {'install_completed_utc': 'synthetic', 'migration_may_have_started': False,
                     'stopped_service': self.stopped_service}
            self.subject.start(state)
        self.assertEqual(events[0][0], 'save')
        self.assertTrue(events[0][1]['migration_may_have_started'])
        self.assertEqual(events[1], ('command', ['systemctl', 'daemon-reload']))
        self.assertIn(('command', ['systemctl', 'start', 'thingsboard']), events)

    def test_failure_to_persist_risk_prevents_all_start_commands(self):
        self.subject.save.side_effect = OSError('synthetic disk full')
        state = {'install_completed_utc': 'synthetic', 'migration_may_have_started': False,
                 'stopped_service': self.stopped_service}
        with self.assertRaises(OSError):
            self.subject.start(state)
        self.assertTrue(state['migration_may_have_started'])
        self.assertEqual(self.commands, [])

    def test_post_start_failure_never_rolls_back_even_when_marker_remains_old(self):
        self.subject.database = Mock(return_value=database(4004001000))
        self.subject.rollback_prestart = Mock(side_effect=AssertionError('binary rollback forbidden'))
        state = {'migration_may_have_started': True, 'installation_attempted': True,
                 'backup_dir': '/synthetic/backup', 'database_restore_performed': False}
        self.subject.recover(state, deployment.DeploymentError('automatic_database_migration_failed'))
        self.assertEqual(self.commands, [('systemctl', 'stop', 'thingsboard')])
        self.subject.rollback_prestart.assert_not_called()
        self.assertTrue(state['database_restore_decision_required'])
        self.assertTrue(state['automatic_binary_rollback_refused'])
        self.assertFalse(state['database_restore_performed'])

    def test_post_start_report_failure_preserves_successfully_migrated_service(self):
        self.subject.save.side_effect = OSError('synthetic disk full')
        state = {'migration_may_have_started': True, 'migration_completion_verified': True}
        self.subject.recover(state, RuntimeError('synthetic check failed'))
        self.assertNotIn(('systemctl', 'stop', 'thingsboard'), self.commands)
        self.assertNotIn(('systemctl', 'start', 'thingsboard'), self.commands)
        self.assertTrue(state['new_service_preserved_pending_review'])
        self.assertFalse(state['production_deployment_complete'])

    def test_observation_failures_preserve_migrated_service_without_rollback(self):
        for reason in ('fresh_telemetry_not_observed', 'runtime_static_file_changes_require_review',
                       'queue_container_changed', 'https_readiness_failed', 'record_count_decreased'):
            with self.subTest(reason=reason):
                self.commands.clear()
                state = {'migration_may_have_started': True, 'migration_completion_verified': True}
                self.subject.recover(state, deployment.DeploymentError(reason))
                self.assertEqual(self.commands, [])
                self.assertFalse(state['production_deployment_complete'])
                self.assertFalse(state['database_restore_decision_required'])

    def test_confirmed_inconsistent_schema_stops_new_service_even_after_completion(self):
        state = {'migration_may_have_started': True, 'migration_completion_verified': True}
        self.subject.recover(state, deployment.DeploymentError('database_schema_marker_mismatch'))
        self.assertEqual(self.commands, [('systemctl', 'stop', 'thingsboard')])
        self.assertTrue(state['database_restore_decision_required'])

    def test_readiness_timeout_during_valid_incomplete_migration_does_not_cancel_it(self):
        self.subject.database = Mock(return_value=database(4004001000))
        self.subject.log_summary = Mock(return_value=logs(completed=0))
        state = {'migration_may_have_started': True, 'startup_log_cursors': {}}
        self.subject.recover(state, deployment.DeploymentError('startup_or_migration_completion_timeout'))
        self.assertEqual(self.commands, [])
        self.assertTrue(state['new_service_preserved_pending_review'])

    def test_backup_failure_restarts_original_without_package_mutation(self):
        state = {'service_stop_attempted': True, 'migration_may_have_started': False}
        self.subject.recover(state, OSError('synthetic dump failure'))
        self.assertEqual(self.commands, [('systemctl', 'start', 'thingsboard')])

    def test_prestart_install_failure_uses_only_verified_prestart_recovery(self):
        self.subject.rollback_prestart = Mock()
        state = {'installation_attempted': True, 'migration_may_have_started': False}
        self.subject.recover(state, RuntimeError('synthetic dpkg failure'))
        self.subject.rollback_prestart.assert_called_once_with(state)
        self.assertEqual(self.commands, [])

    def test_unexpected_start_during_dpkg_crosses_risk_boundary_before_recovery(self):
        self.config['incoming_sha256'] = 'a' * 64
        self.subject.verify_extension_baseline = Mock()
        # The attempted launch exited before post-install verification.
        self.subject.service.side_effect = [self.stopped_service,
                                            {**self.stopped_service, 'ExecMainStartTimestampMonotonic': '2'}]
        state = {'backups_verified': True, 'backup_dir': self.directory.name,
                 'migration_may_have_started': False, 'stopped_service': self.stopped_service}
        with patch.object(deployment, 'digest', return_value='a' * 64):
            with self.assertRaisesRegex(deployment.DeploymentError, 'unexpected_service_start'):
                self.subject.install(state)
        self.assertTrue(state['migration_may_have_started'])
        self.subject.rollback_prestart = Mock(side_effect=AssertionError('binary rollback forbidden'))
        self.subject.recover(state, deployment.DeploymentError('unexpected_service_start_during_install'))
        self.subject.rollback_prestart.assert_not_called()
        self.assertIn(('systemctl', 'stop', 'thingsboard'), self.commands)
        self.assertNotIn(('systemctl', 'start', 'thingsboard'), self.commands)

    def test_explicit_old_binary_rollback_refuses_post_start_state_before_any_command(self):
        with self.assertRaisesRegex(deployment.DeploymentError, 'forbidden_after_new_start'):
            self.subject.rollback_prestart({'migration_may_have_started': True})
        self.assertEqual(self.commands, [])

    def test_verify_install_resumes_successful_install_without_dpkg_or_start(self):
        self.config['incoming_sha256'] = 'a' * 64
        self.subject.database = Mock(return_value=database(4004001000, 100))
        self.subject.verify_files = Mock()
        self.subject.restore_extension_owners = Mock()
        self.subject.metadata.return_value = {
            'package_version': self.config['package_version'],
            'application_version': self.config['application_version'],
            'source_commit': self.config['source_commit'], 'build_label': '',
            'ui_version_js_count': 1, 'custom_label_js_count': 0, 'git_dirty': True,
        }
        jar = pathlib.Path(self.directory.name, 'application.jar')
        jar.write_bytes(b'PK\x03\x04')
        state = {'backups_verified': True, 'installation_attempted': True, 'dpkg_install_exit': 0,
                 'migration_may_have_started': False, 'backup_dir': self.directory.name,
                 'database_before': {**database(4004001000, 100), 'database_bytes': 10},
                 'stopped_service': self.stopped_service,
                 'configuration_plan': {'path': '/synthetic/config.yml', 'before_sha256': 'old',
                                        'compatibility_transform_required': False}}
        with patch.object(deployment, 'digest', return_value='a' * 64), patch.object(deployment, 'JAR', jar):
            self.subject.verify_install(state)
        self.assertIn('install_completed_utc', state)
        self.assertEqual(len(self.commands), 5)
        self.assertTrue(all(command[:5] == ('runuser', '-u', 'thingsboard', '--', 'test') for command in self.commands))
        self.subject.verify_files.assert_called_once_with(state, runtime=False)
        self.assertFalse(state['migration_may_have_started'])

    def test_verify_install_cannot_resume_after_new_service_start(self):
        with self.assertRaisesRegex(deployment.DeploymentError, 'boundary_already_crossed'):
            self.subject.verify_install({'backups_verified': True, 'installation_attempted': True,
                                        'dpkg_install_exit': 0, 'migration_may_have_started': True})
        self.assertEqual(self.commands, [])

    def test_verify_install_rejects_changed_database_without_package_commands(self):
        self.subject.database = Mock(return_value=database())
        state = {'backups_verified': True, 'installation_attempted': True, 'dpkg_install_exit': 0,
                 'database_before': database(4004001000, 100), 'migration_may_have_started': False,
                 'stopped_service': self.stopped_service}
        with self.assertRaisesRegex(deployment.DeploymentError, 'database_changed_before_install_verification'):
            self.subject.verify_install(state)
        self.assertEqual(self.commands, [])

    def test_extension_owner_is_restored_only_for_matching_content_and_acl(self):
        self.config['extension_hashes'] = {'extension.jar': 'a' * 64}
        path = str(deployment.EXTENSIONS / 'extension.jar')
        original = {**file_entry('a' * 64), 'uid': 0, 'xattrs': {'system.posix_acl_access': 'test'}}
        before = pathlib.Path(self.directory.name, 'protected-files-before.json')
        before.write_text(json.dumps({path: original}))
        state = {'backup_dir': self.directory.name}
        self.subject.manifest = Mock(return_value={path: {**original, 'uid': 1001}})
        with patch.object(deployment.os, 'chown') as chown, \
             patch.object(deployment.pwd, 'getpwnam', return_value=types.SimpleNamespace(pw_uid=1001)), \
             patch.object(deployment.grp, 'getgrnam', return_value=types.SimpleNamespace(gr_gid=1001)):
            self.subject.restore_extension_owners(state)
            self.assertEqual(state['extension_owners_restored'], ['extension.jar'])
            chown.assert_called_once_with(path, 0, 1001, follow_symlinks=False)
            chown.reset_mock()
            self.subject.manifest.return_value[path]['xattrs'] = {}
            with self.assertRaisesRegex(deployment.DeploymentError, 'permissions_changed'):
                self.subject.restore_extension_owners(state)
            chown.assert_not_called()

    def test_payload_masks_file_type_bits_in_actual_tar_member_modes(self):
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode='w') as archive:
            member = tarfile.TarInfo('./usr/share/thingsboard/data/new-directory')
            member.type = tarfile.DIRTYPE
            member.mode = stat.S_IFDIR | 0o755
            archive.addfile(member)
            unit = tarfile.TarInfo('./lib/systemd/system/thingsboard.service')
            unit.mode = 0o644
            unit.size = 4
            archive.addfile(unit, io.BytesIO(b'unit'))
        stream.seek(0)
        process = types.SimpleNamespace(stdout=stream, wait=lambda: 0, poll=lambda: 0)
        with patch.object(deployment.subprocess, 'Popen', return_value=process), \
             patch.object(deployment.pwd, 'getpwnam', return_value=types.SimpleNamespace(pw_uid=105)), \
             patch.object(deployment.grp, 'getgrnam', return_value=types.SimpleNamespace(gr_gid=105)):
            payload = self.subject.payload('/synthetic/incoming.deb')
        entry = payload['/usr/share/thingsboard/data/new-directory']
        self.assertEqual(entry['mode'], 0o755)
        self.assertEqual(entry['type'], 'directory')
        self.assertEqual(payload[deployment.UNIT]['bytes'], 4)

    def test_https_ready_is_insufficient_without_completion_log(self):
        self.configure_check()
        self.subject.log_summary.return_value = logs(completed=0)
        with self.assertRaisesRegex(deployment.DeploymentError, 'completion_timeout'):
            self.subject.check(self.check_state())

    def test_completion_log_is_insufficient_without_target_schema(self):
        self.configure_check()
        self.subject.database.return_value = database(4004001000)
        with self.assertRaisesRegex(deployment.DeploymentError, 'completion_timeout'):
            self.subject.check(self.check_state())

    def test_target_marker_and_completion_log_are_insufficient_without_migration_and_preserved_schema_features(self):
        self.configure_check()
        for key in ('calculated_field_index_present', 'ai_model_customer_access_column_present',
                    'ai_credits_notification_template_configured'):
            with self.subTest(missing=key):
                self.subject.database.return_value = {**database(), key: False}
                with self.assertRaisesRegex(deployment.DeploymentError, 'completion_timeout'):
                    self.subject.check(self.check_state())

    def test_explicit_migration_failure_is_not_hidden_by_https_readiness(self):
        self.configure_check()
        self.subject.log_summary.return_value = logs(failed=1)
        with self.assertRaisesRegex(deployment.DeploymentError, 'automatic_database_migration_failed'):
            self.subject.check(self.check_state())

    def test_successful_schema_change_is_accepted_and_not_counted_as_record_change(self):
        self.configure_check()
        state = self.check_state()
        self.subject.check(state)
        self.assertTrue(state['database_migration_performed'])
        self.assertTrue(state['record_counts_unchanged'])
        self.assertFalse(state.get('production_deployment_complete', False))
        self.assertEqual(state['database_after']['schema_version'], 4004002000)

    def test_duplicate_schema_rows_are_rejected(self):
        with self.assertRaisesRegex(deployment.DeploymentError, 'schema_marker_mismatch'):
            self.subject.require_schema({**database(), 'schema_rows': 2}, 4004002000)

    def test_final_observation_requires_fresh_telemetry(self):
        self.configure_check()
        self.subject.database.return_value = database(telemetry=100)
        state = self.check_state()
        state.update(service_first_pass=self.subject.service.return_value,
                     runtime_first_pass_utc='2000-01-01T00:00:00+00:00')
        with self.assertRaisesRegex(deployment.DeploymentError, 'fresh_telemetry_not_observed'):
            self.subject.check(state, final=True)

    def test_final_rejects_schema_regression_as_confirmed_inconsistency(self):
        self.configure_check()
        state = self.check_state()
        self.subject.check(state)
        self.subject.database.return_value = database(4004001000)
        with self.assertRaisesRegex(deployment.DeploymentError, 'database_schema_marker_mismatch'):
            self.subject.check(state, final=True)


class ConfigurationAndManifestTest(unittest.TestCase):
    def test_saved_legacy_directory_modes_are_normalized_for_new_payload_entries(self):
        path = '/usr/share/thingsboard/data/upgrade/lts/4.4.1.0'
        actual = {'type': 'directory', 'mode': 0o755, 'uid': 105, 'gid': 105, 'xattrs': {}}
        stored = {**actual, 'mode': stat.S_IFDIR | 0o755}
        unexpected, expected = deployment.assess_files({}, {path: actual}, {}, {path: stored}, {})
        self.assertEqual(unexpected, [])
        self.assertEqual(expected, [path])

    def test_only_reviewed_pristine_removed_old_package_paths_are_allowed(self):
        directory = '/usr/share/thingsboard/data/upgrade/basic'
        script = directory + '/schema_update.sql'
        before = {directory: {'type': 'directory', 'mode': 0o755, 'uid': 105, 'gid': 105, 'xattrs': {}},
                  script: file_entry('pristine-old-script')}
        old = copy.deepcopy(before)
        old[directory]['mode'] |= stat.S_IFDIR
        with patch.object(deployment, 'REVIEWED_OFFICIAL_REMOVALS', {directory, script}):
            unexpected, expected = deployment.assess_files(before, {}, old, {}, {})
            self.assertEqual(unexpected, [])
            self.assertEqual(set(expected), {directory, script})
            for change in ({'sha256': 'site-modified'}, {'uid': 0}, {'xattrs': {'acl': 'custom'}}):
                with self.subTest(change=change):
                    changed = copy.deepcopy(before)
                    changed[script].update(change)
                    self.assertIn(script, deployment.assess_files(changed, {}, old, {}, {})[0])

    def test_unreviewed_pristine_old_package_removal_is_rejected(self):
        path = '/usr/share/thingsboard/data/user-resource.json'
        original = {path: file_entry('pristine')}
        self.assertEqual(deployment.assess_files(original, {}, original, {}, {})[0], [path])

    def test_source_compatibility_patch_preserves_other_site_settings_and_is_idempotent(self):
        original = ('server:\n  # Server SSL configuration\n  ssl:\n    enabled: true\n'
                    'site_setting: SYNTHETIC_SITE_VALUE\n'
                    'spring.web.resources.chain:\n  enabled: true\n')
        merged = deployment.reconcile_yml(original)
        self.assertIn('site_setting: SYNTHETIC_SITE_VALUE', merged)
        self.assertIn(deployment.TOMCAT_BLOCK, merged)
        self.assertIn(deployment.JSON_MAPPER, merged)
        self.assertEqual(deployment.reconcile_yml(merged), merged)

    def test_retained_tomcat_setting_is_preserved_and_incompatible_mapper_rejected(self):
        original = ('server:\n  tomcat:\n    max-parameter-count: 12000\n'
                    'spring.web.resources.chain:\n  enabled: true\n')
        merged = deployment.reconcile_yml(original)
        self.assertIn('max-parameter-count: 12000', merged)
        self.assertNotIn(deployment.TOMCAT_BLOCK, merged)
        with self.assertRaisesRegex(deployment.DeploymentError, 'requires_review'):
            deployment.reconcile_yml(original + 'spring.http.converters.preferred-json-mapper: jackson3\n')

    def test_modified_legacy_resource_policy_is_not_guessed(self):
        with self.assertRaisesRegex(deployment.DeploymentError, 'requires_review'):
            deployment.reconcile_yml('spring.resources.chain:\n  compressed: "false"\n')

    def test_reviewed_package_updates_new_migration_and_dpkg_dist_are_allowed(self):
        path = '/usr/share/thingsboard/data/upgrade/lts/4.4.1.0/schema_update.sql'
        config = '/usr/share/thingsboard/conf/thingsboard.yml'
        old = {config: file_entry('old')}
        incoming = {config: file_entry('new'), path: file_entry('migration')}
        before = {config: file_entry('site-modified')}
        after = {**before, config + '.dpkg-dist': file_entry('new'), path: file_entry('migration')}
        unexpected, expected = deployment.assess_files(before, after, old, incoming, {})
        self.assertEqual(unexpected, [])
        self.assertEqual(set(expected), {path, config + '.dpkg-dist'})

    def test_pristine_package_file_can_adopt_exact_new_payload(self):
        path = '/usr/share/thingsboard/conf/thingsboard.yml'
        unexpected, expected = deployment.assess_files({path: file_entry('old')}, {path: file_entry('new')},
                                                       {path: file_entry('old')}, {path: file_entry('new')}, {})
        self.assertEqual(unexpected, [])
        self.assertEqual(expected, [path])

    def test_site_config_cannot_be_replaced_by_new_package_default(self):
        path = '/usr/share/thingsboard/conf/thingsboard.yml'
        unexpected, expected = deployment.assess_files({path: file_entry('site')}, {path: file_entry('new')},
                                                       {path: file_entry('old')}, {path: file_entry('new')}, {})
        self.assertEqual(unexpected, [path])
        self.assertEqual(expected, [])

    def test_config_reconciliation_accepts_only_the_precomputed_hash(self):
        path = '/usr/share/thingsboard/conf/thingsboard.yml'
        plan = {'path': path, 'reconciled_sha256': 'reviewed'}
        for checksum, accepted in [('reviewed', True), ('unexpected', False)]:
            with self.subTest(checksum=checksum):
                unexpected, _ = deployment.assess_files({path: file_entry('site')}, {path: file_entry(checksum)},
                                                        {}, {}, plan)
                self.assertEqual(not unexpected, accepted)

    def test_permission_or_acl_change_is_not_allowed_by_matching_package_content(self):
        path = '/usr/share/thingsboard/conf/thingsboard.yml'
        for change in ({'mode': 0o777}, {'uid': 0}, {'xattrs': {'system.posix_acl_access': 'changed'}}):
            with self.subTest(change=change):
                unexpected, _ = deployment.assess_files({path: file_entry('old')},
                    {path: {**file_entry('new'), **change}}, {path: file_entry('old')},
                    {path: file_entry('new')}, {})
                self.assertEqual(unexpected, [path])

    def test_reviewed_extension_marker_can_adopt_its_incoming_package_mode(self):
        path = str(deployment.EXTENSIONS / '.gitkeep')
        old = {**file_entry(hashlib.sha256(b'').hexdigest(), size=0), 'mode': 0o664}
        incoming = {**old, 'mode': 0o600}
        result = deployment.assess_files({path: old}, {path: incoming}, {path: old}, {path: incoming}, {})
        self.assertEqual(result, ([], [path]))

    def test_extension_marker_mode_exception_requires_the_verified_payload_entries(self):
        path = str(deployment.EXTENSIONS / '.gitkeep')
        old = {**file_entry(hashlib.sha256(b'').hexdigest(), size=0), 'mode': 0o664}
        incoming = {**old, 'mode': 0o600}
        changes = (
            ({**old, 'sha256': 'site-modified', 'bytes': 14}, incoming),
            ({**old, 'xattrs': {'system.posix_acl_access': 'site-acl'}}, incoming),
            (old, {**incoming, 'mode': 0o640}),
            (old, {**incoming, 'uid': 0}),
            (old, {**incoming, 'gid': 0}),
            (old, {**incoming, 'xattrs': {'system.posix_acl_access': 'changed-acl'}}),
        )
        for before, after in changes:
            with self.subTest(before=before, after=after):
                result = deployment.assess_files({path: before}, {path: after}, {path: old}, {path: incoming}, {})
                self.assertEqual(result, ([path], []))

    def test_other_packaged_changes_do_not_use_the_extension_marker_exception(self):
        path = str(deployment.EXTENSIONS / '.gitkeep')
        old = {**file_entry(hashlib.sha256(b'').hexdigest(), size=0), 'mode': 0o664}
        incoming = {**old, 'mode': 0o600}
        nonempty = {**old, 'bytes': 1, 'sha256': hashlib.sha256(b'x').hexdigest()}
        symlink = {'type': 'symlink', 'target': '/elsewhere', 'mode': 0o664, 'uid': old['uid'],
                   'gid': old['gid'], 'xattrs': {}}
        changes = (
            (str(deployment.EXTENSIONS / 'another-marker'), old, incoming),
            (path, nonempty, {**nonempty, 'mode': 0o600}),
            (path, symlink, {**symlink, 'mode': 0o600}),
            (path, old, {**incoming, 'mode': 0o640}),
            (path, old, {**incoming, 'uid': 0}),
            (path, old, {**incoming, 'gid': 0}),
            (path, old, {**incoming, 'xattrs': {'system.posix_acl_access': 'changed-acl'}}),
        )
        for name, previous, candidate in changes:
            with self.subTest(name=name, previous=previous, candidate=candidate):
                result = deployment.assess_files({name: previous}, {name: candidate},
                                                 {name: previous}, {name: candidate}, {})
                self.assertEqual(result, ([name], []))

    def test_runtime_cache_content_may_change_but_its_permissions_may_not(self):
        path = deployment.RUNTIME_CACHE
        before, after = {path: file_entry('old')}, {path: file_entry('new')}
        self.assertEqual(deployment.unchanged_differences(before, after, runtime=True), [])
        after[path]['mode'] = 0o777
        self.assertEqual(deployment.unchanged_differences(before, after, runtime=True), [path])

    def test_unowned_new_file_or_removal_is_rejected(self):
        self.assertEqual(deployment.assess_files({}, {'/var/lib/thingsboard/unowned': file_entry('x')}, {}, {}, {})[0],
                         ['/var/lib/thingsboard/unowned'])
        self.assertEqual(deployment.assess_files({'/etc/thingsboard/site.conf': file_entry('x')}, {}, {}, {}, {})[0],
                         ['/etc/thingsboard/site.conf'])


class PackageBindingTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='isolated-test-', dir=DIRECTORY)
        self.addCleanup(self.directory.cleanup)
        self.artifact = pathlib.Path(self.directory.name, 'release.deb')
        self.rollback = pathlib.Path(self.directory.name, 'rollback.deb')
        self.artifact.write_bytes(b'release')
        self.rollback.write_bytes(b'rollback')
        self.site = {
            'ssh_user': 'operator', 'hostname': 'thingsboard.example.test', 'machine_hostname': 'thingsboard',
            'url': 'https://thingsboard.example.test', 'database': 'thingsboard', 'queue_container': 'test-kafka',
            'required_listeners': ['tcp:443', 'udp:5686'], 'old_package_version': '4.4.1-1',
            'old_application_version': '4.4.1', 'old_source_commit': 'c' * 40,
            'old_sha256': prepare_config.checksum(self.rollback), 'baseline_schema_version': 4004001000,
            'extension_hashes': {}, 'license_eligible_for_release': True,
        }
        self.release = {
            'build_complete': True, 'git_dirty': True, 'source_commit': prepare_config.UPSTREAM_SOURCE,
            'source_tree': 'a' * 40, 'source_patch_sha256': 'b' * 64,
            'package_version': '4.4.2-1+makson.a+p' + 'b' * 12,
            'application_version': '4.4.2+m-a', 'expected_schema_version': 4004002000,
            'sha256': prepare_config.checksum(self.artifact),
        }

    def test_release_configuration_binds_both_artifacts_and_patch(self):
        config = prepare_config.prepare(self.release, self.site, self.artifact, self.rollback)
        self.assertEqual(config['incoming_filename'], self.artifact.name)
        self.assertEqual(config['old_filename'], self.rollback.name)
        self.assertEqual(config['source_patch_sha256'], 'b' * 64)
        self.assertEqual(config['target_schema_version'], 4004002000)

    def test_artifact_drift_and_ineligible_site_are_rejected(self):
        self.site['license_eligible_for_release'] = False
        with self.assertRaisesRegex(ValueError, 'entitlement_unconfirmed'):
            prepare_config.prepare(self.release, self.site, self.artifact, self.rollback)
        self.site['license_eligible_for_release'] = True
        self.rollback.write_bytes(b'different')
        with self.assertRaisesRegex(ValueError, 'rollback_artifact_checksum_mismatch'):
            prepare_config.prepare(self.release, self.site, self.artifact, self.rollback)

    def test_https_origin_must_match_private_ssh_destination(self):
        self.site['url'] = 'https://unrelated.example.test'
        with self.assertRaisesRegex(ValueError, 'invalid_https_origin'):
            prepare_config.prepare(self.release, self.site, self.artifact, self.rollback)


class ExtensionCompatibilityTest(unittest.TestCase):
    def test_old_resolvable_method_missing_in_new_package_blocks_release(self):
        owner = 'example/Dependency'
        key = (10, owner, 'method', '()V')
        extension = pathlib.Path('extension.jar')
        types_in_jar = {'example/Extension': ('example/Extension', 1, [], {}, {key}, {owner})}
        old_app = Mock()
        new_app = Mock()
        old_app.load.return_value = new_app.load.return_value = (owner, 1, [], {}, set(), set())
        old_app.resolve.return_value = 1
        new_app.resolve.return_value = None
        with patch.object(verify_extensions, 'ApplicationClasses', side_effect=[old_app, new_app]), \
             patch.object(verify_extensions, 'checked_types', return_value=types_in_jar):
            with self.assertRaisesRegex(verify_extensions.LinkageError, 'member_linkage_changed'):
                verify_extensions.verify(None, None, [extension])


if __name__ == '__main__':
    unittest.main(verbosity=2)
