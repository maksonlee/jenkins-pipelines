"""Apply a dependencyUpdates report to a project's version catalog and Gradle wrapper, for the job to build, test and
commit. Reads <reports>/updates.json (written by summarize.py) and edits, under <gradle-dir>:

- gradle/libs.versions.toml: the [versions] entry a library or plugin refers to (version.ref), or its own version;
- gradle/wrapper/gradle-wrapper.properties: when AGP's new version needs a newer Gradle, distributionUrl and, if the
  file has one, distributionSha256Sum, as Android Studio's AGP Upgrade Assistant does. A newer wrapper stays.

An item of the report is applied when its declarations can be changed: for AGP, Kotlin and KSP that is the plugin or
library declared in the catalog (the other members change with it); for any other item every member. A version.ref is
changed only when every coordinate that uses it and that the report lists is out of date with the same newer version.
AGP is not changed when the Gradle version it needs is unknown or the wrapper cannot follow it. Documentation is not
changed: version numbers there may be records of an earlier state.

The items that can be applied are numbered from 0 in <reports>/upgrade-units.txt (number, tab, item). By default all
of them are applied to the files as they are; --units 0,2 applies only those, and --failed 1 lists item 1 as one the
build or tests failed with. The job calls it again on the original files for each attempt, and the plan is the same
each time.

Writes <reports>/upgrade.md, <reports>/changed-files.txt (paths from the repository root, which is <gradle-dir>'s
git top level given as --repo-root) and <reports>/commit-message.txt, and prints the summary. Exit status: 0 when a
file changed, 3 when nothing could be applied, 2 on a usage or input error.

Usage: python3 -I upgrade.py <reports> <gradle-dir> [--repo-root DIR] [--units N,...] [--failed N,...]
       [--gradle-distributions URL]
"""

import argparse
import json
import re
import sys
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

GRADLE_DISTRIBUTIONS = "https://services.gradle.org/distributions"
CATALOG = Path("gradle/libs.versions.toml")
WRAPPER = Path("gradle/wrapper/gradle-wrapper.properties")


class Catalog:
    """The declarations of a version catalog and line-preserving edits to its text."""

    def __init__(self, text):
        self.text = text
        data = tomllib.loads(text)
        self.versions = data.get("versions") or {}
        self.declared = {}
        for section in ("libraries", "plugins"):
            for alias, entry in (data.get(section) or {}).items():
                coordinate, version = self.parse(section, entry)
                if coordinate:
                    self.declared[coordinate] = (section, alias, version)

    @staticmethod
    def parse(section, entry):
        if isinstance(entry, str):
            parts = entry.split(":")
            if section == "plugins":
                return f"{parts[0]}:{parts[0]}.gradle.plugin", parts[1] if len(parts) == 2 else None
            return (f"{parts[0]}:{parts[1]}", parts[2] if len(parts) == 3 else None) if len(parts) >= 2 else (None, None)
        if section == "plugins":
            plugin = entry.get("id")
            return (f"{plugin}:{plugin}.gradle.plugin" if plugin else None), entry.get("version")
        module = entry.get("module") or (f"{entry['group']}:{entry['name']}" if "group" in entry and "name" in entry
                                         else None)
        return module, entry.get("version")

    def location(self, coordinate):
        """Return ("ref", name), ("inline", (section, alias)) or None for a coordinate's version."""
        if coordinate not in self.declared:
            return None
        section, alias, version = self.declared[coordinate]
        if isinstance(version, dict) and set(version) == {"ref"} and version["ref"] in self.versions:
            return "ref", version["ref"]
        if isinstance(version, str):
            return "inline", (section, alias)
        return None  # no version (a BOM or platform sets it) or a rich version

    def users(self, ref):
        return [coordinate for coordinate, (_, _, version) in self.declared.items()
                if isinstance(version, dict) and version.get("ref") == ref]

    def current(self, place):
        kind, key = place
        if kind == "ref":
            return self.versions[key]
        section, alias = key
        return self.declared_version(section, alias)

    def declared_version(self, section, alias):
        for coordinate, (s, a, version) in self.declared.items():
            if (s, a) == (section, alias):
                return version
        return None

    def section_span(self, name):
        header = re.search(rf"^\[{re.escape(name)}\][ \t]*\r?$", self.text, re.M)
        if not header:
            raise ValueError(f"[{name}] not found")
        following = re.search(r"^\[", self.text[header.end():], re.M)
        return header.end(), header.end() + following.start() if following else len(self.text)

    def set(self, place, old, new):
        kind, key = place
        section, start_key = ("versions", key) if kind == "ref" else key
        start, end = self.section_span(section)
        body = self.text[start:end]
        line = re.compile(rf'^([ \t]*"?{re.escape(start_key)}"?[ \t]*=[^\r\n]*)', re.M)
        matches = list(line.finditer(body))
        if len(matches) != 1:
            raise ValueError(f"{section}.{start_key}: expected one line, found {len(matches)}")
        found = matches[0].group(1)
        if kind == "ref":
            changed = re.sub(rf'=([ \t]*)"{re.escape(old)}"', rf'=\g<1>"{new}"', found, count=1)
        else:
            changed = re.sub(rf'(version[ \t]*=[ \t]*)"{re.escape(old)}"', rf'\g<1>"{new}"', found, count=1)
            if changed == found:
                changed = re.sub(rf':{re.escape(old)}"', f':{new}"', found, count=1)
        if changed == found:
            raise ValueError(f"{section}.{start_key}: version {old} not found on its line")
        self.text = self.text[:start] + body[:matches[0].start(1)] + changed + body[matches[0].end(1):] + \
            self.text[end:]


