"""Check the source identity, offline boundary and browser toolchain of the portal CI job."""

import json
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[2]
PROJECT = ROOT / "Jenkinsfile/web/calvinlee-portal"
CI = PROJECT / "ci"


class CalvinleePortalCiTest(unittest.TestCase):
    def test_push_checks_main_and_deploy_is_manual(self):
        pipeline = (CI / "Jenkinsfile").read_text(encoding="utf-8")
        deploy = (PROJECT / "deploy/Jenkinsfile").read_text(encoding="utf-8")

        self.assertIn("githubPush()", pipeline)
        self.assertNotIn("githubPush()", deploy)
        self.assertIn("checkoutReleaseCommit(repo: 'calvinlee-portal', branch: 'main'", pipeline)
        self.assertIn("gitRef: params.GIT_REF ?: 'main'", pipeline)
        self.assertIn("poll: false", pipeline)
        self.assertIn("reports/source-commit.txt", pipeline)
        self.assertIn("reports/pipeline-commit.txt", pipeline)

    def test_source_is_read_only_in_the_networkless_test_container(self):
        pipeline = (CI / "Jenkinsfile").read_text(encoding="utf-8")
        checks = (CI / "checks.sh").read_text(encoding="utf-8")
        prepare, run = pipeline.split("stage('Test offline')", maxsplit=1)

        self.assertIn("docker build", prepare)
        self.assertNotIn("docker build", run)
        self.assertIn("docker run --rm --init --network none", run)
        self.assertIn("src=$WORKSPACE/source,dst=/app,readonly", run)
        self.assertIn('bash /checks.sh "$PORTAL_COMMIT"', run)
        self.assertIn('actual_commit=$(git rev-parse HEAD)', checks)
        self.assertIn("python3 -m unittest discover -s tests", checks)
        self.assertIn("python3 scripts/preview.py", checks)
        self.assertIn("node --test tests/browser.test.cjs", checks)

    def test_package_matches_pinned_playwright_browser(self):
        image_catalog = (ROOT / "vars/buildImages.groovy").read_text(encoding="utf-8")
        dockerfile = (CI / "Dockerfile").read_text(encoding="utf-8")
        package = json.loads((CI / "package.json").read_text(encoding="utf-8"))
        lock = json.loads((CI / "package-lock.json").read_text(encoding="utf-8"))["packages"]
        version = package["dependencies"]["playwright"]

        self.assertIn(f"mcr.microsoft.com/playwright:v{version}-noble", image_catalog)
        self.assertIn("RUN npm ci --ignore-scripts", dockerfile)
        self.assertEqual(lock[""]["dependencies"]["playwright"], version)
        for name in ("playwright", "playwright-core"):
            self.assertEqual(lock[f"node_modules/{name}"]["version"], version)
            self.assertTrue(lock[f"node_modules/{name}"]["integrity"].startswith("sha512-"))


if __name__ == "__main__":
    unittest.main()
