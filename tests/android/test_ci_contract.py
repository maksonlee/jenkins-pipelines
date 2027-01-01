"""Exercise the androidCi library scripts and Jenkins evidence contract without Gradle, Docker or Jenkins."""

import hashlib
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
BASH = os.environ.get("BASH", "bash")
STEP = (ROOT / "vars/androidCi.groovy").read_text(encoding="utf-8")
SCRIPTS = ROOT / "resources/android/ci"
COLLECT, BUILD, DEVICE, CHECKOUT, UNCHANGED, PYTHON, SKIP_CI = (
    (SCRIPTS / name).read_text(encoding="utf-8")
    for name in ("collect-evidence.sh", "gradle.sh", "device.sh", "checkout-verify.sh", "verify-unchanged.sh",
                 "python-tests.sh", "skip-ci.sh")
)

LEARN_CHESS = {
    "DEBUG_APK_MODULES": "app",
    "ANDROID_TEST_MODULES": "app",
    "LINT_MODULES": "app",
    "FLAT_APP_EVIDENCE": "true",
    "UNIT_TEST_TASKS": "app:testDebugUnitTest core/chess:test core/lesson:test tools/content-validator:test",
}
CLOUD_COST_WIDGETS = {
    "DEBUG_APK_MODULES": "apps/aws apps/aws-wear",
    "ANDROID_TEST_MODULES": "providers/aws apps/aws-wear",
    "LINT_MODULES": "apps/aws apps/aws-wear shared/core providers/aws",
    "FLAT_APP_EVIDENCE": "false",
    "UNIT_TEST_TASKS": "shared/core:testDebugUnitTest providers/aws:testDebugUnitTest",
}


