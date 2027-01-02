"""Tests for script/template-sync-guard, which keeps newer versions a template sync would lower."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

GUARD = Path(__file__).parents[1] / ".lib" / "version_guard.py"
RENOVATE_CONFIG = Path(__file__).parents[2] / ".github" / "renovate.json"
SHA_OLD = "a" * 40
SHA_NEW = "b" * 40


def _dry_run_task(node: str, renovate: str) -> str:
    """A mise task that brings its own tools in an inline table, as the blueprint's mise.toml writes it."""
    excludes = 'trust_policy_excludes = ["@yarnpkg/libzip@3.2.2"]'
    tools = f'node = "{node}", "npm:renovate" = {{ version = "{renovate}", {excludes} }}'
    return f"\n[tasks.renovate-dry-run]\ntools = {{ {tools} }}\n"


BASE = {
    "mise.toml": 'min_version = "2026.10.22"\n\n[tools]\npython = "3.14.9"\nuv = "0.14.0"\n'
    + _dry_run_task("24.24.0", "45.28.5"),
    "requirements_test.txt": "pytest-homeassistant==2026.11.4\n",
    "package.json": '{\n  "devDependencies": {\n    "prettier": "3.9.0",\n    "pyright": "1.1.408"\n  }\n}\n',
    ".devcontainer/devcontainer.json": (
        '{\n  "features": {\n    "ghcr.io/devcontainers-extra/features/mise:1": {\n'
        '      "version": "2026.10.22"\n    }\n  }\n}\n'
    ),
    ".github/workflows/lint.yml": (
        f"jobs:\n  a:\n    steps:\n      - uses: actions/checkout@{SHA_NEW} # v7.1.0\n"
        "      - uses: jdx/mise-action@" + SHA_NEW + " # v5.2.5\n        with:\n"
        "          # renovate: datasource=github-releases depName=jdx/mise\n"
        '          version: "2026.10.22"\n'
    ),
}

SYNCED = {
    "mise.toml": 'min_version = "2026.10.1"\n\n[tools]\npython = "3.14.9"\nuv = "0.13.7"\nfd = "10.5.0"\n'
    + _dry_run_task("24.23.0", "45.14.2"),
    "requirements_test.txt": "pytest-homeassistant==2026.11.2\n",
    "package.json": '{\n  "devDependencies": {\n    "prettier": "3.8.2",\n    "pyright": "1.1.409"\n  }\n}\n',
    ".devcontainer/devcontainer.json": (
        '{\n  "features": {\n    "ghcr.io/devcontainers-extra/features/mise:1": {\n'
        '      "version": "2026.9.30"\n    }\n  }\n}\n'
    ),
    ".github/workflows/lint.yml": (
        f"jobs:\n  a:\n    steps:\n      - uses: actions/checkout@{SHA_OLD} # v7.0.1\n"
        "      - uses: jdx/mise-action@" + SHA_NEW + " # v5.2.5\n        with:\n"
        "          # renovate: datasource=github-releases depName=jdx/mise\n"
        '          version: "2026.10.1"\n'
    ),
}


def _write(root: Path, files: dict[str, str]) -> None:
    for relative, content in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


@pytest.fixture
def synced(tmp_path: Path) -> Path:
    """A repository whose committed state is BASE and whose working tree holds the sync's SYNCED."""
    for command in (
        ["git", "init", "--quiet", "--initial-branch=main"],
        ["git", "config", "user.email", "test@example.com"],
        ["git", "config", "user.name", "Guard Test"],
    ):
        subprocess.run(command, cwd=tmp_path, check=True)
    _write(tmp_path, {**BASE, ".github/renovate.json": RENOVATE_CONFIG.read_text(encoding="utf-8")})
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "--quiet", "-m", "test: base"], cwd=tmp_path, check=True)
    _write(tmp_path, SYNCED)
    return tmp_path


def _guard(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(GUARD), "HEAD", *args], cwd=root, capture_output=True, text=True, check=False
    )


