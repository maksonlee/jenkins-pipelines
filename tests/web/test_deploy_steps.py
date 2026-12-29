"""The shared deployment steps: the release checkout and the static-site deployment script, with a fake origin."""

import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CHECKOUT = (ROOT / "resources/git/checkout-release-commit.sh").read_text(encoding="utf-8")
DEPLOY = (ROOT / "resources/web/static-site-deploy.sh").read_text(encoding="utf-8")
STEP = (ROOT / "vars/staticSiteDeploy.groovy").read_text(encoding="utf-8")


class Workspace(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Path(directory.name)
        self.bin = self.workspace / "bin"
        self.bin.mkdir()

    def run_bash(self, script, settings, cwd=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("RELEASE_", "DEPLOY_", "SITE_", "EXPECTED_"))}
        env["PATH"] = f"{self.bin}{os.pathsep}{env['PATH']}"
        env.update(settings)
        return subprocess.run(["bash"], cwd=cwd or self.workspace, input=script.encode(), capture_output=True, env=env)

    def exe(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/bash\n" + body, encoding="utf-8")
        path.chmod(0o755)


class CheckoutReleaseCommitTest(Workspace):
    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=ci@example.invalid", *args],
            cwd=self.workspace / "clone", capture_output=True, check=True, text=True,
        ).stdout.strip()

    def test_only_the_branch_tip_or_a_commit_on_the_branch_is_checked_out(self):
        (self.workspace / "clone").mkdir()
        self.git("init", "--quiet", "-b", "main")
        self.git("commit", "--quiet", "--allow-empty", "-m", "First")
        first = self.git("rev-parse", "HEAD")
        self.git("commit", "--quiet", "--allow-empty", "-m", "Second")
        tip = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", tip)
        self.git("commit", "--quiet", "--allow-empty", "-m", "Not pushed")
        outside = self.git("rev-parse", "HEAD")
        clone = self.workspace / "clone"

        def checkout(ref):
            return self.run_bash(CHECKOUT, {"RELEASE_BRANCH": "main", "RELEASE_GIT_REF": ref}, cwd=clone)

        for ref, commit in (("main", tip), (first, first)):
            result = checkout(ref)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            self.assertEqual(result.stdout.decode().strip(), commit)
            self.assertEqual(self.git("rev-parse", "HEAD"), commit)

        rejected = checkout(outside)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("not contained in origin/main", rejected.stderr.decode())
        self.assertFalse(rejected.stdout)
        for ref in ("HEAD", first[:12], "refs/remotes/origin/main"):
            self.assertNotEqual(checkout(ref).returncode, 0, ref)

        (clone / "untracked.txt").write_text("x", encoding="utf-8")
        dirty = checkout("main")
        self.assertNotEqual(dirty.returncode, 0)
        self.assertIn("dirty", dirty.stderr.decode())


