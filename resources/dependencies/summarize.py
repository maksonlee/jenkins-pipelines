"""Summarize one dependencyUpdates run for the Jenkins build: the Gradle Versions Plugin's JSON report
(<reports>/gradle/report.json) and, for a Flutter app, `flutter pub outdated --json` (<reports>/pub-outdated.json).

Writes <reports>/summary.md and <reports>/description.txt (one line for the build description) and prints the
summary. Exit status: 0 when nothing is out of date, 1 when a newer version exists (the build becomes unstable),
2 when a report is missing or unreadable. Versions the plugin could not look up are listed but change nothing.

In a Flutter app's Gradle build, the root project and :app are the app's own; every other project is the Android
part of a Flutter plugin, whose dependencies change with its Dart package. Those are listed apart and do not count,
and the Flutter engine artifacts (io.flutter, versioned by the Flutter SDK) are one line.

Usage: python3 -I summarize.py <reports> [--flutter]
"""

import json
import sys
from pathlib import Path


def newest(entry):
    available = entry.get("available") or {}
    for key in ("release", "milestone", "integration"):
        if available.get(key):
            return available[key]
    return "?"


def coordinate(entry):
    return f"{entry.get('group')}:{entry.get('name')}"


APP_PROJECTS = {":", ":app"}


def gradle_section(report, flutter):
    """Return (count, running, current, own lines, Flutter plugin lines, notes)."""
    lines = []
    found = 0
    gradle = report.get("gradle") or {}
    running = (gradle.get("running") or {}).get("version") or "?"
    current = gradle.get("current") or {}
    if current.get("isUpdateAvailable"):
        found += 1
        lines.append(f"- Gradle {running} -> {current.get('version')}")
    elif current.get("isFailure"):
        lines.append(f"- Gradle {running}: the newest release could not be looked up ({current.get('reason')})")
    plugin_lines = []
    for entry in sorted((report.get("outdated") or {}).get("dependencies") or [], key=coordinate):
        line = f"- {coordinate(entry)} {entry.get('version')} -> {newest(entry)}"
        declaring = set(entry.get("declaringProjects") or [])
        if flutter and declaring and not declaring & APP_PROJECTS:
            plugin_lines.append(line + f" ({', '.join(sorted(declaring))})")
        else:
            found += 1
            lines.append(line)
    exceeded = (report.get("exceeded") or {}).get("dependencies") or []
    unresolved = (report.get("unresolved") or {}).get("dependencies") or []
    notes = []
    for entry in sorted(exceeded, key=coordinate):
        notes.append(f"- {coordinate(entry)}: declared {entry.get('version')}, newer than the newest found "
                     f"({entry.get('latest')})")
    engine = [entry for entry in unresolved if flutter and entry.get("group") == "io.flutter"]
    if engine:
        notes.append(f"- {len(engine)} Flutter engine artifacts (io.flutter): versioned by the Flutter SDK")
    for entry in sorted(unresolved, key=coordinate):
        if entry not in engine:
            notes.append(f"- {coordinate(entry)} {entry.get('version')}: the newest version could not be looked up")
    return found, running, current, lines, plugin_lines, notes


def pub_section(report):
    lines = []
    for package in sorted(report.get("packages") or [], key=lambda p: p.get("package") or ""):
        if package.get("kind") not in ("direct", "dev"):
            continue
        current = (package.get("current") or {}).get("version")
        latest = (package.get("latest") or {}).get("version")
        if not current or not latest or current == latest:
            continue
        resolvable = (package.get("resolvable") or {}).get("version")
        note = "" if resolvable == latest else f" (the constraints allow up to {resolvable})"
        kind = " (dev)" if package.get("kind") == "dev" else ""
        flags = [text for key, text in (("isCurrentAffectedByAdvisory", "current version has a security advisory"),
                                         ("isCurrentRetracted", "current version retracted"),
                                         ("isDiscontinued", "discontinued")) if package.get(key)]
        lines.append(f"- {package.get('package')}{kind} {current} -> {latest}{note}" +
                     "".join(f"; {flag}" for flag in flags))
    return lines


def main(argv):
    if len(argv) < 2 or len(argv) > 3 or (len(argv) == 3 and argv[2] != "--flutter"):
        print(__doc__.strip().splitlines()[-1], file=sys.stderr)
        return 2
    reports = Path(argv[1])
    flutter = len(argv) == 3
    try:
        gradle_report = json.loads((reports / "gradle" / "report.json").read_text(encoding="utf-8"))
        pub_report = json.loads((reports / "pub-outdated.json").read_text(encoding="utf-8")) if flutter else None
    except (OSError, ValueError) as error:
        print(f"dependency report missing or unreadable: {error}", file=sys.stderr)
        return 2

    found, running, current, gradle_lines, plugin_lines, notes = gradle_section(gradle_report, flutter)
    library_count = found - (1 if current.get("isUpdateAvailable") else 0)
    out = ["# Dependency updates", ""]
    described = []
    if flutter:
        pub_lines = pub_section(pub_report)
        found += len(pub_lines)
        out += ["## Dart packages (flutter pub outdated)", ""] + (pub_lines or ["- All up to date."]) + [""]
        if pub_lines:
            described.append(f"{len(pub_lines)} Dart")
    out += ["## Gradle build (Gradle Versions Plugin, pre-releases left out)", ""]
    out += gradle_lines or ["- All up to date."]
    if plugin_lines:
        out += ["", "Declared by Flutter plugins (they change with the plugin's Dart package; not counted):", ""]
        out += plugin_lines
    if library_count:
        described.append(f"{library_count} Gradle")
    if current.get("isUpdateAvailable"):
        described.append(f"Gradle {running} -> {current.get('version')}")
    if notes:
        out += ["", "Not compared:", ""] + notes
    out += ["", "Full reports: gradle/report.txt" + (", pub-outdated.txt" if flutter else "") + "."]

    summary = "\n".join(out) + "\n"
    (reports / "summary.md").write_text(summary, encoding="utf-8")
    description = ("Updates: " + ", ".join(described)) if described else "Up to date"
    (reports / "description.txt").write_text(description + "\n", encoding="utf-8")
    print(summary, end="")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
