import gzip
import hashlib
from datetime import datetime, timedelta, timezone
from email.message import Message
from io import BytesIO
import json
from pathlib import Path
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import call, patch

import release_ops as ops


COMMIT = "d" * 40


class ReleaseArchiveTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.scratch = Path(work.name)
        self.configs = {name: f"Fixture for {name}\n".encode() for name in ops.CONFIG_SHA}
        self.contents = {ops.BINARY: b"ELF fixture", "commit.txt": f"{COMMIT}\n".encode(), **self.configs}
        expected = {name: hashlib.sha256(contents).hexdigest() for name, contents in self.configs.items()}
        self.enterContext(patch.object(ops, "CONFIG_SHA", expected))
        self.enterContext(patch.object(ops, "run", side_effect=("ELF64 AArch64\nType: EXEC", "", "")))

    def archive(self, extra=()):
        archive = self.scratch / "release.tar.gz"
        manifest = b"".join(hashlib.sha256(payload).hexdigest().encode() + b"  " + name.encode() + b"\n"
                            for name, payload in sorted(self.contents.items()))
        contents = {**self.contents, "SHA256SUMS": manifest}
        with tarfile.open(archive, "w:gz") as bundle:
            for name, payload in contents.items():
                member = tarfile.TarInfo(name)
                member.size = len(payload)
                member.mode = 0o755 if name == ops.BINARY else 0o644
                bundle.addfile(member, BytesIO(payload))
            for member in extra:
                bundle.addfile(member)
        return archive

    def verify(self, archive):
        return ops.verified_bundle(archive, self.scratch / "out", COMMIT, ops.digest(archive))

    def test_verifies_every_reviewed_entry(self):
        archive = self.archive()
        receipt = self.verify(archive)
        self.assertEqual(receipt["commit"], COMMIT)
        self.assertEqual(receipt["binarySha256"], hashlib.sha256(self.contents[ops.BINARY]).hexdigest())

    def test_rejects_unknown_traversal_even_with_matching_outer_digest(self):
        archive = self.archive((tarfile.TarInfo("../outside"),))
        with self.assertRaisesRegex(ValueError, "Unexpected, duplicate or nonregular"):
            self.verify(archive)
        self.assertFalse((self.scratch / "outside").exists())

    def test_rejects_symlink_and_replacement_configs(self):
        duplicate = tarfile.TarInfo(ops.BINARY)
        duplicate.type = tarfile.SYMTYPE
        duplicate.linkname = "/bin/sh"
        with self.assertRaisesRegex(ValueError, "Unexpected, duplicate or nonregular"):
            self.verify(self.archive((duplicate,)))

    def test_matching_manifest_cannot_replace_systemd_unit(self):
        self.contents[f"systemd/{ops.WEB}"] = b"[Service]\nExecStart=/bin/sh\n"
        with self.assertRaisesRegex(ValueError, "differ from the reviewed"):
            self.verify(self.archive())


