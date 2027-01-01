"""Say what a complete validation has proved about one revision, from the files it left and not from its exit status.

  python3 judge.py --evidence <folder> --source <checkout> --commit <sha> --mode full|full-release --exit <status>

Writes <folder>/verdict.json and ends with 0 for a complete pass, 3 when something could not run and 1 for everything
else: a failure, or evidence that is missing, of another revision, of other APKs or in conflict with the exit status.
"""
import argparse
import hashlib
import json
import pathlib
import subprocess
import sys

PASSED, FAILED, BLOCKED = 0, 1, 3


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def git(source, *arguments):
    return subprocess.run(["git", "-C", str(source), *arguments], capture_output=True, text=True, check=True).stdout.strip()


def judge(evidence, source, commit, mode, status):
    """The verdict and why."""
    problems = []
    try:
        head, dirty = git(source, "rev-parse", "HEAD"), git(source, "status", "--porcelain")
    except (OSError, subprocess.CalledProcessError) as problem:
        return FAILED, [f"The checkout cannot be read: {type(problem).__name__}"]
    if head != commit:
        problems.append(f"The checkout is at {head}")
    if dirty:
        problems.append("The checkout has changed")
    try:
        summary = json.loads((evidence / "validation" / "summary.json").read_text(encoding="utf-8"))
        stages = summary["stages"]
        found = {"mode": summary["mode"], "release": summary["release"], "changed": summary["source"]["changedDuringTheRun"]}
        revision = summary["source"]["revision"]
        said, complete, finished = summary["exitStatus"], summary["complete"], summary["finished"]
        states = [stage["status"] for stage in stages]
    except (OSError, ValueError, KeyError, TypeError) as problem:
        return FAILED, [*problems, f"The validation left no readable summary: {type(problem).__name__}: {problem}"]
    if revision != commit:
        problems.append(f"The run tested {revision}")
    expected = {"mode": "full", "release": mode == "full-release", "changed": False}
    if found != expected:
        problems.append(f"The run was {found}, not {expected}")
    if said != status:
        problems.append(f"The summary says {said} and the exit status {status}")
    if not finished:
        problems.append("The run never came to its end")
    if not states:
        problems.append("No stage has a result")
    try:
        built = dict(reversed(line.split(maxsplit=1)) for line in (evidence / "SHA256SUMS").read_text().splitlines())
        tested = {sha256(path) for path in sorted((evidence / "validation" / "apk").glob("*.apk"))}
    except (OSError, ValueError) as problem:
        return FAILED, [*problems, f"The APKs of this build cannot be read: {type(problem).__name__}"]
    if len(built) != 2 or tested != set(built.values()):
        problems.append("The devices did not test the two APKs of this build")
    if problems or status not in (PASSED, BLOCKED) or "failed" in states:
        return FAILED, problems or [f"The validation failed: {', '.join(summary.get('failed', [])[:8]) or f'exit status {status}'}"]
    if status == BLOCKED or not complete or set(states) != {"passed"}:
        blocked = [entry["stage"] for entry in summary.get("blocked", [])]
        return BLOCKED, [f"Not everything could run: {', '.join(blocked[:8]) or summary.get('problems', [])[:3]}"]
    return PASSED, []


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--evidence", type=pathlib.Path, required=True)
    parser.add_argument("--source", type=pathlib.Path, required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--mode", choices=("full", "full-release"), required=True)
    parser.add_argument("--exit", type=int, required=True, dest="status")
    options = parser.parse_args(argv)
    code, reasons = judge(options.evidence, options.source, options.commit, options.mode, options.status)
    verdict = {PASSED: "passed", FAILED: "failed", BLOCKED: "blocked"}[code]
    (options.evidence / "verdict.json").write_text(json.dumps(
        {"verdict": verdict, "commit": options.commit, "mode": options.mode, "reasons": reasons}, indent=1) + "\n", encoding="utf-8")
    print(f"{options.commit} ({options.mode}): {verdict}")
    for reason in reasons:
        print(reason)
    return code


if __name__ == "__main__":
    sys.exit(main())