class StaticSiteDeployTest(Workspace):
    SETTINGS = {
        "SITE_NAME": "readerplay", "HELPER": "helper.py", "ORIGIN": "ubuntu@origin.invalid", "EVIDENCE": "evidence",
        "RELEASE_ID": "a" * 12 + "-" + "b" * 12, "RELEASE_COMMIT": "a" * 40, "SITE_URL": "https://site.invalid",
    }

    def setUp(self):
        super().setUp()
        (self.workspace / "helper.py").write_text("# helper\n", encoding="utf-8")
        (self.workspace / "evidence").mkdir()
        # The fake origin records the remote command and that the helper arrived on standard input.
        self.exe("ssh", 'printf \'%s\\n\' "${@: -1}" >> ssh.log\ngrep -q helper || exit 9\necho \'{"state": "activated"}\'\n')

    def step(self, name, **settings):
        return self.run_bash(DEPLOY, {**self.SETTINGS, "DEPLOY_STEP": name, **settings})

    def test_the_step_loads_every_web_script_and_asks_before_activation(self):
        loaded = set(re.findall(r"libraryResource\('web/([^']+)'\)", STEP))
        self.assertEqual(loaded, {p.name for p in (ROOT / "resources/web").iterdir()})
        for script in (ROOT / "resources/web").glob("*.sh"):
            result = subprocess.run(["bash", "-n", str(script)], capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
        approval = STEP.index("input message:")
        self.assertGreater(STEP.index("staticSiteDeployStep(config, 'activate'"), approval)
        self.assertLess(STEP.index("staticSiteDeployStep(config, 'stage'"), approval)
        self.assertEqual(set(re.findall(r"staticSiteDeployStep\(config, '([a-z]+)'", STEP)),
                         set(re.findall(r"^([a-z]+)\)$", DEPLOY, re.M)))
        self.assertNotIn("githubPush", STEP)
        jobs = [p for p in (ROOT / "Jenkinsfile").rglob("Jenkinsfile") if "staticSiteDeploy(" in p.read_text(encoding="utf-8")]
        self.assertEqual(sorted(p.parent.parent.name for p in jobs),
                         ["calvinlee-portal", "maksonlee-docs", "readerplay", "share-notes", "typing-practice"])

    def test_docs_job_checks_the_published_routes(self):
        job = (ROOT / "Jenkinsfile/web/maksonlee-docs/deploy/Jenkinsfile").read_text(encoding="utf-8")
        settings, marker, same_files = job.partition("sameFiles: [")
        self.assertTrue(marker)
        for line in ("site: 'maksonlee-docs'", "repo: 'maksonlee-docs'", "url: 'https://docs.maksonlee.com'",
                     "directory: 'public'", "'/this-page-does-not-exist': 404", "'/check_site.py': 404",
                     "'/manifest.sha256': 404", "'/release.json': 404"):
            self.assertIn(line, settings)
        for directory in ("/", "/veil/", "/veil/zh-Hant/", "/veil/zh-Hans/", "/cloud-spend/", "/cloud-spend/zh-Hant/"):
            self.assertIn(f"'{directory}': 200", settings)
            self.assertIn(f"'{directory}': '{directory.lstrip('/')}index.html'", same_files)
        for asset in ("cloud-spend/cloud_spend_setup.py", "cloud-spend/copy.js", "cloud-spend/guide.css",
                      "cloud-spend/icon.png"):
            self.assertIn(f"'/{asset}': 200", settings)
            self.assertIn(f"'/{asset}': '{asset}'", same_files)

    def test_activation_checks_the_public_site_and_fails_closed(self):
        built = "built bytes\n"
        digest = subprocess.run(["sha256sum"], input=built.encode(), capture_output=True).stdout.decode().split()[0]
        (self.workspace / "evidence/manifest.sha256").write_text(f"{digest}  index.html\n", encoding="utf-8")
        curl = ('url="${@: -1}"\ncase " $* " in\n  *" --write-out "*) case "$url" in */missing) echo 404 ;; *) echo 200 ;; esac ;;\n'
                '  *) printf \'%s\' "$BODY" ;;\nesac\n')
        self.exe("curl", curl)
        checks = {"STATUS_CHECKS": "/ 200\n/missing 404", "SAME_FILES": "/ index.html"}

        ok = self.step("activate", BODY=built, **checks)
        self.assertEqual(ok.returncode, 0, ok.stderr.decode())
        self.assertEqual((self.workspace / "ssh.log").read_text().strip(),
                         f"sudo -n python3 - readerplay activate {self.SETTINGS['RELEASE_ID']} {'a' * 40}")
        self.assertEqual((self.workspace / "evidence/public-checks.txt").read_text(),
                         f"200 /\n404 /missing\n{digest} /\n")

        for name, settings, message in (
            ("status", {"STATUS_CHECKS": "/ 404", "SAME_FILES": "/ index.html", "BODY": built}, "Unexpected HTTP 200 for /"),
            ("bytes", {**checks, "BODY": "other bytes\n"}, "/ is not the built file"),
            ("unlisted", {"STATUS_CHECKS": "/ 200", "SAME_FILES": "/ absent.js", "BODY": built}, "/ is not the built file"),
        ):
            with self.subTest(name):
                failed = self.step("activate", **settings)
                self.assertNotEqual(failed.returncode, 0)
                self.assertIn(message, failed.stderr.decode())

    def test_rollback_and_unknown_steps(self):
        rollback = self.step("rollback")
        self.assertEqual(rollback.returncode, 0, rollback.stderr.decode())
        self.assertIn("readerplay rollback", (self.workspace / "ssh.log").read_text())
        self.assertTrue((self.workspace / "evidence/rollback.json").exists())
        self.assertNotEqual(self.step("delete").returncode, 0)


class TrackedPublicDeployTest(Workspace):
    def setUp(self):
        super().setUp()
        self.source = self.workspace / "source"
        self.source.mkdir()
        self.git("init", "--quiet", "-b", "main")

    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=ci@example.invalid", *args],
            cwd=self.source, capture_output=True, check=True, text=True,
        ).stdout.strip()

    def step(self, name, commit, **settings):
        return self.run_bash(DEPLOY, {
            "SITE_NAME": "calvinlee-portal", "SITE_TRACKED_PUBLIC": "true",
            "HELPER": str(ROOT / "resources/web/static_site_release.py"), "ORIGIN": "ubuntu@origin.invalid",
            "EVIDENCE": "evidence", "DEPLOY_STEP": name, "RELEASE_COMMIT": commit, **settings,
        })

    def test_package_uses_only_public_blobs_from_the_requested_commit(self):
        public = ("index.html", "404.html", "works/index.html", "robots.txt", "sitemap.xml",
                  "assets/styles.css", "assets/images/works/2026/art.WebP")
        private = (".gitignore", "README.md", "deploy/nginx/calvinlee.conf", "scripts/preview.py",
                   "tests/browser.test.cjs", "works/draft.html", "assets/build.json", "assets/.preview/art.webp",
                   "assets/images/works/2026/Originals/art.webp", "assets/.private.js")
        for name in public + private:
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(f"Committed {name}\n".encode())
        (self.source / ".gitattributes").write_text("/index.html export-ignore\n")
        self.git("add", ".")
        self.git("commit", "--quiet", "-m", "Publish the site")
        commit = self.git("rev-parse", "HEAD")
        (self.source / "index.html").write_text("Later commit\n")
        self.git("commit", "--quiet", "-am", "Change the home page")
        (self.source / "index.html").write_text("Working tree changes\n")
        (self.source / "assets/local.js").write_text("Untracked content\n")

        extracted = self.step("extract", commit)
        self.assertEqual(extracted.returncode, 0, extracted.stderr.decode())
        tree = self.workspace / "build/site"
        self.assertEqual({p.relative_to(tree).as_posix() for p in tree.rglob("*") if p.is_file()}, set(public))
        for name in public:
            self.assertEqual((tree / name).read_bytes(), f"Committed {name}\n".encode())

        self.exe("ssh", 'cat >/dev/null\necho \'{"liveVersion":"content-old","liveContent":"old","staged":[]}\'\n')
        verified = self.step("package", commit, SITE_TREE="build/site", DEPLOY_MODE="verify-only")
        self.assertEqual(verified.returncode, 0, verified.stderr.decode())
        candidate = json.loads((self.workspace / "evidence/candidate.json").read_text())
        self.assertEqual((candidate["commit"], candidate["files"]), (commit, len(public)))
        self.assertEqual(candidate["version"], "content-" + candidate["releaseId"].split("-")[1])
        blocked = self.step("package", commit, SITE_TREE="build/site", DEPLOY_MODE="stage-only",
                            EXPECTED_RELEASE="a" * 12 + "-" + "b" * 12)
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("The built release differs from EXPECTED_RELEASE", blocked.stderr.decode())
        allowed = self.step("package", commit, SITE_TREE="build/site", DEPLOY_MODE="activate-production",
                            EXPECTED_RELEASE=candidate["releaseId"])
        self.assertEqual(allowed.returncode, 0, allowed.stderr.decode())

    def test_a_symlink_cannot_be_packaged_as_a_public_asset(self):
        assets = self.source / "assets"
        assets.mkdir()
        (assets / "image.svg").symlink_to("../README.md")
        (self.source / "README.md").write_text("Private content\n")
        self.git("add", ".")
        self.git("commit", "--quiet", "-m", "Add a symbolic link")
        result = self.step("extract", self.git("rev-parse", "HEAD"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Public path is not a regular Git file: 'assets/image.svg'", result.stderr.decode())

    def test_a_repository_subdirectory_is_still_extracted(self):
        directory = self.source / "public"
        directory.mkdir()
        (directory / "index.html").write_text("Readerplay\n")
        (self.source / "README.md").write_text("Private content\n")
        self.git("add", ".")
        self.git("commit", "--quiet", "-m", "Add the public directory")
        result = self.step("extract", self.git("rev-parse", "HEAD"), SITE_NAME="readerplay",
                           SITE_TRACKED_PUBLIC="false", SITE_DIRECTORY="public")
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual([p.name for p in (self.workspace / "build/site").iterdir()], ["index.html"])

    def test_docs_extracts_only_the_public_directory_from_the_selected_commit(self):
        directory = self.source / "public"
        published = {"index.html": b"Documentation home\n", "veil/zh-Hant/index.html": b"Guide\n"}
        for name, content in published.items():
            path = directory / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        (self.source / "README.md").write_text("Repository documentation\n")
        self.git("add", ".")
        self.git("commit", "--quiet", "-m", "Add the public directory")
        commit = self.git("rev-parse", "HEAD")
        (directory / "index.html").write_text("Later home page\n")
        self.git("commit", "--quiet", "-am", "Update the home page")
        (directory / "preview.html").write_text("Untracked local preview\n")

        result = self.step("extract", commit, SITE_NAME="maksonlee-docs",
                           SITE_TRACKED_PUBLIC="false", SITE_DIRECTORY="public")
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        tree = self.workspace / "build/site"
        self.assertEqual({path.relative_to(tree).as_posix(): path.read_bytes()
                          for path in tree.rglob("*") if path.is_file()}, published)


class NpmWebBuildTest(Workspace):
    BUILD = (ROOT / "resources/web/npm-web-build.sh").read_text(encoding="utf-8")

    def setUp(self):
        super().setUp()
        source = self.workspace / "source"
        source.mkdir()
        (source / "package.json").write_text("{}\n", encoding="utf-8")
        (source / ".gitignore").write_text("node_modules/\ndist/\n", encoding="utf-8")
        for command in (["init", "--quiet"], ["add", "."], ["commit", "--quiet", "-m", "Fixture"]):
            subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=ci@example.invalid", *command],
                           cwd=source, check=True, capture_output=True)
        # The fake Docker records each run, NUL-terminated; the run without network builds dist/ unless told otherwise.
        self.exe("docker", 'printf \'%s\\0\' "$*" >> docker.log\ncase "$*" in *"--network none"*)\n'
                           '  [[ -n "${NO_OUTPUT:-}" ]] || mkdir -p source/dist\n'
                           '  [[ -z "${DIRTY:-}" ]] || echo changed >> source/package.json ;;\nesac\n')

    def build(self, **settings):
        return self.run_bash(self.BUILD, {"NODE_IMAGE": "node@sha256:" + "0" * 64, "NPM_SCRIPTS": "typecheck test build",
                                          "NPM_OUTPUT": "dist", "WORKSPACE": str(self.workspace), **settings})

    def test_dependencies_get_the_network_and_the_scripts_do_not(self):
        result = self.build(BUILD_CONTAINER_RESOURCE_ARGS="--cpus=4 --memory=6g")
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        install, scripts = (self.workspace / "docker.log").read_text().split("\0")[:-1]
        self.assertNotIn("--network", install)
        self.assertIn("npm ci --no-audit --no-fund", install)
        self.assertIn("--network none node@sha256:", scripts)
        self.assertIn('npm run "$script"', scripts)
        for run in (install, scripts):
            self.assertIn("--cpus=4 --memory=6g --user", run)
            self.assertIn("--env NPM_SCRIPTS", run)

    def test_a_dirty_checkout_or_a_missing_build_fails(self):
        for name, settings in (("no output", {"NO_OUTPUT": "1"}), ("dirty after", {"DIRTY": "1"})):
            with self.subTest(name):
                result = self.build(**settings)
                self.assertNotEqual(result.returncode, 0)
                subprocess.run(["git", "checkout", "--quiet", "--", "."], cwd=self.workspace / "source", check=True)
                subprocess.run(["rm", "-rf", "source/dist", "docker.log"], cwd=self.workspace, check=True)
        (self.workspace / "source/package.json").write_text("{\"changed\": true}\n", encoding="utf-8")
        self.assertNotEqual(self.build().returncode, 0)
        self.assertFalse((self.workspace / "docker.log").exists())


if __name__ == "__main__":
    unittest.main()