def _read(root: Path, relative: str) -> str:
    return (root / relative).read_text(encoding="utf-8")


@pytest.mark.unit
def test_restores_every_lowered_pin(synced: Path) -> None:
    """Each format gets back the repository's own, higher version; everything else stays as synced."""
    result = _guard(synced)

    assert result.returncode == 0, result.stderr
    mise = _read(synced, "mise.toml")
    # Two readers find min_version; restoring both would leave a stray quote behind.
    assert mise.startswith('min_version = "2026.10.22"\n')
    assert 'uv = "0.14.0"' in mise
    assert 'fd = "10.5.0"' in mise
    assert "==2026.11.4" in _read(synced, "requirements_test.txt")
    package = _read(synced, "package.json")
    assert '"prettier": "3.9.0"' in package
    assert '"pyright": "1.1.409"' in package
    assert '"version": "2026.10.22"' in _read(synced, ".devcontainer/devcontainer.json")
    workflow = _read(synced, ".github/workflows/lint.yml")
    assert f"actions/checkout@{SHA_NEW} # v7.1.0" in workflow
    assert 'version: "2026.10.22"' in workflow


@pytest.mark.unit
def test_reports_what_it_kept(synced: Path) -> None:
    """The Markdown report names every restored pin with both versions."""
    result = _guard(synced)

    assert "| `mise.toml` | `uv` | 0.13.7 | 0.14.0 |" in result.stdout
    assert "| `.github/workflows/lint.yml` | `actions/checkout` | v7.0.1 | v7.1.0 |" in result.stdout
    assert "pyright" not in result.stdout


@pytest.mark.unit
def test_check_mode_changes_nothing(synced: Path) -> None:
    """--check reports and fails without touching a file."""
    result = _guard(synced, "--check")

    assert result.returncode == 1
    assert "would keep" in result.stdout
    assert _read(synced, "mise.toml") == SYNCED["mise.toml"]


@pytest.mark.unit
def test_silent_when_nothing_is_lowered(synced: Path) -> None:
    """A sync that only raises versions passes without a report."""
    _write(synced, BASE)

    result = _guard(synced, "--check")

    assert result.returncode == 0
    assert result.stdout == ""


@pytest.mark.unit
def test_each_occurrence_is_compared_on_its_own(synced: Path) -> None:
    """Two jobs pinning one action at different versions keep their own; only the lowered one is restored."""
    base = f"jobs:\n  a:\n    steps:\n      - uses: actions/checkout@{SHA_OLD} # v6.0.0\n      - uses: actions/checkout@{SHA_NEW} # v7.1.0\n"
    lowered = f"jobs:\n  a:\n    steps:\n      - uses: actions/checkout@{SHA_OLD} # v6.0.0\n      - uses: actions/checkout@{SHA_OLD} # v7.0.1\n"
    _write(synced, {".github/workflows/two.yml": base})
    subprocess.run(["git", "add", "."], cwd=synced, check=True)
    subprocess.run(["git", "commit", "--quiet", "-m", "test: two jobs"], cwd=synced, check=True)
    _write(synced, {**SYNCED, ".github/workflows/two.yml": lowered})

    _guard(synced)

    workflow = _read(synced, ".github/workflows/two.yml")
    assert f"actions/checkout@{SHA_OLD} # v6.0.0" in workflow
    assert f"actions/checkout@{SHA_NEW} # v7.1.0" in workflow


@pytest.mark.unit
def test_a_release_replaces_its_pre_release(synced: Path) -> None:
    """A beta pinned here is not kept over the stable release the template moves to."""
    _write(synced, {"requirements_test.txt": "pytest-homeassistant==2026.12.0b1\n"})
    subprocess.run(["git", "commit", "--quiet", "-am", "test: beta"], cwd=synced, check=True)
    _write(synced, {**SYNCED, "requirements_test.txt": "pytest-homeassistant==2026.12.0\n"})

    _guard(synced)

    assert "==2026.12.0\n" in _read(synced, "requirements_test.txt")