class LiveFeedTest(unittest.TestCase):
    def setUp(self):
        now = datetime.now(timezone.utc).isoformat()
        self.base = {"schemaVersion": 1, "mode": "live", "status": "ok", "lastSuccessAt": now, "checkedAt": now}
        self.alerts = {**self.base, "items": []}
        self.counties = ["63000", "64000", "09020", *(f"{index:05d}" for index in range(19))]
        self.codes = ["63000050", "64000010", "09020010", *(f"{index:08d}" for index in range(365))]
        self.observations = {county: {**self.base, "countyCode": county,
                                      "stations": [{"id": f"C0{county}", "observedAt": now}]}
                             for county in self.counties}
        self.forecast = {**self.base, "coverage": "nationwide", "towns": [{"code": code} for code in self.codes],
                         "countyFiles": {county: f"observations/{county}.json" for county in self.counties}}
        self.hidden_status = 404

    def request(self, path, method="GET", headers=None):
        response = Message()
        response["Content-Type"] = "application/json; charset=utf-8"
        if path.endswith("/catalog.json"):
            data = self.forecast
        elif path == "/v1/alerts.json":
            data = self.alerts
        elif path.startswith("/v1/observations/"):
            data = self.observations[path.rsplit("/", 1)[-1].removesuffix(".json")]
        elif path.startswith("/v1/towns/"):
            data = {**self.base, "town": {"code": path.split("/")[3]}, "periods": [{}]}
        else:
            return self.hidden_status, response, b""
        payload = json.dumps(data).encode()
        if headers and headers.get("Accept-Encoding") == "gzip":
            payload = gzip.compress(payload, mtime=0)
            response["Content-Encoding"] = "gzip"
        etag = f'"{hashlib.sha256(payload).hexdigest()}"'
        response["ETag"] = etag
        if headers and headers.get("If-None-Match") == etag:
            return 304, response, b""
        return 200, response, payload if method == "GET" else b""

    def test_empty_warning_list_and_variable_station_count_are_valid(self):
        receipt = ops.check_feed(self.request, all_counties=True)
        self.assertEqual(receipt["towns"], 368)
        self.assertEqual(receipt["observedStations"], 22)
        self.assertEqual(receipt["activeAlerts"], 0)

    def test_rejects_demo_old_data_and_hidden_routes(self):
        self.forecast["mode"] = "demo"
        with self.assertRaisesRegex(ValueError, "Invalid live weather data"):
            ops.check_feed(self.request, all_counties=False)
        self.forecast["mode"] = "live"
        self.forecast["lastSuccessAt"] = "2020-01-01T00:00:00+00:00"
        with self.assertRaisesRegex(ValueError, "outdated weather timestamp"):
            ops.check_feed(self.request, all_counties=False)
        self.forecast["lastSuccessAt"] = self.base["lastSuccessAt"]
        self.hidden_status = 200
        with self.assertRaisesRegex(ValueError, "exposed a private"):
            ops.check_feed(self.request, all_counties=False)

    def test_active_upgrade_refreshes_stale_alerts_before_health_checks(self):
        cases = (("ok", True, True), ("ok", False, True), ("stale", False, True),
                 ("stale", False, False), ("stale", False, None))
        for status, recent, synchronized in cases:
            with self.subTest(status=status, recent=recent, synchronized=synchronized):
                self.assert_active_refresh(self.alerts, ops.ALERT_COLLECTOR, "alerts", status, recent, synchronized)

    def test_active_upgrade_refreshes_any_stale_observation_county_before_health_checks(self):
        cases = (("ok", True, True), ("ok", False, True), ("stale", True, True),
                 ("stale", False, False), ("stale", False, None))
        # The final county is outside the origin/public sample used for readiness.
        report = self.observations[self.counties[-1]]
        for status, recent, synchronized in cases:
            with self.subTest(status=status, recent=recent, synchronized=synchronized):
                self.assert_active_refresh(report, ops.OBSERVATION_COLLECTOR, "observations",
                                           status, recent, synchronized)

    def assert_active_refresh(self, report, collector, name, status, recent, synchronized):
        report["status"] = status
        report["lastSuccessAt"] = self.base["lastSuccessAt"] if recent else "2020-01-01T00:00:00+00:00"
        collector_names = {ops.ALERT_COLLECTOR: "wait_for_alert_retry",
                           ops.OBSERVATION_COLLECTOR: "wait_for_observation_retry"}
        other = next(unit for unit in collector_names if unit != collector)
        refresh = call("systemctl", "start", collector, timeout=920)
        with tempfile.TemporaryDirectory() as work:
            directory = Path(work)
            bundle = directory / "bundle"
            bundle.mkdir()
            (bundle / ops.BINARY).write_bytes(b"new publisher")
            installed = directory / ops.BINARY
            installed.write_bytes(b"old publisher")
            certificate = directory / "live" / ops.HOST / "fullchain.pem"
            certificate.parent.mkdir(parents=True)
            certificate.touch()

            def system(*args, **_kwargs):
                if args == ("systemctl", "start", collector):
                    self.assertEqual(installed.read_bytes(), b"new publisher")
                    if not synchronized:
                        raise ValueError("Synchronization failed")
                    report.update(self.base)
                return "inactive" if args[:2] == ("systemctl", "is-active") else ""

            def publish_file(path, data, _mode):
                staged = path.with_name(f".{path.name}-fixture")
                staged.write_bytes(data)
                staged.replace(path)

            def check_deadline():
                self.assertEqual(installed.read_bytes(), b"old publisher")
                if synchronized is None:
                    raise ValueError("Retry deadline is outside the wait window")

            candidate = {"binarySha256": ops.digest(bundle / ops.BINARY)}
            with (patch.multiple(ops, INSTALL=installed, CERTBOT=directory, http_request=self.request,
                                 origin_request=self.request),
                  patch.object(ops, "verified_local_account"), patch.object(ops, "nginx_ready"),
                  patch.object(ops, "metadata"), patch.object(ops, "checked_directory"),
                  patch.object(ops, "verify_units"), patch.object(ops, "install_units") as install,
                  patch.object(ops, "configure_nginx"),
                  patch.object(ops, "origin_certificate", return_value="cert"),
                  patch.object(ops, "publish_file", side_effect=publish_file),
                  patch.object(ops, collector_names[collector], side_effect=check_deadline) as wait,
                  patch.object(ops, collector_names[other]) as other_wait,
                  patch.object(ops, "check_feed", wraps=ops.check_feed) as health,
                  patch.object(ops, "retry", side_effect=lambda check: check()),
                  patch.object(ops, "wait_for_public") as public,
                  patch.object(ops, "systemd_state", return_value=(True, True)),
                  patch.object(ops, "run", side_effect=system) as commands):
                if synchronized:
                    result = ops.install_release(bundle, candidate, "activate-production", None)
                    self.assertEqual(result["weather"]["activeAlerts"], 0)
                    self.assertEqual(result["weather"]["observationCountiesChecked"], 22)
                    self.assertEqual(installed.read_bytes(), b"new publisher")
                    health.assert_any_call(self.request, all_counties=True)
                    public.assert_called_once()
                else:
                    message = "outside the wait window" if synchronized is None else "Synchronization failed"
                    with self.assertRaisesRegex(ValueError, message):
                        ops.install_release(bundle, candidate, "activate-production", None)
                    self.assertEqual(installed.read_bytes(), b"old publisher")
                    for timer in ops.TIMERS:
                        self.assertIn(call("systemctl", "start", timer), commands.mock_calls)
                    public.assert_not_called()
                    health.assert_not_called()

            other_wait.assert_not_called()
            self.assertNotIn(call("systemctl", "start", other, timeout=920), commands.mock_calls)
            if status == "ok" and recent:
                wait.assert_not_called()
                self.assertNotIn(refresh, commands.mock_calls)
            elif synchronized is None:
                wait.assert_called_once_with()
                install.assert_not_called()
                self.assertNotIn(refresh, commands.mock_calls)
                self.assertFalse(any(entry.args[-1] == ops.WEB for entry in commands.mock_calls))
            else:
                wait.assert_called_once_with()
                self.assertEqual(commands.mock_calls.count(refresh), 1)
                stop = call("systemctl", "stop", f"taiwan-weather-{name}.timer")
                self.assertLess(commands.mock_calls.index(stop), commands.mock_calls.index(refresh))
                if synchronized:
                    restart = call("systemctl", "restart", ops.WEB)
                    self.assertLess(commands.mock_calls.index(refresh), commands.mock_calls.index(restart))