def version_key(version):
    base, _, suffix = version.partition("-")
    numbers = [int(part) if part.isdigit() else 0 for part in base.split(".")]
    return numbers + [0] * (4 - len(numbers)), 0 if suffix else 1


def plan_catalog(catalog, updates):
    """Return (units [{"line", "changes": {place: (old, new)}, "family"}], not applied lines)."""
    outdated = {f"{m['group']}:{m['name']}": m for item in updates["items"] for m in item["members"]}
    up_to_date = set(updates.get("up_to_date") or [])
    agp = updates.get("agp") or {}
    units, skipped = [], []
    for item in updates["items"]:
        line = item.get("line") or ", ".join(f"{m['group']}:{m['name']}" for m in item["members"])
        if item.get("family") == "AGP" and not agp.get("gradle"):
            skipped.append(f"{line}: the Gradle version it needs is unknown")
            continue
        wanted, reasons = {}, []
        for m in item["members"]:
            coordinate = f"{m['group']}:{m['name']}"
            place = catalog.location(coordinate)
            if place is None:
                if not item.get("family"):
                    reasons.append(f"{coordinate} has no version to change in the catalog")
                continue
            if place[0] == "ref":
                others = [c for c in catalog.users(place[1]) if c != coordinate]
                blocked = [c for c in others if c in up_to_date or (c in outdated and outdated[c]["newest"] != m["newest"])]
                if blocked:
                    reasons.append(f"version.ref {place[1]} is shared with {', '.join(sorted(blocked))}")
                    continue
            if catalog.current(place) != m["version"]:
                reasons.append(f"{coordinate}: the catalog has {catalog.current(place)}, the build resolved "
                               f"{m['version']}")
                continue
            if wanted.get(place, m["newest"]) != m["newest"]:
                reasons.append(f"{coordinate}: members of {place[1]} want different versions")
                continue
            wanted[place] = m["newest"]
        if reasons or not wanted:
            skipped.append(f"{line}: " + ("; ".join(reasons) if reasons else "nothing declared in the catalog"))
            continue
        units.append({"line": line, "family": item.get("family"),
                      "changes": {place: (catalog.current(place), new) for place, new in wanted.items()}})
    return units, skipped


def gradle_sha256(version, kind, base):
    url = f"{base.rstrip('/')}/gradle-{version}-{kind}.zip.sha256"
    with urllib.request.urlopen(url, timeout=60) as response:
        value = response.read().decode("ascii").strip()
    if not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError(f"unexpected checksum from {url}")
    return value


def plan_wrapper(text, needed, base):
    """Return (new text or None, line, reason)."""
    match = re.search(r"^distributionUrl=[^\r\n]*gradle-([0-9][^-/]*(?:-[a-z]+-?[0-9]*)?)-(bin|all)\.zip[ \t]*\r?$", text,
                      re.M)
    if not match:
        return None, None, "distributionUrl has no Gradle version"
    running, kind = match.group(1), match.group(2)
    if version_key(running) >= version_key(needed):
        return None, None, None
    new = text[:match.start(1)] + needed + text[match.end(1):]
    if re.search(r"^distributionSha256Sum=", new, re.M):
        try:
            checksum = gradle_sha256(needed, kind, base)
        except (OSError, urllib.error.URLError, ValueError) as error:
            return None, None, f"the checksum of Gradle {needed} could not be read ({error})"
        new = re.sub(r"^distributionSha256Sum=[^\r\n]*", f"distributionSha256Sum={checksum}", new, count=1, flags=re.M)
    return new, f"Gradle wrapper {running} -> {needed}", None