@pytest.mark.unit
def test_a_renamed_package_is_neither_restored_nor_dropped(synced: Path) -> None:
    """A pin under a new package name is new, not lower, so the old name does not come back."""
    _write(synced, {"requirements_test.txt": "pytest-homeassistant-custom-component==0.13.375\n"})
    subprocess.run(["git", "commit", "--quiet", "-am", "test: old package"], cwd=synced, check=True)
    _write(synced, {**SYNCED, "requirements_test.txt": "pytest-homeassistant==2026.11.2\n"})

    _guard(synced)

    assert _read(synced, "requirements_test.txt") == "pytest-homeassistant==2026.11.2\n"


@pytest.mark.unit
def test_restores_pins_inside_inline_tables(synced: Path) -> None:
    """A task's own tools are pins too, the nested ``{ version = "…" }`` form included."""
    result = _guard(synced)

    mise = _read(synced, "mise.toml")
    assert _dry_run_task("24.24.0", "45.28.5") in mise
    assert "| `mise.toml` | `node` | 24.23.0 | 24.24.0 |" in result.stdout
    assert "| `mise.toml` | `npm:renovate` | 45.14.2 | 45.28.5 |" in result.stdout


@pytest.mark.unit
@pytest.mark.parametrize("path", ["mise.devcontainer.toml", ".config/mise/conf.d/extra.toml"])
def test_mise_pins_are_compared_within_their_table(synced: Path, path: str) -> None:
    """A tool the template adds elsewhere does not shift which pins of the same name are compared."""
    base = '[tools.node]\nversion = "24.1.0"\n\n[tools.uv]\nversion = "0.14.0"\n' + _dry_run_task("24.24.0", "45.28.5")
    _write(synced, {path: base})
    subprocess.run(["git", "add", "."], cwd=synced, check=True)
    subprocess.run(["git", "commit", "--quiet", "-m", "test: tables"], cwd=synced, check=True)
    new_table = '[tools]\nnode = "22.0.0"\n\n'
    lowered = '[tools.node]\nversion = "24.0.0"\n\n[tools.uv]\nversion = "0.14.0"\n' + _dry_run_task(
        "24.23.0", "45.28.5"
    )
    _write(synced, {path: new_table + lowered})

    _guard(synced)

    assert _read(synced, path) == new_table + base


@pytest.mark.unit
def test_a_commented_example_is_not_a_pin(synced: Path) -> None:
    """An inline table in a comment does not shift which pins are compared."""
    header = "[tasks.renovate-dry-run]\n"
    commented = SYNCED["mise.toml"].replace(header, header + '# e.g. tools = { node = "20.0.0" }\n')
    _write(synced, {"mise.toml": commented})

    _guard(synced)

    assert '\ntools = { node = "24.24.0"' in _read(synced, "mise.toml")


@pytest.mark.unit
@pytest.mark.parametrize(
    ("key", "name"),
    [("'npm:prettier'", "npm:prettier"), ('tools."npm:prettier"', "tools.npm:prettier")],
)
def test_restores_a_pin_under_a_quoted_key(synced: Path, key: str, name: str) -> None:
    """A TOML key quoted with either mark, or dotted with a quoted part, names a pin like any other."""
    _write(synced, {"mise.toml": f'{key} = "3.9.0"\n'})
    subprocess.run(["git", "commit", "--quiet", "-am", "test: quoted key"], cwd=synced, check=True)
    _write(synced, {**SYNCED, "mise.toml": f'{key} = "3.8.2"\n'})

    result = _guard(synced)

    assert _read(synced, "mise.toml") == f'{key} = "3.9.0"\n'
    assert f"| `mise.toml` | `{name}` | 3.8.2 | 3.9.0 |" in result.stdout


