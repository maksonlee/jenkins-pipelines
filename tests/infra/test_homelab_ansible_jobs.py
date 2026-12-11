"""homelab-ansible's CI stays offline and secret-free, and its weekly check only reads the hosts.

The CI's checks.sh and the weekly check's shell step run here with fake python3, ansible and ansible-playbook
commands, so no test, container or host is involved.
"""

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
JOBS = ROOT / "Jenkinsfile/infra/homelab-ansible"
CI = (JOBS / "ci/Jenkinsfile").read_text(encoding="utf-8")
CHECK = (JOBS / "check/Jenkinsfile").read_text(encoding="utf-8")
PLAYBOOKS = ("nginx", "certbot", "php", "sudo", "ssh", "time", "updates", "zabbix_agent", "services", "certbot_check")


def shell_steps(text):
    """The Jenkinsfile's `sh '''...'''` scripts, with Groovy's escaped backslashes undone."""
    return [b.replace("\\\\", "\\") for b in re.findall(r"sh '''(#!/bin/bash\n.*?)'''", text, re.S)]


def code(text):
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("//"))


class Fakes(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.ws = Path(directory.name)
        self.bin = self.ws / "fake-bin"
        self.bin.mkdir()
        self.calls = self.ws / "calls.log"

    def exe(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/bash\n" + body, encoding="utf-8")
        path.chmod(0o755)

    def run_bash(self, args, cwd):
        env = dict(os.environ, PATH=f"{self.bin}{os.pathsep}{os.environ['PATH']}")
        return subprocess.run(["bash", *args], cwd=cwd, env=env, capture_output=True, text=True)


class CiJobTest(Fakes):
    def test_the_ci_polls_reads_no_secret_and_runs_without_a_network(self):
        body = code(CI)
        self.assertIn("pollSCM('H/10 * * * *')", body)
        self.assertNotIn("githubPush()", body)
        for forbidden in ("withCredentials", "withVault", "sshagent", "ssh ", "ansible-playbook"):
            self.assertNotIn(forbidden, body)
        self.assertEqual(re.findall(r"credentialsId: '([^']+)'", body), ["vault-github-ssh"])
        self.assertIn("url: 'git@github.com:maksonlee/homelab-ansible.git'", body)
        self.assertIn("checkout(scm: scm, poll: false, changelog: false)", body)
        (step,) = [s for s in shell_steps(CI) if "docker run" in s]
        self.assertIn("--network none", step)
        self.assertIn('-w "$WORKSPACE/homelab-ansible"', step)
        self.assertIn('bash "$WORKSPACE/$job/checks.sh"', step)

    def test_the_image_is_ubuntu_by_digest_with_the_control_nodes_tools(self):
        dockerfile = (JOBS / "ci/Dockerfile").read_text(encoding="utf-8")
        self.assertRegex(dockerfile, r"(?m)^FROM docker\.io/library/ubuntu@sha256:[0-9a-f]{64}$")
        for package in ("ansible-core", "sudo ", "sudo-rs", "openssh-client", "php8.5-cli", "git"):
            self.assertIn(package, dockerfile)

    def checks(self, unittest_out, unittest_rc=0):
        repo = self.ws / "repo"
        (repo / "playbooks").mkdir(parents=True)
        for name in ("check", "patch", "sudo"):
            (repo / "playbooks" / f"{name}.yml").write_text("---\n")
        self.exe("ansible", "echo 'ansible [core 2.20.1]'\n")
        self.exe("python3", f"""case "$*" in
  --version) echo 'Python 3.14.4' ;;
  '-m unittest discover -s tests -v') printf '%b' '{unittest_out}' >&2; exit {unittest_rc} ;;
  *) exit 9 ;;
esac
""")
        self.exe("ansible-playbook", f"""printf 'ansible-playbook %s\\n' "$*" >> "{self.calls}"\n""")
        return self.run_bash([str(JOBS / "ci/checks.sh")], repo)

    def test_checks_run_the_tests_and_a_syntax_check_of_every_playbook(self):
        result = self.checks("test_a (t.T) ... ok\\n\\nRan 1 test in 0.1s\\n\\nOK\\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OK", result.stdout)
        self.assertEqual(self.calls.read_text().splitlines(), [
            "ansible-playbook --syntax-check playbooks/check.yml",
            "ansible-playbook --syntax-check -e patch_hosts=all playbooks/patch.yml",
            "ansible-playbook --syntax-check playbooks/sudo.yml",
        ])

    def test_a_skipped_test_fails_the_checks(self):
        result = self.checks(
            "test_a (t.T) ... skipped 'no visudo installed here'\\n\\nRan 1 test\\n\\nOK (skipped=1)\\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("the image lacks a tool", result.stderr)
        self.assertFalse(self.calls.exists())

    def test_a_failing_test_fails_the_checks_and_shows_the_output(self):
        result = self.checks("test_a (t.T) ... FAIL\\n\\nFAILED (failures=1)\\n", unittest_rc=1)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("FAILED (failures=1)", result.stdout)
        self.assertFalse(self.calls.exists())


class CheckJobTest(Fakes):
    def test_the_check_runs_weekly_reads_no_secret_and_archives_its_logs(self):
        body = code(CHECK)
        self.assertIn("cron('H 4 * * 1')", body)
        for forbidden in ("withCredentials", "withVault", "--diff", "vault-password", "VAULT"):
            self.assertNotIn(forbidden, body)
        self.assertEqual(re.findall(r"credentialsId: '([^']+)'", body), ["vault-github-ssh"])
        self.assertIn("checkout(scm: scm, poll: false, changelog: false)", body)
        self.assertIn("'logs nginx certbot php sudo ssh time updates zabbix_agent services certbot_check'", body)
        self.assertIn("unstable(", body)
        self.assertIn("archiveArtifacts(artifacts: 'logs/*'", body)

    def test_the_step_runs_each_playbook_in_check_mode_and_keeps_its_status(self):
        (step,) = [s for s in shell_steps(CHECK) if "ansible-playbook" in s]
        (self.ws / "homelab-ansible").mkdir()
        self.exe("ansible-playbook", f"""[ "$1" = --version ] && {{ echo 'ansible-playbook [core 2.20.1]'; exit 0; }}
printf 'ansible-playbook %s stdin=%s\\n' "$*" "$(cat | wc -c)" >> "{self.calls}"
echo "log of $1"
case "$1" in playbooks/certbot.yml) exit 2 ;; esac
""")
        result = self.run_bash(["-c", step], self.ws)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.calls.read_text().splitlines(),
                         [f"ansible-playbook playbooks/{p}.yml --check stdin=0" for p in PLAYBOOKS])
        for playbook in PLAYBOOKS:
            self.assertEqual((self.ws / f"logs/{playbook}.log").read_text(), f"log of playbooks/{playbook}.yml\n")
            self.assertEqual((self.ws / f"logs/{playbook}.rc").read_text(), "2\n" if playbook == "certbot" else "0\n")


if __name__ == "__main__":
    unittest.main()