def numbers(text):
    return [int(part) for part in text.split(",") if part != ""] if text else []


def main(argv):
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("reports", type=Path)
    parser.add_argument("gradle_dir", type=Path)
    parser.add_argument("--repo-root", type=Path)
    parser.add_argument("--units")
    parser.add_argument("--failed")
    parser.add_argument("--gradle-distributions", default=GRADLE_DISTRIBUTIONS)
    try:
        args = parser.parse_args(argv[1:])
        selected, failed = numbers(args.units), numbers(args.failed)
        updates = json.loads((args.reports / "updates.json").read_text(encoding="utf-8"))
        catalog_path = args.gradle_dir / CATALOG
        # Bytes in and out, so the files keep their line endings.
        catalog = Catalog(catalog_path.read_bytes().decode("utf-8")) if catalog_path.is_file() else None
    except SystemExit:
        print(__doc__.strip().splitlines()[-2], file=sys.stderr)
        return 2
    except (OSError, ValueError) as error:
        print(f"upgrade input missing or unreadable: {error}", file=sys.stderr)
        return 2
    root = (args.repo_root or args.gradle_dir).resolve()
    wrapper_path = args.gradle_dir / WRAPPER

    units, skipped = [], []
    if catalog is None:
        skipped += [f"{item.get('line')}: the project has no {CATALOG.as_posix()}" for item in updates["items"]]
    else:
        units, skipped = plan_catalog(catalog, updates)
        agp = updates.get("agp") or {}
        for unit in [unit for unit in units if unit["family"] == "AGP"]:
            text = wrapper_path.read_bytes().decode("utf-8") if wrapper_path.is_file() else ""
            new_text, wrapper_line, reason = plan_wrapper(text, agp["gradle"], args.gradle_distributions)
            if reason:
                units.remove(unit)
                skipped.append(f"{unit['line']}: {reason}")
            elif new_text:
                unit["wrapper"] = (new_text, f"{wrapper_line} (needed by AGP {agp['to']})")
    (args.reports / "upgrade-units.txt").write_text(
        "".join(f"{number}\t{unit['line']}\n" for number, unit in enumerate(units)), encoding="utf-8")
    if args.units is None:
        selected = list(range(len(units)))
    if any(number not in range(len(units)) for number in selected + failed) or set(selected) & set(failed):
        print(f"--units/--failed must name different items from 0 to {len(units) - 1}", file=sys.stderr)
        return 2

    changed, applied, changes = [], [], {}
    for number in selected:
        unit = units[number]
        for place, value in unit["changes"].items():
            if changes.setdefault(place, value) != value:
                print(f"items change {place} to different versions", file=sys.stderr)
                return 2
        applied.append(unit["line"])
        if unit.get("wrapper"):
            wrapper_path.write_bytes(unit["wrapper"][0].encode("utf-8"))
            changed.append(wrapper_path)
            applied.append(unit["wrapper"][1])
    if changes:
        for place, (old, new) in sorted(changes.items(), key=str):
            catalog.set(place, old, new)
        reread = Catalog(catalog.text)
        for place, (_, new) in changes.items():
            if reread.current(place) != new:
                print(f"catalog edit of {place} did not take", file=sys.stderr)
                return 2
        catalog_path.write_bytes(catalog.text.encode("utf-8"))
        changed.insert(0, catalog_path)
    skipped = [f"{units[number]['line']}: the build or tests failed with it" for number in failed] + skipped
    untried = [units[number]["line"] for number in range(len(units)) if number not in selected + failed]

    out = ["# Automatic upgrade", ""]
    out += ["Applied:", ""] + ([f"- {line}" for line in applied] or ["- Nothing."]) + [""]
    if skipped:
        out += ["Not applied (still in the report):", ""] + [f"- {line}" for line in skipped] + [""]
    if untried:
        out += ["Not in this attempt:", ""] + [f"- {line}" for line in untried] + [""]
    summary = "\n".join(out)
    (args.reports / "upgrade.md").write_text(summary, encoding="utf-8")
    (args.reports / "changed-files.txt").write_text(
        "".join(f"{path.resolve().relative_to(root).as_posix()}\n" for path in changed), encoding="utf-8")
    message = ["build: update dependencies from the weekly report", ""] + [f"- {line}" for line in applied]
    (args.reports / "commit-message.txt").write_text("\n".join(message) + "\n", encoding="utf-8")
    print(summary, end="")
    return 0 if changed else 3


if __name__ == "__main__":
    sys.exit(main(sys.argv))
