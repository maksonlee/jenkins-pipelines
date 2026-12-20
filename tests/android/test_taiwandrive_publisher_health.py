"""android/taiwandrive/publisher-health only reads: the public index and a copy of the server's health record.

The job's shell step runs here with fake ssh, git and python3 commands, so no host or network is involved.
"""

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
JOB = (ROOT / "Jenkinsfile/android/taiwandrive/publisher-health/Jenkinsfile").read_text(encoding="utf-8")


def code(text):
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("//"))


def shell_step(text):
    (step,) = re.findall(r"sh '''(#!/bin/bash\n.*?)'''", text, re.S)
    return step.replace("\\\\", "\\")


class PublisherHealthJobTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.ws = Path(directory.name)
        self.bin = self.ws / "fake-bin"
        self.bin.mkdir()
        self.calls = self.ws / "calls.log"
        self.exe("git", 'echo 0123456789abcdef0123456789abcdef01234567\n')
        self.exe("python3", f'echo "python3 $*" >> "{self.calls}"\n'
                            '[ -f status.json ] && echo "status: $(cat status.json)" >> "' + str(self.calls) + '"\n'
                            'exit "${PYTHON_EXIT:-0}"\n')

    def exe(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/bash\n" + body, encoding="utf-8")
        path.chmod(0o755)

    def run_step(self, **env):
        script = self.ws / "step.sh"
        script.write_text(shell_step(JOB), encoding="utf-8")
        environ = dict(os.environ, PATH=f"{self.bin}{os.pathsep}{os.environ['PATH']}",
                       STATUS_HOST="admin@status.example", INDEX_URL="https://updates.example/index.json", **env)
        return subprocess.run(["bash", str(script)], cwd=self.ws, env=environ, capture_output=True, text=True)

    def test_it_runs_daily_reads_no_secret_and_changes_nothing(self):
        body = code(JOB)
        self.assertIn("cron('H 11 * * *')", body)
        for forbidden in ("withCredentials", "withVault", "sshagent", "input(", "sudo", "systemctl"):
            self.assertNotIn(forbidden, body)
        self.assertEqual(["vault-github-ssh"], re.findall(r"credentialsId: '([^']+)'", body))
        self.assertIn("url: 'git@github.com:maksonlee/taiwandrive.git'", body)
        self.assertIn("poll: false", body)
        self.assertIn("INDEX_URL = 'https://taiwandrive.maksonlee.com/updates/channels/stable-v1/index.json'", body)
        commands = [line for line in shell_step(JOB).splitlines() if "ssh " in line]
        self.assertEqual(1, len(commands))
        self.assertIn('ssh -o BatchMode=yes -o ConnectTimeout=20 "$STATUS_HOST" cat /var/lib/taiwandrive/health/status.json',
                      commands[0])

    def test_the_check_reads_the_copied_record(self):
        self.exe("ssh", 'echo "{\\"health\\": {}}"\n')
        result = self.run_step()
        self.assertEqual(0, result.returncode, result.stderr)
        calls = self.calls.read_text().splitlines()
        self.assertEqual(["python3 -I taiwandrive/deploy/publisher_health.py check-remote --index-url "
                          "https://updates.example/index.json --status-file status.json",
                          'status: {"health": {}}'], calls)

    def test_a_failed_copy_still_runs_the_check_without_a_record(self):
        self.exe("ssh", 'echo partial\nexit 255\n')
        result = self.run_step()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("Could not copy the server's health record from admin@status.example", result.stdout)
        self.assertEqual(1, len(self.calls.read_text().splitlines()))  # no status.json for check-remote
        self.assertFalse((self.ws / "status.json").exists())

    def test_a_problem_found_by_the_check_fails_the_build(self):
        self.exe("ssh", 'echo "{}"\n')
        self.assertEqual(1, self.run_step(PYTHON_EXIT="1").returncode)


if __name__ == "__main__":
    unittest.main()
