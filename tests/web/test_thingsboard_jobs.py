import hashlib
import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
JOBS = ROOT / 'Jenkinsfile/web/thingsboard'
SPEC = importlib.util.spec_from_file_location('thingsboard_deb', JOBS / 'release/verify_deb.py')
DEB = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(DEB)


class ThingsBoardReleaseTest(unittest.TestCase):
    def test_debian_package_requires_java_25_and_font_runtime(self):
        header = (
            'Package: thingsboard\nVersion: 4.4.2-1+makson.a+p0123456789ab\nArchitecture: all\n'
            'Depends: openjdk-25-jre | java25-runtime | openjdk-25-jre-headless, '
            'fontconfig, fonts-dejavu-core, libharfbuzz0b\n'
        )
        with patch.object(DEB.subprocess, 'check_output', return_value=header):
            self.assertEqual(DEB.verify_deb_header(Path('package.deb'), '4.4.2-1+makson.a+p0123456789ab')['Package'],
                             'thingsboard')
        with patch.object(DEB.subprocess, 'check_output', return_value=header.replace(', libharfbuzz0b', '')):
            with self.assertRaisesRegex(SystemExit, 'Font dependencies'):
                DEB.verify_deb_header(Path('package.deb'), '4.4.2-1+makson.a+p0123456789ab')

    def test_test_reports_require_scoped_suites_and_count_actual_tests(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp)
            for module, required in DEB.TEST_SCOPE.items():
                directory = source / module / 'target/surefire-reports'
                directory.mkdir(parents=True)
                for name in required or {'ModuleTest'}:
                    (directory / f'TEST-{name}.xml').write_text(
                        f'<testsuite name="org.thingsboard.{name}" tests="2" failures="0" errors="0" skipped="0"/>'
                    )
            self.assertEqual(DEB.verify_tests(source)['application']['ProjectInfoTest']['tests'], 2)
            report = source / 'application/target/surefire-reports/TEST-ProjectInfoTest.xml'
            report.write_text(report.read_text().replace('skipped="0"', 'skipped="2"'))
            with self.assertRaisesRegex(SystemExit, 'Focused suite did not run in full'):
                DEB.verify_tests(source)
            report.unlink()
            with self.assertRaisesRegex(SystemExit, 'focused suite reports are missing'):
                DEB.verify_tests(source)


class ThingsBoardDeployTest(unittest.TestCase):
    def test_approval_precedes_the_only_stage_that_invokes_ssh(self):
        pipeline = (JOBS / 'deploy/Jenkinsfile').read_text()
        verify = pipeline.index('worker.sh" verify')
        approval = pipeline.index("input id: 'ApproveThingsBoardDeploy'")
        activate = pipeline.index('worker.sh" activate')
        self.assertLess(verify, approval)
        self.assertLess(approval, activate)
        self.assertIn("release.result != 'SUCCESS'", pipeline)
        self.assertIn('TB_DEPLOY_TARGET', pipeline)
        self.assertIn("['verify-only', 'activate-production']", pipeline)

    def test_worker_verifies_artifact_offline_and_rejects_changed_provenance(self):
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)
            release = cwd / 'release'
            release.mkdir()
            artifact = release / DEB.DEB_NAME
            artifact.write_bytes(b'example Debian package bytes')
            checksum = hashlib.sha256(artifact.read_bytes()).hexdigest()
            patch_sha256 = 'a' * 64
            metadata = {
                'build_complete': True,
                'git_dirty': True,
                'source_commit': '1a752bb67f83690630ce92ef67310bb35d6badd9',
                'source_patch_sha256': patch_sha256,
                'source_tree': 'b' * 40,
                'application_version': DEB.APP_VERSION,
                'package_version': f'{DEB.BASE_VERSION}-1+makson.a+p{patch_sha256[:12]}',
                'artifact': f'release/{artifact.name}',
                'bytes': artifact.stat().st_size,
                'sha256': checksum,
            }
            (release / 'release.json').write_text(json.dumps(metadata))
            (release / f'{artifact.name}.sha256').write_text(f'{checksum}  {artifact.name}\n')
            env = {
                **os.environ,
                'MODE': 'verify-only',
                'RELEASE_BUILD': '51',
                'DEB_SHA256': checksum,
                'SOURCE_PATCH_SHA256': patch_sha256,
            }
            command = ['bash', str(JOBS / 'deploy/worker.sh'), 'verify']
            subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, check=True)
            candidate = json.loads((cwd / 'deploy-evidence/candidate.json').read_text())
            self.assertEqual(candidate['release_build'], '51')
            self.assertEqual(candidate['source_tree'], 'b' * 40)
            env['SOURCE_PATCH_SHA256'] = 'c' * 64
            result = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('does not match the reviewed release identity', result.stderr)
