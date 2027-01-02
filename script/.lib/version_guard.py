"""
Keep this repository's newer versions when a template sync would lower them.

Compares the version pins in the working tree with those at a base ref — the repository's own state before the
sync — and restores every pin the sync lowered. Which files hold pins and how to read them follows the dependency
bots: the managers .github/renovate.json enables, with their default file patterns, and its custom regex managers.
package-lock.json is compared as well, because security updates raise packages there that no package.json names.
Prints a Markdown report of what it restored.

Invoked by script/template-sync-guard; not intended to be run directly.
"""

from dataclasses import dataclass
import json
from pathlib import Path
import re
import subprocess
import sys

RENOVATE_CONFIG = Path(".github/renovate.json")
LOCK_FILE = "package-lock.json"
NPM_INSTALL = ["npm", "install", "--package-lock-only", "--ignore-scripts", "--no-audit", "--no-fund"]

# The managers Dependabot and Renovate both raise here, with Renovate's default file patterns. Each pattern names the
# dependency (`key`), its version (`version`) and the text a restore replaces (`value`).
MANAGERS: dict[str, tuple[list[str], re.Pattern[str]]] = {
    "mise": (
        [r"(^|/)\.?mise\.toml$", r"(^|/)\.?mise/config\.toml$"],
        # A key starts its line or follows the brace or comma of an inline table; its version is the string itself
        # or the `version` entry of a table, `key = { version = "1" }`.
        re.compile(
            r"""(?:^|[{,])[ \t]*(?P<key>(?:"[^"\n]*"|'[^'\n]*'|[A-Za-z0-9_.:@/-])+)[ \t]*=[ \t]*"""
            r"""(?:\{[^{}\n]*?\bversion[ \t]*=[ \t]*)?(?P<value>"(?P<version>\d[^"\n]*)")""",
            re.MULTILINE,
        ),
    ),
    "pip_requirements": (
        [r"(^|/)[\w-]*requirements([-._]\w+)?\.(txt|pip)$"],
        re.compile(
            r"^(?P<key>[A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?==(?P<value>(?P<version>[^\s;#]+))", re.MULTILINE
        ),
    ),
    "npm": (
        [r"(^|/)package\.json$"],
        re.compile(r'"(?P<key>(?:@[^"/]+/)?[^"@/][^"]*)":\s*(?P<value>"(?P<version>\d[^"]*)")'),
    ),
    "github-actions": (
        [r"(^|/)(workflow-templates|\.github/(workflows|actions))/.+\.ya?ml$", r"(^|/)action\.ya?ml$"],
        re.compile(r"uses:\s*(?P<key>[^@\s]+)@(?P<value>[0-9a-f]{40}\s*#\s*(?P<version>v?\d\S*))"),
    ),
}
PRE_RELEASE = re.compile(r"[-._]?(dev|a|alpha|b|beta|c|rc|pre|preview)[-._]?(\d*)", re.IGNORECASE)
SEMVER = re.compile(r"(?P<numbers>\d+\.\d+\.\d+)(?:-(?P<pre>[0-9A-Za-z.-]+))?(?:\+.*)?")
PRE_RELEASE_ORDER = {"dev": 0, "a": 1, "alpha": 1, "b": 2, "beta": 2, "c": 3, "rc": 3, "pre": 3, "preview": 3}

TOML_STRING = re.compile(r""""[^"\n]*"|'[^'\n]*'""")
TOML_TABLE = re.compile(r"^\[+(?P<table>[^\[\]\s].*?)\]+[ \t]*(?:#.*)?$", re.MULTILINE)

Occurrence = tuple[str, tuple[int, int], str]


@dataclass(frozen=True, slots=True)
class Reader:
    """One way to find pins: which files it applies to, and the pattern that reads them."""

    files: tuple[re.Pattern[str], ...]
    pattern: re.Pattern[str]
    key: str | None = None
    toml: bool = False


@dataclass(frozen=True, slots=True)
class Restore:
    """One pin the sync lowered and the value kept instead."""

    path: str
    key: str
    template: str
    kept: str


def version_key(version: str) -> tuple[tuple[int, ...], tuple[int, int, int]] | None:
    """Order versions numerically, with a pre-release below the release it leads to; None when there is no number."""
    match = re.match(r"[vV]?(\d+(?:\.\d+)*)(.*)", version)
    if not match:
        return None
    numbers = tuple(int(part) for part in match.group(1).split("."))
    pre = PRE_RELEASE.match(match.group(2))
    stage = (0, PRE_RELEASE_ORDER[pre.group(1).lower()], int(pre.group(2) or 0)) if pre else (1, 0, 0)
    return numbers, stage


def lower(new: str, old: str) -> bool:
    """Whether new is a lower version than old; versions that cannot be read never count as lower."""
    new_key, old_key = version_key(new), version_key(old)
    if new_key is None or old_key is None:
        return False
    width = max(len(new_key[0]), len(old_key[0]))
    new_numbers = new_key[0] + (0,) * (width - len(new_key[0]))
    old_numbers = old_key[0] + (0,) * (width - len(old_key[0]))
    return (new_numbers, new_key[1]) < (old_numbers, old_key[1])


