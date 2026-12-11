#!/usr/bin/env python3
"""Summarize the weekly check-mode runs of homelab-ansible's playbooks.

Usage: summarize.py LOG_DIR PLAYBOOK...

Each PLAYBOOK has LOG_DIR/<playbook>.log (ansible-playbook's output, run with --check and without --diff) and
LOG_DIR/<playbook>.rc (its exit status). Prints one line per playbook and, below it, each host that differs, with
the "N to change: ..." line its role reported, which names files but holds none of their content. certbot_check.yml
changes nothing and ends with a list of what to look at instead, which is printed below its line. Exits 0 when every
host had nothing to change and nothing was to look at, 1 when a host differs or something is to look at, and 2 when
a run failed, reached no host, or left no recap or no list of what to look at.
"""

import json
import re
import sys
from pathlib import Path

RECAP = re.compile(
    r"^(?P<host>\S+)\s+:\s+ok=(?P<ok>\d+)\s+changed=(?P<changed>\d+)\s+unreachable=(?P<unreachable>\d+)"
    r"\s+failed=(?P<failed>\d+)",
    re.M,
)
# A role's report: `ok: [host] => {` and, on the next line, `"msg": "N to change..."`.
REPORT = re.compile(r'^ok: \[(?P<host>[^\]]+)\] => \{\n\s+"msg": "(?P<msg>\d+ to change[^"\n]*)"', re.M)
COUNTS = re.compile(r"(\d+) to (?:change|remove)")
# The playbooks that end with a list of what to look at, which their "Show the report" task prints on localhost:
# `ok: [localhost] => {`, the JSON of its "msg" list and `}`. The list ends with "Nothing to look at." or with
# "To look at:" and a "- ..." line for each thing to look at.
LOOK_AT_PLAYBOOKS = ("certbot_check",)
LOOK_AT = re.compile(r"^TASK \[Show the report\][^\n]*\nok: \[localhost\] => (\{\n.*?\n\})$", re.M | re.S)

SUCCESS, DIFFERS, FAILED = 0, 1, 2


def hosts(n):
    return f"{n} host" + ("" if n == 1 else "s")


def look_at(playbook, text, recap):
    """Return (status, lines) for a playbook in LOOK_AT_PLAYBOOKS whose run did not fail."""
    found = LOOK_AT.search(text)
    try:
        msg = json.loads(found[1])["msg"] if found else None
    except (ValueError, KeyError, TypeError):
        msg = None
    if (not isinstance(msg, list) or not all(isinstance(line, str) for line in msg)
            or not {"Nothing to look at.", "To look at:"} & set(msg)):
        return FAILED, [f"{playbook}: the run left no list of what to look at"]
    read = hosts(sum(1 for host in recap if host != "localhost"))
    if "To look at:" in msg:
        items = msg[msg.index("To look at:") + 1:]
        return DIFFERS, [f"{playbook}: {read}, {len(items)} to look at"] + [f"  {item}" for item in items]
    return SUCCESS, [f"{playbook}: {read}, nothing to look at"]


def summarize(log_dir, playbook):
    """Return (status, lines) for one playbook's run."""
    log_path = Path(log_dir) / f"{playbook}.log"
    rc_path = Path(log_dir) / f"{playbook}.rc"
    if not log_path.is_file() or not rc_path.is_file():
        return FAILED, [f"{playbook}: no log or exit status"]
    text = log_path.read_text(encoding="utf-8", errors="replace")
    rc = rc_path.read_text().strip()
    tail = text[text.rfind("PLAY RECAP"):] if "PLAY RECAP" in text else ""
    recap = {m["host"]: m for m in RECAP.finditer(tail)}
    reports = {}
    for m in REPORT.finditer(text):
        reports.setdefault(m["host"], []).append(m["msg"])

    broken = sorted(h for h, m in recap.items() if int(m["failed"]) or int(m["unreachable"]))
    if rc != "0" or not recap or broken:
        why = [f"exit status {rc}"]
        if not recap:
            why.append("no recap")
        if broken:
            why.append("failed or unreachable: " + ", ".join(broken))
        return FAILED, [f"{playbook}: the run failed ({'; '.join(why)})"]
    if playbook in LOOK_AT_PLAYBOOKS:
        return look_at(playbook, text, recap)

    differ = []
    for host in sorted(recap):
        msgs = reports.get(host, [])
        counted = any(int(n) for msg in msgs for n in COUNTS.findall(msg))
        changed = int(recap[host]["changed"])
        if counted or changed:
            shown = [msg for msg in msgs if any(int(n) for n in COUNTS.findall(msg))]
            differ.append(f"  {host}: " + ("; ".join(shown) if shown else f"changed={changed}"))
    if differ:
        return DIFFERS, [f"{playbook}: {len(differ)} of {hosts(len(recap))} differ"] + differ
    return SUCCESS, [f"{playbook}: {hosts(len(recap))}, nothing to change"]


def main(argv):
    if len(argv) < 3:
        print(__doc__.strip().splitlines()[2], file=sys.stderr)
        return FAILED
    worst = SUCCESS
    for playbook in argv[2:]:
        status, lines = summarize(argv[1], playbook)
        worst = max(worst, status)
        print("\n".join(lines))
    return worst


if __name__ == "__main__":
    sys.exit(main(sys.argv))