class AndroidCiContractTest(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.workspace = Path(workspace.name)
        self.source = self.workspace / "source"
        self.source.mkdir()
        self.evidence = self.workspace / "evidence"
        self.evidence.mkdir()

    def collect(self, config, gradle_exit=0):
        return self.run_bash(COLLECT, self.workspace, {**config, "GRADLE_EXIT": str(gradle_exit)})

    def run_bash(self, script, cwd, settings):
        env = {name: value for name, value in os.environ.items() if not name.startswith("NATIVE_ANDROID_")}
        env.update({f"NATIVE_ANDROID_{key}": value for key, value in settings.items()})
        return subprocess.run([BASH], cwd=cwd, input=script.encode(), capture_output=True, env=env)

    def add(self, source, archive, content):
        path = self.source / source
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode())
        return archive, content.encode()

    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=ci@example.invalid", *args],
            cwd=self.source, capture_output=True, check=True, text=True,
        ).stdout.strip()

    def assert_evidence(self, expected):
        actual = {
            path.relative_to(self.evidence).as_posix(): path.read_bytes()
            for path in self.evidence.rglob("*") if path.is_file()
        }
        checksums = actual.pop("SHA256SUMS").decode().splitlines()
        self.assertEqual(actual, dict(expected))
        self.assertCountEqual([re.split(r" [ *]", line, maxsplit=1) for line in checksums], [
            [hashlib.sha256(content).hexdigest(), path]
            for path, content in expected
            if path.endswith(".apk")
        ])
        check = self.run_bash("sha256sum --check SHA256SUMS", self.evidence, {})
        self.assertEqual(check.returncode, 0, check.stderr.decode())

    def test_bash_syntax(self):
        for script in (COLLECT, BUILD, DEVICE, CHECKOUT, UNCHANGED, PYTHON, SKIP_CI):
            result = subprocess.run([BASH, "-n"], input=script.encode(), capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr.decode())

    def test_step_loads_every_script_and_uses_no_signing_material(self):
        loaded = set(re.findall(r"libraryResource\('android/ci/([^']+)'\)", STEP))
        self.assertEqual(loaded, {p.name for p in SCRIPTS.glob("*.sh")})
        for forbidden in ("keystoreVaultPath", "withVault", "upload_jks_b64", "rtUpload", "api.github.com"):
            self.assertNotIn(forbidden, STEP)
        self.assertIn("githubPush()", STEP)
        self.assertIn("archiveArtifacts artifacts: 'evidence/**,ci-evidence.tar.gz'", STEP)
        junit_steps = re.findall(r"^\s*junit ([^\n]+)$", STEP, re.M)
        self.assertEqual(len(junit_steps), 2)
        for step in junit_steps:
            self.assertIn("skipPublishingChecks: true", step)

    def test_skip_ci_applies_only_to_opted_in_push_builds(self):
        self.assertIn("honorSkipCi         : cfg.honorSkipCi == true", STEP)
        self.assertIn("config.honorSkipCi && !currentBuild.getBuildCauses('com.cloudbees.jenkins.GitHubPushCause').isEmpty()", STEP)
        self.assertIn('withEnv(["NATIVE_ANDROID_PREVIOUS_COMMIT=${androidCiPreviousCommit()}"])', STEP)
        self.assertIn("if (sh(returnStatus: true, script: libraryResource('android/ci/skip-ci.sh')) == 0) {", STEP)
        # The previous commit comes from the variable that every build sets right after its checkout.
        self.assertIn("build.buildVariables.NATIVE_ANDROID_SOURCE_COMMIT", STEP)
        self.assertIn("env.NATIVE_ANDROID_SOURCE_COMMIT = sh(", STEP)
        for stage in ("stage('Build and check debug')", "stage('Collect build evidence')"):
            when = STEP[STEP.index(stage):].split("steps {", 1)[0]
            self.assertIn("env.NATIVE_ANDROID_SKIPPED != 'true'", when)
        self.assertIn("currentBuild.result = 'NOT_BUILT'", STEP)

    def test_in_process_kotlin_is_opt_in(self):
        self.assertIn("kotlinInProcess     : cfg.kotlinInProcess == true", STEP)
        self.assertIn("if (config.kotlinInProcess) {\n        gradleArgs << '-Pkotlin.compiler.execution.strategy=in-process'", STEP)
        jobs = {p.parent.parent.name: p.read_text(encoding="utf-8") for p in ROOT.glob("Jenkinsfile/android/*/ci/Jenkinsfile")}
        self.assertEqual(sorted(name for name, text in jobs.items() if "kotlinInProcess: true" in text),
                         ["chinese-almanac", "cloud-cost-widgets", "taiwan-weather"])

    def test_more_memory_is_opt_in_and_bounded(self):
        self.assertIn("memoryGb            : (cfg.memoryGb ?: 6) as int", STEP)
        self.assertIn("buildContainer.resourceArgs(config.memoryGb)", STEP)
        limits = (ROOT / "vars/buildContainer.groovy").read_text()
        self.assertIn("def resourceArgs(int memoryGb = 6)", limits)
        self.assertIn("if (memoryGb < 6 || memoryGb > 10)", limits)
        jobs = {path.parent.parent.name: path.read_text() for path in (ROOT / "Jenkinsfile/android").glob("*/ci/Jenkinsfile")}
        pages = ["beepbeep", "bluetoothfinder", "ijing-learning", "learn-chess", "learn-go-board-game", "taiwan-weather"]
        self.assertEqual(pages, sorted(name for name, text in jobs.items() if "memoryGb:" in text))
        listed = {name for name, text in jobs.items() if "':app:testDebugPages'" in text}
        self.assertEqual(set(pages) - {"learn-chess"}, listed)  # nativeAndroidCi of learn-chess runs its page tests.
        for name in set(pages) - {"bluetoothfinder"}:  # Its summaryScript reads the results of the page tests itself.
            self.assertIn("'app': ['testDebugUnitTest', 'testDebugPages']", jobs[name])

    def test_project_properties_are_opt_in_and_never_name_signing(self):
        self.assertIn("gradleProperties    : (cfg.gradleProperties ?: [:]) as Map", STEP)
        self.assertIn("name.toString().toLowerCase().startsWith('signing')", STEP)
        self.assertIn('config.gradleProperties.each { name, value -> gradleArgs << "-P${name}=${value}" }', STEP)
        jobs = {path.parent.parent.name: path.read_text() for path in (ROOT / "Jenkinsfile/android").glob("*/ci/Jenkinsfile")}
        self.assertEqual(["bluetoothfinder"], sorted(name for name, text in jobs.items() if "gradleProperties:" in text))

    def test_bluetoothfinder_judges_the_whole_host_validation(self):
        job = (ROOT / "Jenkinsfile/android/bluetoothfinder/ci/Jenkinsfile").read_text()
        for setting in ("gradleProperties: [isolatedTestApp: 'true']", "trace: true", "summaryScript: 'tool/test/ci_host_gate.py'"):
            self.assertIn(setting, job)
        self.assertIn("unitTestTasks: ['app': ['testDebugUnitTest', 'testReleaseUnitTest']]", job)
        for task in ("testDebugUnitTest", "testReleaseUnitTest", "testDebugPages", "lintRelease", "compileReleaseKotlin", "processReleaseMainManifest"):
            self.assertIn(f"':app:{task}'", job)
        self.assertNotRegex(job, r"':app:(bundle|package|assemble)Release")

    def test_learn_chess_runs_the_checks_that_need_no_device(self):
        job = (ROOT / "Jenkinsfile/android/learn-chess/ci/Jenkinsfile").read_text()
        for setting in ("gradleTasks: ['nativeAndroidCi']", "trace: true", "['discover', '-s', 'tools/native-android-ci', '-v']",
                        "summaryScript: 'tools/native-android-ci/summarize_build.py'"):
            self.assertIn(setting, job)
        self.assertNotIn("deviceRunner", job)

    def test_python_suites_are_opt_in_validated_and_do_not_stop_the_gradle_tasks(self):
        self.assertIn("pythonSuites        : (cfg.pythonSuites ?: [:]) as Map,", STEP)
        stage = STEP[STEP.index("stage('Run Python tests')"):STEP.index("stage('Build and check debug')")]
        self.assertIn("config.pythonSuites && env.NATIVE_ANDROID_SKIPPED != 'true'", stage)
        self.assertIn("catchError(buildResult: 'FAILURE', stageResult: 'FAILURE', catchInterruptions: false)", stage)
        self.assertIn('"NATIVE_ANDROID_PYTHON_IMAGE=${buildImages.python()}"', STEP)
        for check in (r"/^[A-Za-z0-9_][A-Za-z0-9_.\/-]*\.txt$/", r"/^[A-Za-z0-9_][A-Za-z0-9_-]*$/", r"/^[A-Za-z0-9_.*\/-]+$/"):
            self.assertIn(check, STEP)
        jobs = {p.parent.parent.name: p.read_text(encoding="utf-8") for p in ROOT.glob("Jenkinsfile/android/*/ci/Jenkinsfile")}
        self.assertEqual(sorted(name for name, text in jobs.items() if "pythonSuites" in text), ["learn-chess", "taiwandrive"])

    def fake_python_container(self, failing=""):
        """A docker that runs the in-container script here, with the tools it calls replaced by recorders."""
        tools = self.workspace / "tools"
        tools.mkdir()
        calls = self.workspace / "calls"
        container_tmp = self.workspace / "container-tmp"
        container_tmp.mkdir()

        def tool(name, body):
            path = tools / name
            path.write_text("#!/bin/bash\n" + body)
            path.chmod(0o755)

        tool("docker", f"""printf 'docker %s\\n' "$*" >> "{calls}"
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
# The paths that exist only in the container are moved into the test's own directory.
exec bash -c "$(sed -e 's#/evidence/#{self.evidence}/python/#g' -e 's#/tmp/venv#{container_tmp}/venv#g')"
""")
        tool("getent", f"""[[ $1 == passwd && -e "{container_tmp}/user" ]] && echo 'ci:x:1000:1000::/home/ci:/bin/bash' && exit 0
exit 2
""")
        tool("groupadd", f"""printf 'groupadd %s\\n' "$*" >> "{calls}"\n""")
        tool("useradd", f"""printf 'useradd %s\\n' "$*" >> "{calls}"; touch "{container_tmp}/user"\n""")
        tool("runuser", f"""printf 'runuser %s\\n' "$*" >> "{calls}"; shift 3; exec "$@"\n""")
        venv_python = f"""#!/bin/bash
printf 'venv-python %s\\n' "$*" >> "{calls}"
[[ $1 == --version ]] && echo 'Python 3.13.18' && exit 0
[[ $2 == unittest ]] || exit 0
echo "Ran 3 tests of $*"
[[ -n "{failing}" && " $* " == *" {failing} "* ]] && exit 1
exit 0
"""
        tool("python", f"""printf 'python %s\\n' "$*" >> "{calls}"
mkdir -p "$3/bin"
cat > "$3/bin/python" <<'VENV'
{venv_python}VENV
chmod +x "$3/bin/python"
""")
        return tools, calls

    def run_python_suites(self, failing=""):
        tools, calls = self.fake_python_container(failing)
        # A file the pattern would match, were a shell ever to expand it.
        (self.workspace / "test_expanded.py").touch()
        (self.source / "test_expanded.py").touch()
        env = {name: value for name, value in os.environ.items() if not name.startswith("NATIVE_ANDROID_")}
        env.update(PATH=f"{tools}{os.pathsep}{env['PATH']}",
                   NATIVE_ANDROID_PYTHON_IMAGE="python@sha256:fixture",
                   NATIVE_ANDROID_PYTHON_REQUIREMENTS="pipeline/requirements.txt\nserver/requirements.txt",
                   NATIVE_ANDROID_PYTHON_SUITES="pipeline\tdiscover -s pipeline -p test_*.py\n"
                                                "scripts\tscripts.test_one scripts.test_two")
        result = subprocess.run([BASH], cwd=self.workspace, input=PYTHON.encode(), capture_output=True, env=env)
        return result, calls.read_text().splitlines()

    def test_python_suites_run_in_the_pinned_image_on_a_read_only_checkout_as_a_named_user(self):
        result, calls = self.run_python_suites()
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(calls[0], "docker pull python@sha256:fixture")
        run = calls[1]
        self.assertIn(f"-v {self.workspace}/source:/workspace:ro", run)
        self.assertIn(f"-v {self.workspace}/evidence/python:/evidence", run)
        self.assertEqual(run.count(" -v "), 2)
        self.assertIn("--memory=4g", run)
        self.assertIn(" python@sha256:fixture bash -s", run)
        for forbidden in ("--privileged", "docker.sock", "--network host", "android-cache", ".gradle"):
            self.assertNotIn(forbidden, run)
        self.assertEqual(calls[2:5], [f"groupadd -g {os.getgid()} ci", f"useradd -m -u {os.getuid()} -g {os.getgid()} -s /bin/bash ci",
                                      "runuser -u ci -- bash -s"])
        self.assertEqual([c for c in calls if c.startswith("venv-python")], [
            "venv-python -m pip install --disable-pip-version-check --quiet -r pipeline/requirements.txt -r server/requirements.txt",
            "venv-python -m pip check",
            "venv-python --version",
            "venv-python -m unittest discover -s pipeline -p test_*.py",
            "venv-python -m unittest scripts.test_one scripts.test_two",
        ])
        self.assertIn("discover -s pipeline", (self.evidence / "python/pipeline.log").read_text())
        self.assertIn("scripts.test_one", (self.evidence / "python/scripts.log").read_text())

    def test_every_python_suite_runs_and_one_failure_fails_the_script(self):
        result, calls = self.run_python_suites(failing="pipeline")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Python suite pipeline failed", result.stderr.decode())
        self.assertIn("venv-python -m unittest scripts.test_one scripts.test_two", calls)
        self.assertTrue((self.evidence / "python/scripts.log").is_file())

    def test_python_suites_need_an_image_suites_and_a_checkout(self):
        for missing in ("NATIVE_ANDROID_PYTHON_IMAGE", "NATIVE_ANDROID_PYTHON_SUITES"):
            env = {name: value for name, value in os.environ.items() if not name.startswith("NATIVE_ANDROID_")}
            env.update(NATIVE_ANDROID_PYTHON_IMAGE="python@sha256:fixture", NATIVE_ANDROID_PYTHON_SUITES="a\tb")
            del env[missing]
            result = subprocess.run([BASH], cwd=self.workspace, input=PYTHON.encode(), capture_output=True, env=env)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(missing, result.stderr.decode())

    def test_learn_chess_keeps_existing_archive_paths(self):
        expected = [
            self.add("app/build/test-results/testDebugUnitTest/TEST-app.xml", "junit/app/TEST-app.xml", "app tests"),
            self.add("core/chess/build/test-results/test/TEST-core.xml", "junit/core/chess/TEST-core.xml", "chess tests"),
            self.add("core/lesson/build/test-results/test/TEST-core.xml", "junit/core/lesson/TEST-core.xml", "lesson tests"),
            self.add("tools/content-validator/build/test-results/test/TEST-schemas.xml",
                     "junit/tools/content-validator/TEST-schemas.xml", "content validator tests"),
            self.add("app/build/reports/lint-results-debug.xml", "lint/lint-results-debug.xml", "app lint"),
            self.add("app/build/reports/lint-results-debug.html", "lint/lint-results-debug.html", "app lint HTML"),
            self.add("app/build/outputs/apk/debug/app-debug.apk", "apk/debug/app-debug.apk", "app apk"),
            self.add("app/build/outputs/apk/androidTest/debug/app-test.apk", "apk/androidTest/app-test.apk", "app test apk"),
        ]
        result = self.collect(LEARN_CHESS)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assert_evidence(expected)

    def add_cloud_cost_outputs(self):
        expected = []
        for module in ("apps/aws", "apps/aws-wear", "providers/aws", "shared/core"):
            for extension in ("xml", "html"):
                name = f"lint-results-debug.{extension}"
                expected.append(self.add(f"{module}/build/reports/{name}", f"lint/{module}/{name}", f"{module} {extension}"))
        for module in ("providers/aws", "shared/core"):
            name = "TEST-Suite.xml"
            expected.append(self.add(f"{module}/build/test-results/testDebugUnitTest/{name}", f"junit/{module}/{name}", module))
        for module in ("apps/aws", "apps/aws-wear"):
            expected.append(self.add(f"{module}/build/outputs/apk/debug/app.apk", f"apk/debug/{module}/app.apk", module))
        for module in ("providers/aws", "apps/aws-wear"):
            expected.append(self.add(f"{module}/build/outputs/apk/androidTest/debug/test.apk", f"apk/androidTest/{module}/test.apk", module))
        return expected

    def test_cloud_cost_keeps_same_named_artifacts_separate(self):
        expected = self.add_cloud_cost_outputs()
        result = self.collect(CLOUD_COST_WIDGETS)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assert_evidence(expected)

    def test_cloud_cost_requires_each_output_type_per_configured_module(self):
        expected = self.add_cloud_cost_outputs()
        missing_outputs = [
            ("apps/aws-wear/build/outputs/apk/debug/app.apk", "apk/debug/apps/aws-wear/app.apk"),
            ("providers/aws/build/outputs/apk/androidTest/debug/test.apk", "apk/androidTest/providers/aws/test.apk"),
            ("shared/core/build/test-results/testDebugUnitTest/TEST-Suite.xml", "junit/shared/core/TEST-Suite.xml"),
            ("apps/aws/build/reports/lint-results-debug.xml", "lint/apps/aws/lint-results-debug.xml"),
        ]
        for source, archive in missing_outputs:
            (self.source / source).unlink()
            expected = [item for item in expected if item[0] != archive]

        result = self.collect(CLOUD_COST_WIDGETS)
        self.assertEqual(result.returncode, 1)
        for _, archive in missing_outputs:
            self.assertIn(f"No CI output found for {Path(archive).parent.as_posix()}", result.stderr.decode())
        self.assert_evidence(expected)

        result = self.collect(CLOUD_COST_WIDGETS, gradle_exit=1)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assert_evidence(expected)

    def test_variants_with_the_same_classes_keep_their_own_results(self):
        config = {"DEBUG_APK_MODULES": "app", "ANDROID_TEST_MODULES": "", "LINT_MODULES": "", "FLAT_APP_EVIDENCE": "false",
                  "UNIT_TEST_TASKS": "app:testDebugUnitTest app:testReleaseUnitTest app:testDebugPages"}
        expected = [
            self.add("app/build/test-results/testDebugUnitTest/TEST-A.xml", "junit/app/TEST-A.xml", "debug A"),
            self.add("app/build/test-results/testReleaseUnitTest/TEST-A.xml", "junit/app/testReleaseUnitTest/TEST-A.xml", "release A"),
            self.add("app/build/test-results/testReleaseUnitTest/TEST-B.xml", "junit/app/testReleaseUnitTest/TEST-B.xml", "release B"),
            self.add("app/build/test-results/testDebugPages/TEST-Pages.xml", "junit/app/TEST-Pages.xml", "pages"),
            self.add("app/build/outputs/apk/debug/app-debug.apk", "apk/debug/app/app-debug.apk", "app"),
        ]
        result = self.collect(config)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assert_evidence(expected)

    def test_single_module_app_without_android_tests(self):
        expected = [
            self.add("app/build/test-results/testDebugUnitTest/TEST-a.xml", "junit/app/TEST-a.xml", "tests"),
            self.add("app/build/reports/lint-results-debug.xml", "lint/app/lint-results-debug.xml", "lint"),
            self.add("app/build/outputs/apk/debug/app-debug.apk", "apk/debug/app/app-debug.apk", "apk"),
        ]
        result = self.collect({
            "DEBUG_APK_MODULES": "app", "ANDROID_TEST_MODULES": "", "LINT_MODULES": "app",
            "FLAT_APP_EVIDENCE": "false", "UNIT_TEST_TASKS": "app:testDebugUnitTest",
        })
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assert_evidence(expected)

    def test_a_module_can_have_the_results_of_two_test_tasks(self):
        self.assertIn('([] + tasks).collect { task -> "${module}:${task}" }', STEP)
        settings = {
            "DEBUG_APK_MODULES": "", "ANDROID_TEST_MODULES": "", "LINT_MODULES": "", "FLAT_APP_EVIDENCE": "false",
            "UNIT_TEST_TASKS": "app:testDebugUnitTest app:testDebugPages",
        }
        unit = self.add("app/build/test-results/testDebugUnitTest/TEST-a.xml", "junit/app/TEST-a.xml", "unit tests")
        result = self.collect(settings)
        self.assertEqual(result.returncode, 1, "The results of the page tests are missing")
        pages = self.add("app/build/test-results/testDebugPages/TEST-b.xml", "junit/app/TEST-b.xml", "page tests")
        result = self.collect(settings)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        for archive, content in (unit, pages):
            self.assertEqual(content, (self.evidence / archive).read_bytes())

    def skip_ci(self, previous):
        result = self.run_bash(SKIP_CI, self.source, {"PREVIOUS_COMMIT": previous})
        self.assertIn(result.returncode, (0, 1), result.stderr.decode())
        return result.returncode == 0

    def test_skip_ci_skips_only_when_every_commit_since_the_previous_build_says_so(self):
        self.git("init", "--quiet", "-b", "main")
        self.git("commit", "--quiet", "--allow-empty", "-m", "Built earlier")
        built = self.git("rev-parse", "HEAD")
        self.git("commit", "--quiet", "--allow-empty", "-m", "Change the app")
        code = self.git("rev-parse", "HEAD")
        self.git("commit", "--quiet", "--allow-empty", "-m", "Record the run [skip ci]")
        self.git("commit", "--quiet", "--allow-empty", "-m", "Fix a typo\n\nOnly documentation. [ci skip]")
        tip = self.git("rev-parse", "HEAD")

        # Code under documentation commits is built; documentation alone is skipped.
        self.assertFalse(self.skip_ci(built))
        self.assertTrue(self.skip_ci(code))
        # Without a usable previous commit, only HEAD counts, as before.
        for previous in ("", tip, "not-a-commit", "0" * 40):
            self.assertTrue(self.skip_ci(previous), previous)
        self.git("checkout", "--quiet", "--orphan", "rewritten")
        self.git("commit", "--quiet", "--allow-empty", "-m", "Rewritten [skip ci]")
        self.assertTrue(self.skip_ci(code))
        self.git("commit", "--quiet", "--allow-empty", "-m", "Rewritten code")
        self.assertFalse(self.skip_ci(""))

    def test_checkout_requires_clean_fetched_branch_tip(self):
        self.git("init", "--quiet", "-b", "master")
        self.git("commit", "--quiet", "--allow-empty", "-m", "Older")
        older = self.git("rev-parse", "HEAD")
        self.git("commit", "--quiet", "--allow-empty", "-m", "Tip")
        tip = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/master", tip)

        result = self.run_bash(CHECKOUT, self.source, {"BRANCH": "master"})
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(result.stdout.decode().strip(), tip)

        missing = self.run_bash(CHECKOUT, self.source, {})
        self.assertNotEqual(missing.returncode, 0)
        self.assertFalse(missing.stdout)

        other_branch = self.run_bash(CHECKOUT, self.source, {"BRANCH": "main"})
        self.assertNotEqual(other_branch.returncode, 0)
        self.assertFalse(other_branch.stdout)

        self.git("checkout", "--quiet", "--detach", older)
        stale = self.run_bash(CHECKOUT, self.source, {"BRANCH": "master"})
        self.assertNotEqual(stale.returncode, 0)
        self.assertIn("does not match", stale.stderr.decode())
        self.assertFalse(stale.stdout)

        self.git("checkout", "--quiet", "--detach", tip)
        (self.source / "unexpected.txt").write_text("unexpected workspace output", encoding="utf-8")
        dirty = self.run_bash(CHECKOUT, self.source, {"BRANCH": "master"})
        self.assertNotEqual(dirty.returncode, 0)
        self.assertIn("dirty before build", dirty.stderr.decode())

    def test_unchanged_check_rejects_moved_head_or_build_output_in_source(self):
        self.git("init", "--quiet", "-b", "main")
        self.git("commit", "--quiet", "--allow-empty", "-m", "Tip")
        tip = self.git("rev-parse", "HEAD")
        ok = self.run_bash(UNCHANGED, self.workspace, {"SOURCE_COMMIT": tip})
        self.assertEqual(ok.returncode, 0, ok.stderr.decode())
        (self.source / "generated.txt").write_text("written by the build", encoding="utf-8")
        dirty = self.run_bash(UNCHANGED, self.workspace, {"SOURCE_COMMIT": tip})
        self.assertNotEqual(dirty.returncode, 0)

    def fake_gradle(self, body):
        android_home = self.workspace / "android-user-home"
        android_home.mkdir(exist_ok=True)
        (android_home / "debug.keystore").touch()
        gradlew = self.source / "gradlew"
        gradlew.write_bytes(body)
        gradlew.chmod(0o755)
        return f'export ANDROID_USER_HOME="{android_home.as_posix()}"\n{BUILD}'

    def test_gradle_arguments_pass_one_per_line_without_word_splitting(self):
        script = self.fake_gradle(b"#!/bin/bash\nprintf '<%s>\\n' \"$@\"\n")
        result = self.run_bash(script, self.source, {
            "GRADLE_ARGS": ":app:testDebugUnitTest\n:app:lintDebug\n\n--continue\n--max-workers=2",
        })
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(result.stdout.decode().splitlines(), [
            "<:app:testDebugUnitTest>", "<:app:lintDebug>", "<--continue>", "<--max-workers=2>",
        ])
        missing = self.run_bash(script, self.source, {})
        self.assertNotEqual(missing.returncode, 0)

    def test_traced_build_retains_plain_log_and_gradle_failure(self):
        script = self.fake_gradle(
            b"#!/bin/bash\nif [[ $1 == --version ]]; then echo 'Gradle 9.5.1'; exit; fi\necho 'check failed' >&2\nexit 7\n")

        result = self.run_bash(script, self.source, {"TRACE": "true", "GRADLE_ARGS": "nativeAndroidCi\n--continue"})

        self.assertEqual(result.returncode, 7, result.stderr.decode())
        self.assertEqual((self.evidence / "gradle.log").read_text().strip(), "check failed")
        self.assertEqual((self.evidence / "gradle-version.txt").read_text().strip(), "Gradle 9.5.1")
        self.assertIn("nativeAndroidCi --continue", (self.evidence / "build-command.txt").read_text())

    def test_device_skips_without_both_apks_or_runner_with_evidence(self):
        settings = {"REPO": "learn-chess", "DEVICE_RUNNER": "tools/native-android-ci/run_device.py"}
        for app, tests, reason in (
            (False, False, "Exactly one app APK and one instrumentation APK"),
            (True, True, "does not contain the device runner"),
        ):
            with self.subTest(app=app, tests=tests):
                for enabled, name in ((app, "apk/debug/app.apk"), (tests, "apk/androidTest/test.apk")):
                    if enabled:
                        path = self.evidence / name
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.touch()
                result = self.run_bash(DEVICE, self.workspace, settings)
                self.assertEqual(result.returncode, 3, result.stderr.decode())
                self.assertIn(reason, (self.evidence / "device/preflight.log").read_text())


