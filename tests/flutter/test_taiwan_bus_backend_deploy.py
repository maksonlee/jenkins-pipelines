"""taiwan-bus-app's backend deploy runs the backend's PyPI packages only in its container, never on the agent.

The job's two shell steps run here as the Jenkinsfile has them, with fake docker, ssh and Python commands and a
fixture checkout, so no container is started and no host is contacted.
"""

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
JOB = ROOT / "Jenkinsfile/flutter/taiwan-bus-app/backend-deploy"
IMAGE = "sha256:" + "ab" * 32


def shell_steps():
    """The Jenkinsfile's `sh '''...'''` scripts, with Groovy's escaped backslashes undone."""
    text = (JOB / "Jenkinsfile").read_text(encoding="utf-8")
    blocks = re.findall(r"sh '''(#!/bin/bash\n.*?)'''", text, re.S)
    return [block.replace("\\\\", "\\") for block in blocks]


class BackendDeployTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.ws = Path(directory.name)
        self.bin = self.ws / "fake-bin"
        self.bin.mkdir()
        self.calls = self.ws / "calls.log"
        # docker: `build` prints the image, `image inspect` succeeds, `run` records its arguments; a test run says OK.
        self.exe("docker", f"""printf 'docker %s\\n' "$*" >> "{self.calls}"
case "$1" in
  build) echo {IMAGE} ;;
  image) exit 0 ;;
  run) case "$*" in *unittest*) printf 'Ran 3 tests in 0.1s\\n\\nOK\\n' ;; esac ;;
  *) exit 1 ;;
esac
""")
        self.exe("ssh", f"""printf 'ssh %s\\n' "$*" >> "{self.calls}"
case "${{*: -1}}" in
  'cat /opt/taiwan-bus-app/DEPLOYED_REVISION') echo 0123456789ab ;;
  *) exit 1 ;;
esac
""")
        for name in ("python", "python3", "pip", "pip3"):
            self.exe(name, f"""printf 'HOST {name} %s\\n' "$*" >> "{self.calls}"; exit 1\n""")
        # The checkout: the edge scripts the job calls, in a repository that does not know the deployed revision.
        edge = self.ws / "source/deploy/home-proxy"
        edge.mkdir(parents=True)
        (edge / "read-active-config.sh").write_text(
            f"#!/bin/bash\nprintf 'edge-read %s\\n' \"$*\" >> \"{self.calls}\"\necho config\n")
        (edge / "verify-active-config.sh").write_text("#!/bin/bash\ncat > /dev/null\n")
        for script in edge.iterdir():
            script.chmod(0o755)
        subprocess.run(["git", "init", "--quiet", str(self.ws / "source")], check=True)

    def exe(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/bash\n" + body, encoding="utf-8")
        path.chmod(0o755)

    def run_step(self, script, extra=""):
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "VIRTUAL_ENV")}
        env.update(WORKSPACE=str(self.ws), PROXY_HOST="admin@proxy.invalid", DEPLOY_HOST="admin@osm.invalid",
                   RELEASE_COMMIT="f" * 40, DEPLOYED_PATHS="backend",
                   PATH=f"{self.bin}{os.pathsep}{env['PATH']}")
        return subprocess.run(["bash", "-c", script + extra], cwd=self.ws, env=env, capture_output=True, text=True)

    def docker_runs(self):
        return [line for line in self.calls.read_text().splitlines() if line.startswith("docker run ")]

    def test_the_jenkinsfile_has_the_two_steps(self):
        self.assertEqual(len(shell_steps()), 2)

    def test_the_check_stage_installs_and_tests_only_in_the_container(self):
        result = self.run_step(shell_steps()[0])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = self.calls.read_text()
        self.assertNotIn("HOST ", calls)
        self.assertEqual((self.ws / "backend-image.txt").read_text().strip(), IMAGE)
        venv, pip, tests = self.docker_runs()
        mount = f"-v {self.ws}:{self.ws}"
        for run in (venv, pip, tests):
            self.assertIn(mount, run)
            self.assertIn(f" {IMAGE} ", run)
            self.assertIn("--user ", run)
        self.assertIn("python3 -m venv venv", venv)
        self.assertIn("venv/bin/python -m pip install", pip)
        self.assertIn("-c source/constraints.txt", pip)
        self.assertNotIn("--network none", pip)
        self.assertIn("--network none", tests)
        self.assertIn(f"-w {self.ws}/source ", tests)
        self.assertIn(f"{self.ws}/venv/bin/python -m unittest discover -s tests", tests)
        # The edge check and the comparison stay on the agent, with SSH.
        self.assertIn("edge-read admin@proxy.invalid", calls)
        self.assertIn("ssh -o BatchMode=yes", calls)
        self.assertIn("Edge contract: OK", result.stdout)
        self.assertIn("Ran 3 tests", result.stdout)

    def test_a_failing_test_run_fails_the_stage(self):
        self.exe("docker", f"""printf 'docker %s\\n' "$*" >> "{self.calls}"
case "$1" in build) echo {IMAGE} ;; run) case "$*" in *unittest*) echo 'FAILED (failures=1)'; exit 1 ;; esac ;; esac
""")
        result = self.run_step(shell_steps()[0])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("FAILED (failures=1)", result.stdout)
        self.assertNotIn("ssh -o BatchMode=yes", self.calls.read_text())

    def test_deploy_sh_finds_a_python_that_runs_in_the_container_without_a_network(self):
        (self.ws / "backend-image.txt").write_text(IMAGE + "\n")
        deploy = shell_steps()[1]
        cut = 'export PATH="$WORKSPACE/container-bin:$PATH"\n'
        self.assertEqual(deploy.count(cut), 1)
        self.assertNotIn("venv/bin:$PATH", deploy)
        # What deploy.sh does before it uploads: its tests, with `python`, from the checkout.
        result = self.run_step(deploy[:deploy.index(cut) + len(cut)],
                               '(cd "$WORKSPACE/source" && python -m unittest discover -s tests)\n')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("HOST ", self.calls.read_text())
        (run,) = self.docker_runs()
        self.assertIn("--network none", run)
        self.assertIn(f"-v {self.ws}:{self.ws}", run)
        self.assertIn(f"-w {self.ws}/source ", run)
        self.assertIn(f" {IMAGE} {self.ws}/venv/bin/python -m unittest discover -s tests", run)

    def test_the_deploy_stage_stops_without_the_check_stage_image(self):
        self.exe("docker", f"""printf 'docker %s\\n' "$*" >> "{self.calls}"; [ "$1" != image ]\n""")
        (self.ws / "backend-image.txt").write_text(IMAGE + "\n")
        result = self.run_step(shell_steps()[1])
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("ssh ", self.calls.read_text())

    def test_the_image_is_ubuntu_by_digest_with_its_python(self):
        dockerfile = (JOB / "Dockerfile").read_text(encoding="utf-8")
        self.assertRegex(dockerfile, r"(?m)^FROM docker\.io/library/ubuntu@sha256:[0-9a-f]{64}$")
        self.assertIn("python3 python3-venv", dockerfile)


if __name__ == "__main__":
    unittest.main()
