"""Summarize one dependencyUpdates run for the Jenkins build: the Gradle Versions Plugin's JSON report
(<reports>/gradle/report.json) and, for a Flutter app, `flutter pub outdated --json` (<reports>/pub-outdated.json).

Writes <reports>/summary.md, <reports>/description.txt (one line for the build description) and
<reports>/updates.json (the counted Gradle items and the AGP decision, read by upgrade.py) and prints the summary.
Exit status: 0 when nothing is out of date, 1 when a newer version exists (the build becomes unstable), 2 when a
report is missing or unreadable. Versions the plugin could not look up are listed but change nothing.

Each item is one decision. Artifacts that change together count once: everything the Android Gradle plugin (AGP)
resolves (com.android.tools*, the com.android.* plugin markers, com.google.testing.platform), the Kotlin artifacts and
plugins (org.jetbrains.kotlin*), KSP (com.google.devtools.ksp), and the artifacts of one group that have the same
version and the same newer version (an androidx release, for example).

Gradle follows AGP, as Android Studio's AGP Upgrade Assistant does: a newer Gradle release alone is not an update.
When AGP has a newer version, the AGP item names the Gradle version that version needs (SdkConstants
GRADLE_LATEST_VERSION in com.android.tools:common, whose version is AGP's plus 23.0.0) and whether the wrapper has to
be raised to it; a wrapper that is already as new is left alone.

In a Flutter app's Gradle build, the root project and :app are the app's own; every other project is the Android
part of a Flutter plugin, whose dependencies change with its Dart package. Those are listed apart and do not count,
and the Flutter engine artifacts (io.flutter, versioned by the Flutter SDK) are one line.

Usage: python3 -I summarize.py <reports> [--flutter] [--android-maven URL]
"""

import argparse
import io
import json
import struct
import sys
import urllib.error
import urllib.request
import zipfile
from collections import Counter
from pathlib import Path

GOOGLE_MAVEN = "https://dl.google.com/android/maven2"
APP_PROJECTS = {":", ":app"}
FAMILY_ORDER = ("AGP", "Kotlin", "KSP")


def newest(entry):
    available = entry.get("available") or {}
    for key in ("release", "milestone", "integration"):
        if available.get(key):
            return available[key]
    return "?"


def coordinate(entry):
    return f"{entry.get('group')}:{entry.get('name')}"


def is_agp(entry):
    group, name = entry.get("group") or "", entry.get("name") or ""
    return (group, name) == ("com.android.tools.build", "gradle") or (
        group.startswith("com.android.") and name == group + ".gradle.plugin")


def family(entry):
    group = entry.get("group") or ""
    if is_agp(entry) or group == "com.android.tools" or group.startswith("com.android.tools.") \
            or group == "com.google.testing.platform":
        return "AGP"
    if group == "org.jetbrains.kotlin" or group.startswith("org.jetbrains.kotlin."):
        return "Kotlin"
    if group == "com.google.devtools.ksp":
        return "KSP"
    return None


def version_key(version):
    """Order versions such as 9.6.0, 9.10 and 9.6.0-rc-1 (a suffix sorts before the release)."""
    base, _, suffix = version.partition("-")
    numbers = [int(part) if part.isdigit() else 0 for part in base.split(".")]
    return numbers + [0] * (4 - len(numbers)), 0 if suffix else 1