class WarningRetryTests(unittest.TestCase):
    def test_waits_for_a_nearby_deadline_without_waiting_for_a_long_backoff(self):
        now = datetime.now(timezone.utc)
        for seconds, waits in ((-1, False), (15, True), (120, False)):
            deadline = (now + timedelta(seconds=seconds)).isoformat()
            with (self.subTest(seconds=seconds), patch.object(ops, "run", return_value=deadline) as command,
                  patch.object(ops.time, "sleep") as sleep, patch.object(ops, "datetime", wraps=datetime) as clock):
                clock.now.return_value = now
                if seconds > ops.ALERT_RETRY_WAIT_SECONDS:
                    with self.assertRaisesRegex(ValueError, "Warning collector is backed off until"):
                        ops.wait_for_alert_retry()
                else:
                    ops.wait_for_alert_retry()
                if waits:
                    sleep.assert_called_once_with(seconds)
                else:
                    sleep.assert_not_called()
                self.assertEqual(command.call_args.args[:7],
                                 ("runuser", "-u", ops.ACCOUNT, "--", "/usr/bin/python3", "-I", "-c"))


class ObservationRetryTests(unittest.TestCase):
    def test_observation_backoff_wait_is_bounded(self):
        now = datetime.now(timezone.utc)
        self.assertEqual(ops.OBSERVATION_RETRY_WAIT_SECONDS, 60)
        for seconds in (-1, 15, 60, 61):
            deadline = (now + timedelta(seconds=seconds)).isoformat()
            with (self.subTest(seconds=seconds), patch.object(ops, "run", return_value=deadline) as command,
                  patch.object(ops.time, "sleep") as sleep, patch.object(ops, "datetime", wraps=datetime) as clock):
                clock.now.return_value = now
                if seconds <= 60:
                    ops.wait_for_observation_retry()
                else:
                    with self.assertRaisesRegex(ValueError, "Observation collector is backed off until"):
                        ops.wait_for_observation_retry()
                if 0 < seconds <= 60:
                    sleep.assert_called_once_with(seconds)
                else:
                    sleep.assert_not_called()
                self.assertEqual(command.call_args.args[:7],
                                 ("runuser", "-u", ops.ACCOUNT, "--", "/usr/bin/python3", "-I", "-c"))
                self.assertIn("O-A0001-001", " ".join(command.call_args.args[7:]))


