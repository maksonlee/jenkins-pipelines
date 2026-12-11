"""Offline tests of summarize.py with logs shaped as ansible-playbook writes them."""

import importlib.util
import io
import json
import tempfile
import unittest
import unittest.mock
from pathlib import Path

spec = importlib.util.spec_from_file_location("summarize", Path(__file__).with_name("summarize.py"))
summarize = importlib.util.module_from_spec(spec)
spec.loader.exec_module(summarize)


def report(host, msg):
    return f'TASK [role : Report what differs] ****\nok: [{host}] => {{\n    "msg": "{msg}"\n}}\n'


def recap(*rows):
    lines = ["PLAY RECAP *********************************************************************"]
    for host, changed, unreachable, failed in rows:
        lines.append(f"{host:<26} : ok=9    changed={changed}    unreachable={unreachable}    failed={failed}    "
                     "skipped=12   rescued=0    ignored=0   ")
    return "\n".join(lines) + "\n"


class SummarizeTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)

    def write(self, playbook, text, rc=0):
        (self.dir / f"{playbook}.log").write_text(text)
        (self.dir / f"{playbook}.rc").write_text(f"{rc}\n")

    def run_main(self, *playbooks):
        with unittest.mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            status = summarize.main(["summarize.py", str(self.dir), *playbooks])
        return status, out.getvalue()

    def test_nothing_to_change_on_any_host(self):
        self.write("sudo", report("app", "0 to change; 0 to remove") + report("ldap", "0 to change; 0 to remove")
                   + recap(("app", 0, 0, 0), ("ldap", 0, 0, 0)))
        self.write("php", report("app", "0 to change") + recap(("app", 0, 0, 0)))
        status, out = self.run_main("sudo", "php")
        self.assertEqual(status, summarize.SUCCESS)
        self.assertEqual(out, "sudo: 2 hosts, nothing to change\nphp: 1 host, nothing to change\n")

    def test_a_host_that_differs_is_named_with_its_files(self):
        self.write("sudo", report("app", "0 to change; 0 to remove")
                   + report("osm", "1 to change: /etc/sudoers.d/administrator; 0 to remove")
                   + report("proxy", "0 to change; 1 to remove: /etc/sudoers.d/old")
                   + recap(("app", 0, 0, 0), ("osm", 1, 0, 0), ("proxy", 1, 0, 0)))
        status, out = self.run_main("sudo")
        self.assertEqual(status, summarize.DIFFERS)
        self.assertEqual(out.splitlines(), [
            "sudo: 2 of 3 hosts differ",
            "  osm: 1 to change: /etc/sudoers.d/administrator; 0 to remove",
            "  proxy: 0 to change; 1 to remove: /etc/sudoers.d/old",
        ])

    def test_a_change_without_a_report_still_differs(self):
        self.write("nginx", report("app", "0 to change") + recap(("app", 2, 0, 0)))
        status, out = self.run_main("nginx")
        self.assertEqual(status, summarize.DIFFERS)
        self.assertIn("  app: changed=2", out)

    def test_a_failed_run_fails_and_outranks_a_difference(self):
        self.write("nginx", report("app", "1 to change: /etc/nginx/x") + recap(("app", 1, 0, 0)))
        self.write("certbot", "fatal: [ldap]: FAILED! => {}\n" + recap(("ldap", 0, 0, 1)), rc=2)
        status, out = self.run_main("nginx", "certbot")
        self.assertEqual(status, summarize.FAILED)
        self.assertIn("certbot: the run failed (exit status 2; failed or unreachable: ldap)", out)

    def test_an_unreachable_host_fails_even_with_exit_status_zero(self):
        self.write("sudo", recap(("app", 0, 0, 0), ("osm", 0, 1, 0)))
        status, out = self.run_main("sudo")
        self.assertEqual(status, summarize.FAILED)
        self.assertIn("failed or unreachable: osm", out)

    def test_no_recap_or_no_log_fails(self):
        self.write("php", "ERROR! the playbook could not be parsed\n", rc=4)
        status, out = self.run_main("php", "sudo")
        self.assertEqual(status, summarize.FAILED)
        self.assertIn("php: the run failed (exit status 4; no recap)", out)
        self.assertIn("sudo: no log or exit status", out)

    def look_at(self, lines, rc=0, failed_host=None):
        # certbot_check.yml's log: the hosts' reads, then the report that its "Show the report" task prints.
        shown = json.dumps({"msg": lines}, indent=4)
        rows = [("app", 0, 0, 0), ("ldap", 0, 0, 1 if failed_host == "ldap" else 0), ("localhost", 0, 0, 0)]
        text = (f"TASK [Show the report] ****\nok: [localhost] => {shown}\n\n" if lines is not None else "")
        self.write("certbot_check", text + "TASK [Stop when a host's output was missing or incomplete] ****\n"
                   "ok: [localhost]\n\n" + recap(*rows), rc=rc)

    def test_certbot_check_with_nothing_to_look_at_succeeds(self):
        self.look_at(["app: 1 renewals; certbot.timer active, enabled", "  app.example: dns-cloudflare, expires "
                      "2027-02-16 (67 days left)", "", "Nothing to look at."])
        status, out = self.run_main("certbot_check")
        self.assertEqual(status, summarize.SUCCESS)
        self.assertEqual(out, "certbot_check: 2 hosts, nothing to look at\n")

    def test_what_certbot_check_lists_makes_it_differ(self):
        self.look_at(["app: 1 renewals", "", "To look at:",
                      "- app app.example: renewal overdue, 20.0 of 90 days left",
                      "- ldap: certbot.service last ran on 2026-12-01 04:12 UTC, 10.2 days ago"])
        status, out = self.run_main("certbot_check")
        self.assertEqual(status, summarize.DIFFERS)
        self.assertEqual(out.splitlines(), [
            "certbot_check: 2 hosts, 2 to look at",
            "  - app app.example: renewal overdue, 20.0 of 90 days left",
            "  - ldap: certbot.service last ran on 2026-12-01 04:12 UTC, 10.2 days ago",
        ])

    def test_certbot_check_without_its_list_fails(self):
        for lines in (None, ["app: 1 renewals"], [{"line": "Nothing to look at."}]):
            with self.subTest(lines=lines):
                self.look_at(lines)
                status, out = self.run_main("certbot_check")
                self.assertEqual(status, summarize.FAILED)
                self.assertEqual(out, "certbot_check: the run left no list of what to look at\n")

    def test_a_failed_certbot_check_fails_whatever_its_list_says(self):
        self.look_at(["", "Nothing to look at."], rc=2, failed_host="ldap")
        status, out = self.run_main("certbot_check")
        self.assertEqual(status, summarize.FAILED)
        self.assertIn("certbot_check: the run failed (exit status 2; failed or unreachable: ldap)", out)

    def test_other_playbooks_are_not_read_for_a_list(self):
        # Only the playbooks in LOOK_AT_PLAYBOOKS are read for a list; the others keep their "N to change" lines.
        self.write("nginx", report("app", "1 to change: /etc/nginx/x") + "\nNothing to look at.\n"
                   + recap(("app", 1, 0, 0)))
        status, _ = self.run_main("nginx")
        self.assertEqual(status, summarize.DIFFERS)

    def test_only_the_last_recap_counts(self):
        # A host named in a task's output before the recap is not a recap row.
        self.write("php", "app : ok=1 changed=5 unreachable=0 failed=0\n" + report("app", "0 to change")
                   + recap(("app", 0, 0, 0)))
        status, _ = self.run_main("php")
        self.assertEqual(status, summarize.SUCCESS)


if __name__ == "__main__":
    unittest.main()
