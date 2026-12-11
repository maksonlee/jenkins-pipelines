#!/usr/bin/env python3
"""Summarize the weekly check-mode runs of homelab-ansible's playbooks.

Usage: summarize.py LOG_DIR PLAYBOOK...

Each PLAYBOOK has LOG_DIR/<playbook>.log (ansible-playbook's output, run with --check and without --diff) and
LOG_DIR/<playbook>.rc (its exit status). Prints one line per playbook and, below it, each host that differs, with
the "N to change: ..." line its role reported, which names files but holds none of their content. Exits 0 when every
host had nothing to change, 1 when a host differs, and 2 when a run failed, reached no host or left no recap.
"""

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

SUCCESS, DIFFERS, FAILED = 0, 1, 2


def hosts(n):
    return f"{n} host" + ("" if n == 1 else "s")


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