def _lock(js_yaml: str, prettier: str, *, extra: dict[str, dict] | None = None) -> str:
    packages = {
        "": {"name": "tools", "version": "1.0.0"},
        "node_modules/@scope/prettier": {"version": prettier, "integrity": f"sha512-{prettier}"},
        "node_modules/js-yaml": {"version": js_yaml, "integrity": f"sha512-{js_yaml}"},
        **(extra or {}),
    }
    return json.dumps({"name": "tools", "lockfileVersion": 3, "packages": packages}, indent=2) + "\n"


@pytest.fixture
def npm(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An npm that records its calls and, where the test leaves a completed lock file beside it, writes that one."""
    folder = tmp_path_factory.mktemp("npm")
    script = folder / "npm"
    script.write_text(
        f'#!/bin/sh\necho "$PWD $*" >> "{folder}/calls"\n'
        f'if [ -f "{folder}/completed" ]; then cat "{folder}/completed" > package-lock.json; fi\necho "up to date"\n',
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    return folder


def _sync_lock(root: Path, base: str, lowered: str, path: str = "package-lock.json") -> None:
    """Commit a lock file on top of what the sync would change, then lower it."""
    _write(root, {**BASE, path: base})
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "--quiet", "-m", "test: lock file"], cwd=root, check=True)
    _write(root, {path: lowered})


@pytest.mark.unit
@pytest.mark.parametrize("path", ["package-lock.json", "docs/user/package-lock.json"])
def test_restores_a_lowered_package_in_the_lock_file(synced: Path, npm: Path, path: str) -> None:
    """A security update of a package no package.json names stays, with its checksum; a raised one stays as synced."""
    _sync_lock(synced, _lock("4.3.3", "3.9.0"), _lock("4.3.2", "3.10.0"), path)

    result = _guard(synced)

    assert result.returncode == 0, result.stderr
    assert _read(synced, path) == _lock("4.3.3", "3.10.0")
    assert f"| `{path}` | `js-yaml` | 4.3.2 | 4.3.3 |" in result.stdout
    assert "prettier" not in result.stdout
    assert "up to date" not in result.stdout
    calls = _read(npm, "calls")
    assert calls.startswith(f"{(synced / path).parent.resolve()} install --package-lock-only --ignore-scripts")


@pytest.mark.unit
def test_a_package_npm_takes_back_is_not_reported(synced: Path, npm: Path) -> None:
    """Where the template's dependencies need the lower version, npm wins and the report does not claim otherwise."""
    _sync_lock(synced, _lock("4.3.3", "3.9.0"), _lock("4.3.2", "3.8.0"))
    (npm / "completed").write_text(_lock("4.3.2", "3.9.0"), encoding="utf-8")

    result = _guard(synced)

    kept, _, lost = result.stdout.partition("npm could not keep these")
    assert "js-yaml" not in kept
    assert "| `package-lock.json` | `@scope/prettier` | 3.8.0 | 3.9.0 |" in kept
    assert "| `package-lock.json` | `js-yaml` | 4.3.2 | 4.3.3 |" in lost


@pytest.mark.unit
def test_nothing_kept_leaves_no_report_but_a_warning(synced: Path, npm: Path) -> None:
    """The workflow commits whenever there is a report, so there must be none without a change to commit."""
    lowered = _lock("4.3.2", "3.9.0")
    _sync_lock(synced, _lock("4.3.3", "3.9.0"), lowered)
    (npm / "completed").write_text(lowered.replace("  ", " "), encoding="utf-8")

    result = _guard(synced)

    assert result.returncode == 0
    assert result.stdout == ""
    assert "::warning::The template sync lowers js-yaml from 4.3.3 to 4.3.2" in result.stderr
    assert _read(synced, "package-lock.json") == lowered


@pytest.mark.unit
def test_a_failing_npm_does_not_lose_the_other_pins(synced: Path, npm: Path) -> None:
    """The lock file stays as synced, and what was restored elsewhere is still reported."""
    lowered = _lock("4.3.2", "3.9.0")
    _sync_lock(synced, _lock("4.3.3", "3.9.0"), lowered)
    _write(synced, {"mise.toml": SYNCED["mise.toml"]})
    (npm / "npm").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")

    result = _guard(synced)

    assert result.returncode == 0, result.stderr
    assert "| `mise.toml` | `uv` | 0.13.7 | 0.14.0 |" in result.stdout
    assert "::warning::npm could not complete package-lock.json" in result.stderr
    assert _read(synced, "package-lock.json") == lowered


@pytest.mark.unit
def test_a_restored_package_json_needs_npm_to_succeed(synced: Path, npm: Path) -> None:
    """Committing the restored pin with a lock file that does not match it would break npm ci."""
    lock = _lock("4.3.3", "3.9.0")
    _sync_lock(synced, lock, lock)
    _write(synced, {"package.json": SYNCED["package.json"]})
    (npm / "npm").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")

    result = _guard(synced)

    assert result.returncode != 0
    assert result.stdout == ""


@pytest.mark.unit
def test_npm_completes_a_lock_file_the_sync_adds(synced: Path, npm: Path) -> None:
    """A pin restored in package.json has to match a lock file this repository did not have before."""
    _write(synced, {"package-lock.json": _lock("4.3.3", "3.8.2")})
    subprocess.run(["git", "add", "package-lock.json"], cwd=synced, check=True)

    _guard(synced)

    assert (npm / "calls").is_file()


@pytest.mark.unit
@pytest.mark.parametrize(
    ("template", "own", "restored"),
    [
        ("1.0.0-next.3", "1.0.0-next.5", True),
        ("1.0.0-next.9", "1.0.0-next.10", True),
        ("1.0.0-next.1", "1.0.0", True),
        ("1.0.0", "1.0.0-next.5", False),
        ("1.0.0-alpha.beta", "1.0.0-alpha.1", False),
        ("1.0.0+build.1", "1.0.0+build.2", False),
    ],
)
def test_lock_file_versions_follow_semver(synced: Path, npm: Path, template: str, own: str, restored: bool) -> None:
    """A lock file holds pre-releases under any name, which SemVer orders."""
    _sync_lock(synced, _lock(own, "3.9.0"), _lock(template, "3.9.0"))

    _guard(synced)

    assert _read(synced, "package-lock.json") == _lock(own if restored else template, "3.9.0")


@pytest.mark.unit
def test_npm_completes_the_lock_file_after_a_restored_pin(synced: Path, npm: Path) -> None:
    """A pin restored in package.json alone still needs a lock file that matches it."""
    lock = _lock("4.3.3", "3.9.0")
    _sync_lock(synced, lock, lock)
    _write(synced, {"package.json": SYNCED["package.json"]})

    _guard(synced)

    assert (npm / "calls").is_file()


@pytest.mark.unit
def test_an_alias_or_a_new_path_is_not_a_lowered_package(synced: Path, npm: Path) -> None:
    """Another package under the same path, and a nested copy the template adds, have nothing to be compared with."""
    alias = "node_modules/alias"
    base = _lock("4.3.3", "3.9.0", extra={alias: {"name": "one", "version": "9.0.0"}})
    nested = "node_modules/@scope/prettier/node_modules/js-yaml"
    lowered = _lock("4.3.3", "3.9.0", extra={alias: {"name": "two", "version": "1.0.0"}, nested: {"version": "3.0.0"}})
    _sync_lock(synced, base, lowered)

    result = _guard(synced)

    assert result.stdout == ""
    assert _read(synced, "package-lock.json") == lowered
    assert not (npm / "calls").exists()


@pytest.mark.unit
def test_check_mode_reports_the_lock_file_without_npm(synced: Path, npm: Path) -> None:
    """--check names the lowered package and leaves the file alone."""
    lowered = _lock("4.3.2", "3.9.0")
    _sync_lock(synced, _lock("4.3.3", "3.9.0"), lowered)

    result = _guard(synced, "--check")

    assert result.returncode == 1
    assert "| `package-lock.json` | `js-yaml` | 4.3.2 | 4.3.3 |" in result.stdout
    assert _read(synced, "package-lock.json") == lowered
    assert not (npm / "calls").exists()