class TimerTests(unittest.TestCase):
    def test_running_collector_restores_timers_without_restarting_feed(self):
        prior = {timer: (True, True) for timer in ops.TIMERS}
        with patch.object(ops, "run", side_effect=("", "", "", "", "activating", "", "", "", "")) as run:
            with self.assertRaisesRegex(ValueError, "collector is running"):
                ops.prepare_collectors(prior, ops.COLLECTORS)
        self.assertEqual([entry.args for entry in run.call_args_list[-4:]],
                         [("systemctl", "start", timer) for timer in ops.TIMERS])
        self.assertNotIn(ops.WEB, (entry.args[-1] for entry in run.call_args_list))


class CredentialTests(unittest.TestCase):
    def test_secret_preflight_uses_metadata_only(self):
        with (patch.object(ops.os.path, "lexists", return_value=True),
              patch.object(ops, "checked_directory"),
              patch.object(ops, "metadata", return_value=SimpleNamespace(st_size=10)) as inspect,
              patch.object(Path, "open", side_effect=AssertionError("Deployment must not read the CWA key"))):
            ops.check_secret()
        inspect.assert_called_once_with(ops.ENV, 0o600)


class OriginVhostTests(unittest.TestCase):
    def test_staged_site_is_closed_and_has_no_upstream(self):
        self.assertNotIn(b"proxy_pass", ops.STAGED_VHOST)
        self.assertNotIn(b"include", ops.STAGED_VHOST)
        self.assertIn(b"location = /v1/catalog.json { return 503; }", ops.STAGED_VHOST)
        self.assertIn(b"location / { return 404; }", ops.STAGED_VHOST)

        def request(path):
            return (503 if path == "/v1/catalog.json" else 404), None, b""

        self.assertEqual(ops.check_staged_feed(request), {"weatherReady": False, "catalogStatus": 503})
        with self.assertRaisesRegex(ValueError, "exposed a feed"):
            ops.check_staged_feed(lambda path: (503 if path == "/v1/catalog.json" else 200, None, b""))

    def test_promotes_only_the_reviewed_staged_vhost_and_can_restore_it(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "weather-vhost"
            path.write_bytes(ops.STAGED_VHOST)
            created, replaced = [], {}
            with (patch.object(ops, "AVAILABLE", path), patch.object(ops, "metadata"),
                  patch.object(ops, "publish_file", side_effect=lambda target, contents, mode: target.write_bytes(contents)),
                  patch.object(ops, "run")):
                ops.install_vhost(created, replaced, staged=False)
                self.assertEqual(path.read_bytes(), ops.VHOST)
                self.assertEqual(replaced, {path: ops.STAGED_VHOST})
                with self.assertRaisesRegex(ValueError, "Existing managed config differs"):
                    ops.install_vhost(created, replaced, staged=True)
                ops.restore_configs(created, replaced, nginx_changes=True)
                self.assertEqual(path.read_bytes(), ops.STAGED_VHOST)


class PrivacyTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        directory = Path(work.name)
        self.installed = directory / "publisher"
        self.site = directory / "vhost"
        self.privacy = directory / "privacy.html"
        self.installed.write_bytes(b"Publisher")
        self.site.write_bytes(ops.VHOST)
        self.body = b"<!doctype html><html><title>Privacy</title></html>"
        self.sha = hashlib.sha256(self.body).hexdigest()
        self.candidate = {"binarySha256": ops.digest(self.installed)}
        connection = SimpleNamespace(is_symlink=lambda: True,
                                     lstat=lambda: SimpleNamespace(st_uid=0),
                                     resolve=lambda: self.site)
        self.enterContext(patch.multiple(ops, INSTALL=self.installed, AVAILABLE=self.site,
                                         PRIVACY_DOCUMENT=self.privacy, ENABLED=connection))
        self.enterContext(patch.object(ops, "metadata"))
        self.enterContext(patch.object(ops, "nginx_ready"))
        self.enterContext(patch.object(ops, "origin_certificate", return_value="cert"))
        self.enterContext(patch.object(ops, "check_privacy", return_value={"privacySha256": self.sha}))
        self.enterContext(patch.object(ops, "publish_file", side_effect=lambda path, data, mode: path.write_bytes(data)))

    def test_approved_policy_reloads_only_nginx_and_survives_future_web_deploys(self):
        with patch.object(ops, "wait_for_public"), patch.object(ops, "run") as commands:
            result = ops.publish_privacy(self.candidate, self.body, self.sha, None)
            ops.install_vhost([], {}, staged=False)
        self.assertEqual(self.body, self.privacy.read_bytes())
        self.assertEqual(ops.PRIVACY_VHOST, self.site.read_bytes())
        self.assertEqual(self.sha, result["privacySha256"])
        self.assertEqual([call.args for call in commands.call_args_list],
                         [("nginx", "-t"), ("systemctl", "reload", "nginx")])

    def test_failed_external_check_restores_the_original_live_site(self):
        with (patch.object(ops, "wait_for_public", side_effect=ValueError("Failed verification")),
              patch.object(ops, "run")):
            with self.assertRaisesRegex(ValueError, "Failed verification"):
                ops.publish_privacy(self.candidate, self.body, self.sha, None)
        self.assertFalse(self.privacy.exists())
        self.assertEqual(ops.VHOST, self.site.read_bytes())

    def test_rejects_unapproved_bytes_and_custom_live_configs(self):
        with self.assertRaisesRegex(ValueError, "approved SHA-256"):
            ops.publish_privacy(self.candidate, b"Different page", self.sha, None)
        self.site.write_bytes(b"server { return 200; }")
        with self.assertRaisesRegex(ValueError, "reviewed live weather virtual host"):
            ops.publish_privacy(self.candidate, self.body, self.sha, None)
        self.assertFalse(self.privacy.exists())


if __name__ == "__main__":
    unittest.main()
