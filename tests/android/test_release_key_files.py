"""Where the release scripts decode their keys, and what the signature files are named (veil-android plan phase 6j)."""

import base64
import os
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
BASH = os.environ.get("BASH", "bash")
SERVICE = base64.b64encode(b"fixture-service").decode("ascii")


class ReleaseKeyFilesTest(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.workspace = Path(workspace.name)
        self.bin = self.workspace / "bin"
        self.bin.mkdir()
        self.calls = self.workspace / "calls.txt"

    def exe(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/bash\n" + body, encoding="utf-8")
        path.chmod(0o755)

    def run_script(self, script, settings):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("PLAY_", "UPLOAD_", "KEY_", "STORE_"))}
        env.update(settings, PATH=f"{self.bin}{os.pathsep}{env['PATH']}", CALLS=str(self.calls))
        text = (ROOT / "resources" / script).read_text(encoding="utf-8")
        return subprocess.run([BASH], cwd=self.workspace, input=text.encode(), capture_output=True, env=env)

    def test_the_signature_files_are_not_named_after_the_key_alias(self):
        # OP-10: without -sigfile, jarsigner names META-INF/<ALIAS>.SF after the alias, a Vault value, and
        # entry-comparison.txt archives the names.
        self.exe("jarsigner", """printf '%s\\n' "$@" > "$CALLS"
args=("$@")
for i in "${!args[@]}"; do [ "${args[$i]}" = -signedjar ] && out=${args[$((i + 1))]}; done
cp "${args[-2]}" "$out"
""")
        (self.workspace / "unsigned.aab").write_bytes(b"bundle")
        result = self.run_script("android/release/sign-aab.sh", {
            "UNSIGNED_AAB": "unsigned.aab", "SIGNED_AAB": "release/signed.aab",
            "UPLOAD_JKS_B64": base64.b64encode(b"keystore").decode("ascii"),
            "STORE_PASSWORD": "store", "KEY_PASSWORD": "key", "KEY_ALIAS": "fixturealias",
        })
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        args = self.calls.read_text(encoding="utf-8").splitlines()
        self.assertIn("-sigfile", args)
        self.assertEqual(args[args.index("-sigfile") + 1], "CERT")
        self.assertNotIn(b"fixturealias", result.stdout + result.stderr)

    def test_the_play_service_account_is_decoded_on_tmpfs_and_removed(self):
        # OP-11: the service account file never lands on the workspace disk.
        (self.workspace / "release").mkdir()
        (self.workspace / "release/app.aab").write_bytes(b"bundle")
        (self.workspace / ".play-release-notes.json").write_text('{"en-US": "Notes"}', encoding="utf-8")
        common = {"PLAY_SERVICE_JSON_B64": SERVICE, "PLAY_TOOLS": "tools", "PLAY_PACKAGE_NAME": "com.example.app"}
        scripts = {
            # script: (position of the key file among python3's arguments, its other settings)
            "play/play-upload.sh": (2, {"PLAY_AAB_GLOB": "release/*.aab", "PLAY_TRACK": "alpha",
                                        "PLAY_RELEASE_STATUS": "completed"}),
            "play/play-preflight.sh": (2, {"PLAY_VERSION_NAME": "1.0", "PLAY_VERSION_CODE": "1"}),
            "play/play-draft-listing.sh": (3, {"PLAY_LISTING_OPERATION": "save-default", "PLAY_DRAFT_VERSION_CODE": "1",
                                               "PLAY_DRAFT_AAB_SHA256": "b" * 64, "PLAY_METADATA_ROOT": "play",
                                               "PLAY_LISTING_PLAN_SHA256": "a" * 64,
                                               "PLAY_LISTING_INTERNAL_STATUS": "completed"}),
        }
        for script, (position, settings) in scripts.items():
            with self.subTest(script=script):
                self.exe("python3", f"""key=${{{position}}}
test "$(cat "$key")" = fixture-service
printf '%s\\n' "$key" > "$CALLS"
""")
                result = self.run_script(script, {**common, **settings})
                self.assertEqual(result.returncode, 0, result.stderr.decode())
                key = self.calls.read_text(encoding="utf-8").strip()
                self.assertTrue(key.startswith("/dev/shm/"), key)
                self.assertFalse(Path(key).exists())


if __name__ == "__main__":
    unittest.main()
