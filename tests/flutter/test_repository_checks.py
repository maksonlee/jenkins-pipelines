"""Exercise the Flutter repository checks hook script with a fake docker, without Jenkins or a container."""

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASH = os.environ.get("BASH", "bash")
SCRIPT = (ROOT / "resources/flutter/repository-checks.sh").read_text(encoding="utf-8")
STEP = (ROOT / "vars/flutterAndroid.groovy").read_text(encoding="utf-8")
IMAGE = "mcr.microsoft.com/playwright@sha256:fixture"
RESOURCES = "--cpus=4 --memory=6g --memory-reservation=2g --memory-swap=7g"


class RepositoryChecksTest(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.workspace = Path(workspace.name)
        (self.workspace / "source").mkdir()
        self.calls = self.workspace / "calls"
        self.tools = self.workspace / "tools"
        self.tools.mkdir()
        container_tmp = self.workspace / "container-tmp"
        container_tmp.mkdir()

        def tool(name, body):
            path = self.tools / name
            path.write_text("#!/bin/bash\n" + body)
            path.chmod(0o755)

        # A docker that runs the in-container script here, in the checkout as the container's /workspace.
        tool("docker", f"""printf 'docker %s\\n' "$*" >> "{self.calls}"
[[ $1 == run ]] || exit 0
shift
while (( $# )); do
    case $1 in
        -e) if [[ $2 == *=* ]]; then export "$2"; fi; shift 2 ;;
        -v|-w) shift 2 ;;
        bash) break ;;
        *) shift ;;
    esac
done
cd source
exec bash -s
""")
        tool("getent", f"""[[ $1 == passwd && -e "{container_tmp}/user" ]] && echo 'ci:x:1000:1000::/home/ci:/bin/bash' && exit 0
exit 2
""")
        tool("groupadd", f"""printf 'groupadd %s\\n' "$*" >> "{self.calls}"\n""")
        tool("useradd", f"""printf 'useradd %s\\n' "$*" >> "{self.calls}"; touch "{container_tmp}/user"\n""")
        tool("runuser", f"""printf 'runuser %s\\n' "$*" >> "{self.calls}"; shift 3; exec "$@"\n""")
        tool("node", "echo v26.0.0\n")
        tool("python3", "echo 'Python 3.12.3'\n")
        tool("git", "echo 'git version 2.43.0'\n")

    def hook(self, status=0):
        scripts = self.workspace / "source/scripts"
        scripts.mkdir(exist_ok=True)
        (scripts / "repository_checks.sh").write_text(
            'echo "hook in $(basename "$PWD") HOME=$HOME CI=$CI PYTHONDONTWRITEBYTECODE=$PYTHONDONTWRITEBYTECODE"\n'
            f"exit {status}\n"
        )

    def run_script(self, **settings):
        env = {name: value for name, value in os.environ.items()
               if name not in ("REPOSITORY_CHECKS_IMAGE", "BUILD_CONTAINER_RESOURCE_ARGS")}
        env.update(PATH=f"{self.tools}{os.pathsep}{env['PATH']}", **settings)
        result = subprocess.run([BASH], cwd=self.workspace, input=SCRIPT.encode(), capture_output=True, env=env)
        calls = self.calls.read_text().splitlines() if self.calls.exists() else []
        return result, calls

    def test_bash_syntax(self):
        result = subprocess.run([BASH, "-n"], input=SCRIPT.encode(), capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr.decode())

    def test_both_jobs_run_the_hook_when_the_project_has_one(self):
        body = STEP[STEP.index("def backendTests(Map config) {"):STEP.index("def prepareSigning()")]
        self.assertIn("if (fileExists('source/scripts/repository_checks.sh')) {", body)
        self.assertIn('withEnv(["REPOSITORY_CHECKS_IMAGE=${buildImages.playwright()}"])', body)
        self.assertIn("sh libraryResource('flutter/repository-checks.sh')", body)
        # The hook runs after the backend tests and the Play metadata validator, whichever of them runs.
        self.assertLess(body.index("flutter/validate-play-metadata.sh"), body.index("flutter/repository-checks.sh"))
        for job in ("flutterCi", "flutterRelease"):
            text = (ROOT / f"vars/{job}.groovy").read_text(encoding="utf-8")
            self.assertIn("flutterAndroid.backendTests(config)", text)

    def test_hook_runs_in_the_pinned_image_on_a_read_only_checkout_without_network(self):
        self.hook()
        result, calls = self.run_script(REPOSITORY_CHECKS_IMAGE=IMAGE, BUILD_CONTAINER_RESOURCE_ARGS=RESOURCES)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(calls[0], f"docker pull {IMAGE}")
        run = calls[1]
        self.assertTrue(run.startswith(f"docker run --rm -i {RESOURCES} --network none "), run)
        self.assertIn(f"-v {self.workspace}/source:/workspace:ro", run)
        self.assertEqual(run.count(" -v "), 1)
        self.assertIn("-w /workspace", run)
        self.assertTrue(run.endswith(f" {IMAGE} bash -s"), run)
        for forbidden in ("--privileged", "docker.sock", "--network host", "flutter-cache", "android-cache",
                          ".gradle", "vault", "--user"):
            self.assertNotIn(forbidden, run)
        self.assertEqual(calls[2:], [
            f"groupadd -g {os.getgid()} ci",
            f"useradd -m -u {os.getuid()} -g {os.getgid()} -s /bin/bash ci",
            "runuser -u ci -- env HOME=/home/ci bash scripts/repository_checks.sh",
        ])
        output = result.stdout.decode()
        self.assertIn("Node v26.0.0, Python 3.12.3, git version 2.43.0", output)
        self.assertIn("hook in source HOME=/home/ci CI=true PYTHONDONTWRITEBYTECODE=1", output)

    def test_a_failing_hook_fails_the_script(self):
        self.hook(status=3)
        result, _ = self.run_script(REPOSITORY_CHECKS_IMAGE=IMAGE)
        self.assertEqual(result.returncode, 3)

    def test_the_script_needs_an_image_and_the_hook(self):
        self.hook()
        result, calls = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("REPOSITORY_CHECKS_IMAGE", result.stderr.decode())
        self.assertEqual(calls, [])
        (self.workspace / "source/scripts/repository_checks.sh").unlink()
        result, calls = self.run_script(REPOSITORY_CHECKS_IMAGE=IMAGE)
        self.assertEqual(result.returncode, 2)
        self.assertIn("source/scripts/repository_checks.sh", result.stderr.decode())
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