def semver_key(version: str) -> tuple | None:
    """Order npm versions by SemVer precedence, whatever a pre-release is called; None when it is not SemVer."""
    match = SEMVER.fullmatch(version)
    if not match:
        return None
    # A number sorts below a word, and a release above each of its pre-releases.
    stage = [(0, int(part), "") if part.isdigit() else (1, 0, part) for part in (match["pre"] or "").split(".")]
    return tuple(int(part) for part in match["numbers"].split(".")), match["pre"] is None, stage


def renovate_pattern(pattern: str) -> re.Pattern[str]:
    """Turn a Renovate file pattern or match string into a Python regex."""
    if len(pattern) > 1 and pattern.startswith("/") and pattern.endswith("/"):
        pattern = pattern[1:-1]
    return re.compile(re.sub(r"\(\?<(?![=!])", "(?P<", pattern))


def readers(settings: dict) -> list[Reader]:
    """Return the pin readers the dependency bots' configuration implies."""
    enabled = settings.get("enabledManagers", tuple(MANAGERS))
    found = []
    for manager in enabled:
        if manager in MANAGERS:
            defaults, pattern = MANAGERS[manager]
            extra = settings.get(manager, {}).get("managerFilePatterns", [])
            files = tuple(renovate_pattern(file) for file in [*defaults, *extra])
            found.append(Reader(files, pattern, toml=manager == "mise"))
    if "custom.regex" not in enabled:
        return found
    for custom in settings.get("customManagers", []):
        files = tuple(renovate_pattern(file) for file in custom.get("managerFilePatterns", []))
        for match_string in custom.get("matchStrings", []):
            pattern = renovate_pattern(match_string)
            if "currentValue" not in pattern.groupindex:
                continue
            key = None if "depName" in pattern.groupindex else custom.get("depNameTemplate", match_string)
            found.append(Reader(files, pattern, key))
    return found


def pins(text: str, reader: Reader) -> dict[str, list[Occurrence]]:
    """
    Return every pin a reader finds, in file order: (version, span of the value, value).

    Grouped per dependency; in TOML per table and dependency, so that one tool pinned in two tables is never compared
    across them. In a ``[tools.<name>]`` table the dependency of ``version`` is the table's name.
    """
    found: dict[str, list[Occurrence]] = {}
    groups = reader.pattern.groupindex
    value, version = ("value", "version") if "value" in groups else ("currentValue", "currentValue")
    tables = list(TOML_TABLE.finditer(text)) if reader.toml else []
    for match in reader.pattern.finditer(text):
        key = reader.key or match["key" if "key" in groups else "depName"]
        if reader.toml:
            before = text[text.rfind("\n", 0, match.start()) + 1 : match.start()]
            if "#" in TOML_STRING.sub("", before):
                continue
            table = next((header["table"] for header in reversed(tables) if header.start() < match.start()), "")
            key = key.replace('"', "").replace("'", "")
            if key == "version" and table.startswith("tools."):
                key = table.removeprefix("tools.").strip("\"'")
            key = f"{table}\n{key}"
        found.setdefault(key, []).append((match[version], match.span(value), match[value]))
    return found


def base_text(base: str, path: str) -> str | None:
    """Return a file's content at the base ref, or None when it did not exist there."""
    result = subprocess.run(["git", "show", f"{base}:{path}"], capture_output=True, text=True, check=False)
    return result.stdout if result.returncode == 0 else None


def tracked_files() -> list[str]:
    """Return the files of the working tree."""
    return subprocess.run(["git", "ls-files"], capture_output=True, text=True, check=True).stdout.splitlines()


def lowered_packages(before: dict, after: dict) -> dict[str, tuple[str, str]]:
    """Return the packages a lock file has lower than before, by their path in it: (version now, version before)."""
    old_packages = before.get("packages", {})
    found = {}
    for location, package in after.get("packages", {}).items():
        old = old_packages.get(location, {})
        # The empty path is the project itself; one path can hold another package under an alias, given in `name`.
        if not location or package.get("name") != old.get("name"):
            continue
        version, old_version = package.get("version", ""), old.get("version", "")
        key, old_key = semver_key(version), semver_key(old_version)
        if key is not None and old_key is not None and key < old_key:
            found[location] = (version, old_version)
    return found