# Records each win-emulator call. FAKE_PC_FAIL=start makes start fail as it does when nobody is signed in at the PC.
FAKE_WIN_EMULATOR = r"""#!/bin/bash
command=$1; shift
echo "$command $*" >> "$FAKE_PC/calls"
case $command in
  list) cat "$FAKE_PC/list" 2>/dev/null ;;
  start) if [[ ${FAKE_PC_FAIL:-} == start ]]; then echo 'win-emulator: PC: nobody is signed in at the PC' >&2; exit 1; fi ;;
  env) printf 'unset ADB_SERVER_SOCKET ANDROID_ADB_SERVER_PORT\nexport ANDROID_SERIAL=127.0.0.1:15641\n' ;;
esac
"""
FAKE_RUNNER = """import os, pathlib, sys
arguments = sys.argv[1:]
pathlib.Path(arguments[arguments.index("--out") + 1]).mkdir(parents=True)
pathlib.Path(os.environ["FAKE_PC"], "runner").write_text(" ".join(arguments))
sys.exit(int(os.environ.get("FAKE_RUNNER_EXIT", "0")))
"""


class AndroidDeviceEmulatorTest(unittest.TestCase):
    """device.sh runs the device suite on the Windows PC and falls back to this host only when the PC has none."""

    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.workspace = Path(workspace.name)
        self.evidence = self.workspace / "evidence"
        self.pc = self.workspace / "pc"
        self.pc.mkdir()
        self.sdk = self.workspace / "empty-sdk"
        self.sdk.mkdir()
        sums = []
        for name in ("apk/debug/app-debug.apk", "apk/androidTest/app-debug-androidTest.apk"):
            path = self.evidence / name
            path.parent.mkdir(parents=True)
            path.write_bytes(name.encode())
            sums.append(f"{hashlib.sha256(name.encode()).hexdigest()}  {name}\n")
        (self.evidence / "SHA256SUMS").write_text("".join(sums))
        runner = self.workspace / "source/tools/native-android-ci/run_device.py"
        runner.parent.mkdir(parents=True)
        runner.write_text(FAKE_RUNNER)
        self.win_emulator = self.workspace / "win-emulator"
        self.win_emulator.write_text(FAKE_WIN_EMULATOR)
        self.win_emulator.chmod(0o755)

    def run_device(self, win_emulator=None, **fake):
        settings = {"REPO": "learn-chess", "DEVICE_RUNNER": "tools/native-android-ci/run_device.py",
                    "SDK": str(self.sdk), "WIN_EMULATOR": str(win_emulator or self.win_emulator)}
        extra = {"BUILD_NUMBER": "56", "FAKE_PC": str(self.pc), **{f"FAKE_{k.upper()}": v for k, v in fake.items()}}
        env = {name: value for name, value in os.environ.items()
               if not name.startswith(("NATIVE_ANDROID_", "FAKE_")) and name != "ANDROID_SERIAL"}
        env.update({f"NATIVE_ANDROID_{key}": value for key, value in settings.items()}, **extra)
        return subprocess.run([BASH], cwd=self.workspace, input=DEVICE.encode(), capture_output=True, env=env)

    def calls(self):
        path = self.pc / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def preflight(self):
        return (self.evidence / "device/preflight.log").read_text()

    def test_device_suite_runs_on_the_windows_pc_and_its_avd_is_removed(self):
        # Only this repository's CI AVDs that win-emulator created are left from killed builds.
        (self.pc / "list").write_text(
            "* learn-chess-ci-50\n  learn-chess-ci-7\n* other-ci-3\n* learn-chess-ci-probe\n")

        result = self.run_device()

        self.assertEqual(result.returncode, 0, result.stderr.decode() + self.preflight())
        self.assertEqual(self.calls(), [
            "list ", "stop learn-chess-ci-50", "delete learn-chess-ci-50",
            "create learn-chess-ci-56 --image system-images;android-34;default;x86_64 --device pixel_2",
            "start learn-chess-ci-56", "env learn-chess-ci-56", "stop learn-chess-ci-56", "delete learn-chess-ci-56",
        ])
        runner = (self.pc / "runner").read_text()
        self.assertIn("--serial 127.0.0.1:15641 --avd learn-chess-ci-56", runner)
        self.assertIn(f"--adb {self.sdk}/platform-tools/adb", runner)
        self.assertEqual((self.evidence / "device/emulator-host.txt").read_text(),
                         "windows-pc learn-chess-ci-56 127.0.0.1:15641\n")

    def test_device_suite_uses_the_prepared_ci_avd_and_never_deletes_it(self):
        # Other prepared AVDs are not CI's; a prepared one a killed build left running is stopped first.
        (self.pc / "list").write_text("= base-api35\n= ci-api34\n* learn-chess-ci-50\n")

        result = self.run_device()

        self.assertEqual(result.returncode, 0, result.stderr.decode() + self.preflight())
        self.assertEqual(self.calls(), [
            "list ", "stop learn-chess-ci-50", "delete learn-chess-ci-50",
            "stop ci-api34", "start ci-api34", "env ci-api34", "stop ci-api34",
        ])
        self.assertIn("--serial 127.0.0.1:15641 --avd ci-api34", (self.pc / "runner").read_text())
        self.assertEqual((self.evidence / "device/emulator-host.txt").read_text(),
                         "windows-pc ci-api34 127.0.0.1:15641\n")

    def test_a_prepared_ci_avd_that_does_not_start_is_stopped_and_this_host_takes_over(self):
        (self.pc / "list").write_text("= ci-api34\n")

        result = self.run_device(pc_fail="start")

        self.assertEqual(result.returncode, 3, result.stderr.decode())
        self.assertIn("The Windows PC could not provide an emulator, so this host starts one.", self.preflight())
        self.assertEqual(self.calls(), ["list ", "stop ci-api34", "start ci-api34", "stop ci-api34"])
        self.assertFalse((self.pc / "runner").exists())

    def test_device_suite_falls_back_to_this_host_when_the_pc_has_no_emulator(self):
        for case, win_emulator, reason in (
            ("start fails", None, "nobody is signed in"),
            ("not installed", self.workspace / "missing-win-emulator", "win-emulator is not installed"),
        ):
            with self.subTest(case):
                (self.pc / "calls").unlink(missing_ok=True)
                result = self.run_device(win_emulator, pc_fail="start")

                # This host's SDK is empty here, so its own emulator reports the device stage skipped.
                self.assertEqual(result.returncode, 3, result.stderr.decode())
                log = self.preflight()
                self.assertIn(reason, log)
                self.assertIn("The Windows PC could not provide an emulator, so this host starts one.", log)
                self.assertIn("needs the Android 34 AOSP image", log)
                self.assertFalse((self.pc / "runner").exists())
                self.assertFalse((self.evidence / "device/emulator-host.txt").exists())
                if win_emulator is None:
                    self.assertEqual(self.calls()[-2:], ["stop learn-chess-ci-56", "delete learn-chess-ci-56"])

    def test_tests_that_fail_on_the_pc_are_not_run_again_on_this_host(self):
        result = self.run_device(runner_exit="1")

        self.assertEqual(result.returncode, 1, result.stderr.decode())
        self.assertNotIn("this host starts one", self.preflight())
        self.assertEqual(self.calls()[-2:], ["stop learn-chess-ci-56", "delete learn-chess-ci-56"])
        self.assertTrue((self.evidence / "device/emulator-host.txt").read_text().startswith("windows-pc "))


if __name__ == "__main__":
    unittest.main()