def class_constant(data, field):
    """Return the String constant of a static field in a Java class file."""
    if data[:4] != b"\xca\xfe\xba\xbe":
        raise ValueError("not a class file")
    count, = struct.unpack_from(">H", data, 8)
    pos, pool, index = 10, [None] * count, 1
    while index < count:
        tag = data[pos]
        pos += 1
        if tag == 1:
            length, = struct.unpack_from(">H", data, pos)
            pool[index] = ("utf8", data[pos + 2:pos + 2 + length].decode("utf-8", "replace"))
            pos += 2 + length
        elif tag == 8:
            pool[index] = ("string", struct.unpack_from(">H", data, pos)[0])
            pos += 2
        elif tag in (5, 6):
            pos += 8
            index += 1
        elif tag in (3, 4, 9, 10, 11, 12, 17, 18):
            pos += 4
        elif tag in (7, 16, 19, 20):
            pos += 2
        elif tag == 15:
            pos += 3
        else:
            raise ValueError(f"unknown constant pool tag {tag}")
        index += 1
    interfaces, = struct.unpack_from(">H", data, pos + 6)
    pos += 8 + 2 * interfaces
    fields, = struct.unpack_from(">H", data, pos)
    pos += 2
    for _ in range(fields):
        _, name, _, attributes = struct.unpack_from(">HHHH", data, pos)
        pos += 8
        for _ in range(attributes):
            attribute, length = struct.unpack_from(">HI", data, pos)
            if pool[name] == ("utf8", field) and pool[attribute] == ("utf8", "ConstantValue"):
                kind, value = pool[struct.unpack_from(">H", data, pos + 6)[0]]
                if kind == "string":
                    return pool[value][1]
            pos += 6 + length
    raise ValueError(f"{field} not found")


def gradle_for_agp(agp, maven):
    """Return (Gradle version, None) for an AGP version, or (None, reason)."""
    major, _, rest = agp.partition(".")
    if not major.isdigit() or not rest:
        return None, f"unexpected AGP version {agp}"
    tools = f"{int(major) + 23}.{rest}"
    url = f"{maven.rstrip('/')}/com/android/tools/common/{tools}/common-{tools}.jar"
    try:
        with urllib.request.urlopen(url, timeout=60) as response:
            jar = response.read()
        with zipfile.ZipFile(io.BytesIO(jar)) as archive:
            data = archive.read("com/android/SdkConstants.class")
        return class_constant(data, "GRADLE_LATEST_VERSION"), None
    except (OSError, urllib.error.URLError, zipfile.BadZipFile, KeyError, ValueError, struct.error) as error:
        return None, f"com.android.tools:common:{tools}: {error}"


def member(entry):
    return {"group": entry.get("group"), "name": entry.get("name"), "version": entry.get("version"),
            "newest": newest(entry)}