def guard_lock(base: str, path: str, *, fix: bool, package_changed: bool) -> tuple[list[Restore], list[Restore]]:
    """
    Find, and with fix restore, the packages a lock file has lower than at the base ref: (restored, not restored).

    npm then completes the file, and takes a restored package back where the template's dependencies need the lower
    version. When npm fails, the file stays as synced, so that the pins restored elsewhere are not lost with it —
    unless one of them is in the package.json beside it, which the synced file does not match: then the guard fails.
    """
    synced = Path(path).read_text(encoding="utf-8")
    old, new = json.loads(base_text(base, path) or "{}"), json.loads(synced)
    lowered = lowered_packages(old, new)
    kept = set(lowered)
    if fix and (lowered or package_changed):
        for location in lowered:
            new["packages"][location] = old["packages"][location]
        Path(path).write_text(json.dumps(new, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        try:
            subprocess.run(NPM_INSTALL, cwd=Path(path).parent, stdout=sys.stderr, check=True)
        except (OSError, subprocess.CalledProcessError) as error:
            Path(path).write_text(synced, encoding="utf-8")
            if package_changed:
                raise
            print(f"::warning::npm could not complete {path}, so it stays as synced: {error}", file=sys.stderr)
            kept = set()
        else:
            completed = json.loads(Path(path).read_text(encoding="utf-8"))
            kept = kept.intersection(completed["packages"]).difference(lowered_packages(old, completed))
            lowered = {name: found for name, found in lowered.items() if name in completed["packages"]}
            if not kept and not package_changed:
                Path(path).write_text(synced, encoding="utf-8")
    restores = {
        location: Restore(path, location.rpartition("node_modules/")[2], *versions)
        for location, versions in lowered.items()
    }
    return (
        [restore for location, restore in restores.items() if location in kept],
        [restore for location, restore in restores.items() if location not in kept],
    )


def guard(base: str, *, fix: bool) -> tuple[list[Restore], list[Restore]]:
    """Find, and with fix restore, every version lower than at the base ref: (restored, not restored)."""
    config = json.loads(RENOVATE_CONFIG.read_text(encoding="utf-8")) if RENOVATE_CONFIG.is_file() else {}
    restores = guard_pins(base, config, fix=fix)
    lost = []
    if "npm" in config.get("enabledManagers", MANAGERS):
        changed = {restore.path for restore in restores}
        for path in tracked_files():
            if Path(path).name == LOCK_FILE and Path(path).is_file():
                package_changed = str(Path(path).with_name("package.json")) in changed
                kept, not_kept = guard_lock(base, path, fix=fix, package_changed=package_changed)
                restores += kept
                lost += not_kept
    return list(dict.fromkeys(restores)), list(dict.fromkeys(lost))


def guard_pins(base: str, config: dict, *, fix: bool) -> list[Restore]:
    """Find, and with fix restore, every pin the dependency bots manage that the working tree has lower."""
    all_readers = readers(config)
    restores = []
    for path in tracked_files():
        applicable = [reader for reader in all_readers if any(file.search(path) for file in reader.files)]
        if not applicable or not Path(path).is_file():
            continue
        before = base_text(base, path)
        if before is None:
            continue
        text = Path(path).read_text(encoding="utf-8")
        replacements: set[tuple[tuple[int, int], str]] = set()
        for reader in applicable:
            kept = pins(before, reader)
            for key, occurrences in pins(text, reader).items():
                for (version, span, _), (old_version, _, old_value) in zip(
                    occurrences, kept.get(key, []), strict=False
                ):
                    if lower(version, old_version):
                        restores.append(Restore(path, key.rpartition("\n")[2], version, old_version))
                        replacements.add((span, old_value))
        if fix and replacements:
            untouched = len(text)
            for (start, end), value in sorted(replacements, reverse=True):
                # Two readers can find one pin, one with the quotes and one without: the inner value is enough.
                if end <= untouched:
                    text = text[:start] + value + text[end:]
                    untouched = start
            Path(path).write_text(text, encoding="utf-8")
    return restores


def report(restores: list[Restore], lost: list[Restore], *, fix: bool) -> str:
    """Write the restores as a Markdown section for the pull request and the job summary."""
    verb = "kept" if fix else "would keep"
    lines = [
        "### Newer versions kept",
        "",
        (
            "The template sync would have lowered these versions below what this repository already uses, so the sync"
            f" {verb} this repository's version:"
        ),
        "",
        "| File | Dependency | Template | Kept |",
        "| ---- | ---------- | -------- | ---- |",
    ]
    lines += [f"| `{r.path}` | `{r.key}` | {r.template} | {r.kept} |" for r in restores]
    if lost:
        lines += ["", "npm could not keep these, so the sync lowers them. Check them for security updates:", ""]
        lines += ["| File | Dependency | Template | Before |", "| ---- | ---------- | -------- | ------ |"]
        lines += [f"| `{r.path}` | `{r.key}` | {r.template} | {r.kept} |" for r in lost]
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> int:
    """Guard the working tree against the base ref given on the command line."""
    args = [arg for arg in argv if not arg.startswith("--")]
    fix = "--check" not in argv
    if len(args) != 1:
        print("usage: version_guard.py <base-ref> [--check]", file=sys.stderr)
        return 2
    restores, lost = guard(args[0], fix=fix)
    for package in lost:
        change = f"{package.key} from {package.kept} to {package.template} in {package.path}"
        print(f"::warning::The template sync lowers {change}", file=sys.stderr)
    # The workflow commits whenever there is a report, so one without a restored version would fail it.
    if restores:
        print(report(restores, lost, fix=fix), end="")
    return 1 if restores and not fix else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