def gradle_section(report, flutter, maven):
    """Return (items, own lines, Flutter plugin lines, notes, AGP change or None, updates for upgrade.py)."""
    running = ((report.get("gradle") or {}).get("running") or {}).get("version") or "?"
    groups, plugin_lines = {}, []
    for entry in sorted((report.get("outdated") or {}).get("dependencies") or [], key=coordinate):
        line = f"{coordinate(entry)} {entry.get('version')} -> {newest(entry)}"
        declaring = set(entry.get("declaringProjects") or [])
        if flutter and declaring and not declaring & APP_PROJECTS:
            plugin_lines.append(f"- {line} ({', '.join(sorted(declaring))})")
            continue
        key = family(entry) or (entry.get("group") or "?", entry.get("version") or "?", newest(entry))
        groups.setdefault(key, []).append((entry, line))

    notes, lines, items, agp_change = [], [], 0, None
    updates = {"running_gradle": running, "agp": None, "items": [], "up_to_date": sorted(
        coordinate(entry) for entry in (report.get("current") or {}).get("dependencies") or [])}
    agp = [entry for entry, _ in groups.get("AGP", []) if is_agp(entry)]
    if "AGP" in groups and not agp:
        members = groups.pop("AGP")
        notes.append(f"- {len(members)} artifacts resolved by the Android Gradle plugin, which is up to date: they "
                     "change with it (" + ", ".join(coordinate(entry) for entry, _ in members) + ")")
    for key in [k for k in FAMILY_ORDER if k in groups] + sorted(k for k in groups if k not in FAMILY_ORDER):
        members = groups[key]
        items += 1
        updates["items"].append({"family": key if key in FAMILY_ORDER else None,
                                 "members": [member(entry) for entry, _ in members]})
        if key == "AGP":
            current = max((entry.get("version") for entry in agp), key=version_key)
            target = max((newest(entry) for entry in agp), key=version_key)
            agp_change = {"from": current, "to": target, "gradle": None}
            needed, reason = gradle_for_agp(target, maven)
            updates["agp"] = {"from": current, "to": target, "gradle": needed}
            if needed is None:
                gradle = f"the Gradle version it needs could not be read ({reason})"
            elif running != "?" and version_key(running) >= version_key(needed):
                gradle = f"needs Gradle {needed}; the build runs {running}: no change"
            else:
                gradle = f"needs Gradle {needed}; raise the wrapper from {running}"
                agp_change["gradle"] = (running, needed)
            lines.append(f"- AGP {current} -> {target} ({gradle})")
            updates["items"][-1]["line"] = f"AGP {current} -> {target}"
        elif key in FAMILY_ORDER:
            pair = Counter((entry.get("version"), newest(entry)) for entry, _ in members).most_common(1)[0][0]
            lines.append(f"- {key} {pair[0]} -> {pair[1]}")
            updates["items"][-1]["line"] = f"{key} {pair[0]} -> {pair[1]}"
        elif len(members) == 1:
            lines.append(f"- {members[0][1]}")
            updates["items"][-1]["line"] = members[0][1]
            continue
        else:
            group, version, latest = key
            names = ", ".join(entry.get("name") for entry, _ in members)
            lines.append(f"- {group}: {names} {version} -> {latest}")
            updates["items"][-1]["line"] = f"{group}: {names} {version} -> {latest}"
            continue
        lines += [f"    - {line}" for _, line in members]

    exceeded = (report.get("exceeded") or {}).get("dependencies") or []
    unresolved = (report.get("unresolved") or {}).get("dependencies") or []
    for entry in sorted(exceeded, key=coordinate):
        notes.append(f"- {coordinate(entry)}: declared {entry.get('version')}, newer than the newest found "
                     f"({entry.get('latest')})")
    engine = [entry for entry in unresolved if flutter and entry.get("group") == "io.flutter"]
    if engine:
        notes.append(f"- {len(engine)} Flutter engine artifacts (io.flutter): versioned by the Flutter SDK")
    for entry in sorted(unresolved, key=coordinate):
        if entry not in engine:
            notes.append(f"- {coordinate(entry)} {entry.get('version')}: the newest version could not be looked up")
    return items, lines, plugin_lines, notes, agp_change, updates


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


class Usage(argparse.ArgumentParser):
    def error(self, message):
        print(f"{message}\n{__doc__.strip().splitlines()[-1]}", file=sys.stderr)
        sys.exit(2)


def main(argv):
    parser = Usage(add_help=False)
    parser.add_argument("reports", type=Path)
    parser.add_argument("--flutter", action="store_true")
    parser.add_argument("--android-maven", default=GOOGLE_MAVEN)
    args = parser.parse_args(argv[1:])
    reports, flutter = args.reports, args.flutter
    try:
        gradle_report = json.loads((reports / "gradle" / "report.json").read_text(encoding="utf-8"))
        pub_report = json.loads((reports / "pub-outdated.json").read_text(encoding="utf-8")) if flutter else None
    except (OSError, ValueError) as error:
        print(f"dependency report missing or unreadable: {error}", file=sys.stderr)
        return 2

    items, gradle_lines, plugin_lines, notes, agp, updates = gradle_section(gradle_report, flutter, args.android_maven)
    found = items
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
    if items:
        described.append(f"{items} Gradle")
    if agp:
        described.append(f"AGP {agp['from']} -> {agp['to']}")
        if agp["gradle"]:
            described.append("Gradle {} -> {}".format(*agp["gradle"]))
    if notes:
        out += ["", "Not compared:", ""] + notes
    out += ["", "Items group the artifacts that change together. Gradle follows AGP; the newest Gradle release is "
                "in gradle/report.txt.",
            "", "Full reports: gradle/report.txt" + (", pub-outdated.txt" if flutter else "") + "."]

    summary = "\n".join(out) + "\n"
    (reports / "summary.md").write_text(summary, encoding="utf-8")
    description = ("Updates: " + ", ".join(described)) if described else "Up to date"
    (reports / "description.txt").write_text(description + "\n", encoding="utf-8")
    (reports / "updates.json").write_text(json.dumps(updates, indent=1) + "\n", encoding="utf-8")
    print(summary, end="")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
