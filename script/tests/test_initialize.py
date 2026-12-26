"""Guard the files that initialize.sh must not rewrite, and the files that must not name the domain at all.

initialize.sh replaces the blueprint's names in every file. A file that template sync keeps shipping and that names
the blueprint on purpose would be rewritten, then reverted by the next sync pull request. A synced file that names the
domain only survives by leaving the sync, and then never receives an upstream change again.
"""

import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import textwrap

import pytest

REPO_ROOT = Path(__file__).parents[2]
INITIALIZE = REPO_ROOT / "initialize.sh"
PRUNE_BLUEPRINT = REPO_ROOT / "script" / "prune-blueprint"
BUILT_ON_TOPIC = "built-on-ha-integration-blueprint"
SUBSTITUTED_IDENTIFIERS = re.compile(r"ha_integration_domain|IntegrationBlueprint")
BLUEPRINT_NAMES = re.compile(
    SUBSTITUTED_IDENTIFIERS.pattern
    + r"|Integration [Bb]lueprint|ha-integration-blueprint|hacs\.integration_blueprint|jpawlowski|Julian Pawlowski"
)

# Owned by the integration after initialization, so they may carry its domain; each must stay out of template sync.
DOMAIN_OWNED = (
    "AGENTS.md",
    "DEPENDENCIES.md",
    "README.md",
    "README.template.md",
    "config/",
    "custom_components/",
    "docs/",
    "hacs.json",
    "pyproject.toml",
    "requirements.txt",
    "tests/",
)

# Synced files that name the placeholder itself, to detect or explain it. Kept apart from exclude_paths on purpose:
# exempting a file from rewriting must not also exempt it from this guard.
PLACEHOLDER_REFERENCES = (
    ".agents/README.md",
    ".devcontainer/post-attach.sh",
    ".templatesyncignore",
    "script/.lib/skills_check.py",
)

# Initialised repositories have no initialize.sh; skip rather than fail if template sync reinstates this file.
pytestmark = pytest.mark.skipif(not INITIALIZE.exists(), reason="initialize.sh only exists before initialization")


def _array(name: str, script: Path = INITIALIZE) -> list[str]:
    """Return the quoted entries of a bash array declared as `[local ]<name>=( ... )`."""
    body = re.search(
        rf"^\s*(?:local )?{name}=\((.*?)\n\s*\)", script.read_text(encoding="utf-8"), re.DOTALL | re.MULTILINE
    )
    assert body, f"{name} not found in {script.name}"
    return re.findall(r'^\s*"([^"]+)"', body.group(1), re.MULTILINE)


def _under(path: str, prefixes: tuple[str, ...] | list[str]) -> bool:
    """Whether path is one of prefixes or lies beneath one of them."""
    return any(path == prefix.rstrip("/") or path.startswith(prefix.rstrip("/") + "/") for prefix in prefixes)


def _files_naming(pattern: re.Pattern[str]) -> list[str]:
    """Tracked files whose content matches pattern."""
    return [
        path
        for path in _tracked_files()
        if (REPO_ROOT / path).is_file() and pattern.search((REPO_ROOT / path).read_text("utf-8", "ignore"))
    ]


def _rewritten(paths: list[str]) -> list[str]:
    """Return the paths whose content initialize.sh replaces."""
    names = {INITIALIZE.name, *_array("exclude_files")}
    excluded = {path.removeprefix("./") for path in _array("exclude_paths")}
    return [path for path in paths if path not in excluded and Path(path).name not in names]


def _files_naming_the_topic() -> list[str]:
    """Tracked files naming the built-on topic that initialisation keeps."""
    pruned = _array("PRUNE_PATHS", PRUNE_BLUEPRINT)
    named = _files_naming(re.compile(BUILT_ON_TOPIC))
    return [path for path in named if path != INITIALIZE.name and not _under(path, pruned)]


def _tracked_files() -> list[str]:
    """Tracked regular files, leaving out symlinks and anything beneath a symlinked directory."""
    listing = subprocess.run(
        ["git", "ls-files", "-s", "-z"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    entries = [entry.split("\t", 1) for entry in listing.split("\0") if entry]
    symlinks = {path for meta, path in entries if meta.startswith("120000")}
    return [
        path
        for meta, path in entries
        if not meta.startswith("120000") and not any(path.startswith(link + "/") for link in symlinks)
    ]


def _template_sync_ignored(tmp_path: Path, paths: list[str]) -> set[str]:
    """Return the paths .templatesyncignore keeps out of the sync, matching only from the repository root."""
    patterns = []
    for raw in (REPO_ROOT / ".templatesyncignore").read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", "!")):
            continue
        patterns.append(line if "/" in line.rstrip("/") else "/" + line)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".gitignore").write_text("\n".join(patterns) + "\n", encoding="utf-8")
    result = subprocess.run(
        ["git", "check-ignore", "--no-index", "--stdin", "-z"],
        cwd=tmp_path,
        input="\0".join(paths),
        capture_output=True,
        text=True,
        check=False,
    )
    return {path for path in result.stdout.split("\0") if path}


@pytest.mark.unit
def test_synced_files_naming_the_blueprint_are_excluded_from_rewriting(tmp_path: Path) -> None:
    """Every synced file that contains a blueprint name needs an exclusion in initialize.sh."""
    candidates = _files_naming(BLUEPRINT_NAMES)
    ignored = _template_sync_ignored(tmp_path, candidates)

    unprotected = sorted(path for path in _rewritten(candidates) if path not in ignored)

    assert not unprotected, (
        "Template sync ships these files, they name the blueprint, and initialize.sh would rewrite them. "
        f"Add them to exclude_paths in initialize.sh or to .templatesyncignore: {unprotected}"
    )


@pytest.mark.unit
def test_only_domain_owned_files_name_the_domain() -> None:
    """A file template sync ships must find the domain at runtime instead of naming it."""
    blueprint_only = [INITIALIZE.name, *_array("PRUNE_PATHS", PRUNE_BLUEPRINT)]
    offenders = sorted(
        path
        for path in _files_naming(SUBSTITUTED_IDENTIFIERS)
        if not _under(path, DOMAIN_OWNED) and path not in PLACEHOLDER_REFERENCES and not _under(path, blueprint_only)
    )

    assert not offenders, (
        "Make these domain-agnostic (glob custom_components/*, or source script/.lib/integration.sh); only a file the "
        f"integration owns outright belongs in DOMAIN_OWNED: {offenders}"
    )


@pytest.mark.unit
def test_excluded_paths_exist() -> None:
    """A stale exclusion silently stops protecting anything."""
    missing = [path for path in _array("exclude_paths") if not (REPO_ROOT / path).is_file()]

    assert not missing, f"exclude_paths in initialize.sh points at files that do not exist: {missing}"


@pytest.mark.unit
def test_the_built_on_topic_is_never_renamed() -> None:
    """The topic contains the blueprint's repository name, which initialisation would replace with the integration's."""
    renamed = _rewritten(_files_naming_the_topic())

    assert not renamed, f"Add these to exclude_paths in initialize.sh: {renamed}"


@pytest.mark.unit
def test_the_built_on_topic_and_its_link_survive_the_replacements(tmp_path: Path) -> None:
    """The replacements initialisation runs leave the topic and the search link pointing at the blueprint."""
    named = _files_naming_the_topic()
    for path in named:
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO_ROOT / path, tmp_path / path)
    control = tmp_path / "control.md"
    control.write_text("jpawlowski/ha-integration-blueprint ha-integration-blueprint\n", encoding="utf-8")

    result = _initialize_function(
        tmp_path,
        "2026.11.0",
        "eval",
        "DRY_RUN=false; replace_in_files 'jpawlowski/ha-integration-blueprint' 'someone/ha-mine' repo; "
        "replace_in_files 'ha-integration-blueprint' 'ha-mine' name",
    )

    assert result.returncode == 0, result.stderr
    assert control.read_text(encoding="utf-8") == "someone/ha-mine ha-mine\n"
    for path in named:
        assert (tmp_path / path).read_text(encoding="utf-8") == (REPO_ROOT / path).read_text(encoding="utf-8"), path
    setup_doc = (tmp_path / "docs/development/REPOSITORY_SETUP.md").read_text(encoding="utf-8")
    assert f"https://github.com/topics/{BUILT_ON_TOPIC})" in setup_doc


def _initialize_function(
    tmp_path: Path, minimum: str, *command: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Call a function from initialize.sh, without its main, in a directory with the schema and a hacs.json."""
    (tmp_path / "schemas" / "json").mkdir(parents=True, exist_ok=True)
    shutil.copy(REPO_ROOT / "schemas" / "json" / "manifest_schema.json", tmp_path / "schemas" / "json")
    (tmp_path / "hacs.json").write_text(json.dumps({"homeassistant": minimum}), encoding="utf-8")
    return subprocess.run(
        [
            "bash",
            "-c",
            'command=("$@"); set --; source <(sed "\\$d" "$0") && "${command[@]}"',
            str(INITIALIZE),
            *command,
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def _without_environment(tmp_path: Path) -> dict[str, str]:
    """Return an environment in which neither a virtual environment nor the Node.js tools can be found."""
    (tmp_path / "script" / ".lib").mkdir(parents=True)
    shutil.copy(REPO_ROOT / "script" / ".lib" / "output.sh", tmp_path / "script" / ".lib")
    hidden = {"VIRTUAL_ENV", "REMOTE_CONTAINERS", "CODESPACES", "GITHUB_ACTIONS"}
    return {**{k: v for k, v in os.environ.items() if k not in hidden}, "HOME": str(tmp_path)}


@pytest.mark.unit
def test_formatting_is_only_announced_in_a_dry_run(tmp_path: Path) -> None:
    """A dry run reports the formatting step and leaves the files alone."""
    unformatted = tmp_path / "custom_components" / "x" / "a.py"
    unformatted.parent.mkdir(parents=True)
    unformatted.write_text("x=1\n", encoding="utf-8")

    result = _initialize_function(tmp_path, "2026.10.0", "eval", "DRY_RUN=true; format_after_rename")

    assert result.returncode == 0
    assert "Would reformat" in result.stderr
    assert unformatted.read_text(encoding="utf-8") == "x=1\n"


@pytest.mark.unit
def test_formatting_is_skipped_with_one_note_before_bootstrap(tmp_path: Path) -> None:
    """Without the development environment the step says what to run later instead of failing twice."""
    env = _without_environment(tmp_path)

    result = _initialize_function(
        tmp_path, "2026.10.0", "eval", 'format_after_rename; echo "summary=$format_summary"', env=env
    )

    assert result.returncode == 0
    assert result.stderr.count("script/setup/bootstrap") == 1
    assert "summary=skipped" in result.stdout


@pytest.mark.unit
@pytest.mark.parametrize(("minimum", "supported"), [("2026.10.0", False), ("2026.11.0", True), ("2027.1.0", True)])
def test_categories_need_home_assistant_2026_11(tmp_path: Path, minimum: str, *, supported: bool) -> None:
    """Hassfest before 2026.11 rejects the key, so initialize.sh only offers it from that minimum."""
    assert (_initialize_function(tmp_path, minimum, "categories_supported").returncode == 0) is supported


@pytest.mark.unit
@pytest.mark.parametrize(
    ("given", "problem"),
    [
        ("energy, energy.ev_charging", "implied by its subcategory"),
        ("energy.not_a_category", "Unknown category"),
        ("energy climate sensors lighting", "Pick 1 to 3"),
        ("energy energy", "listed twice"),
    ],
)
def test_invalid_categories_are_rejected(tmp_path: Path, given: str, problem: str) -> None:
    """The rules hassfest and the HACS action apply are caught before the manifest is written."""
    result = _initialize_function(tmp_path, "2026.11.0", "category_tool", "check", given)

    assert result.returncode == 1
    assert problem in result.stdout


@pytest.mark.unit
@pytest.mark.parametrize(
    ("title", "namespace"),
    [
        ("The Tibber Integration for Prices", "TibberPrices"),
        ("Tibber-Integration", "Tibber"),
        ("smart_home (beta)", "SmartHomeBeta"),
        ("Bob's Energy", "BobsEnergy"),
        ("Bob’s Energy", "BobsEnergy"),
        ("The Integration", "MyIntegration"),
    ],
)
def test_the_namespace_suggestion_drops_filler_words(tmp_path: Path, title: str, namespace: str) -> None:
    """Filler words go whatever their case or punctuation, also on a Mac, whose sed has no word boundaries."""
    result = _initialize_function(tmp_path, "2026.11.0", "generate_namespace_from_title", title)

    assert result.stdout == namespace


@pytest.mark.unit
def test_categories_are_written_in_hassfest_key_order(tmp_path: Path) -> None:
    """Commas or spaces both work, the primary category stays first, and the manifest keys stay sorted."""
    checked = _initialize_function(tmp_path, "2026.11.0", "category_tool", "check", "energy.ev_charging, climate")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"domain": "x", "name": "X", "version": "0.1.0", "codeowners": []}), "utf-8")

    _initialize_function(tmp_path, "2026.11.0", "category_tool", "write", str(manifest), *checked.stdout.split())

    assert checked.stdout.strip() == "energy.ev_charging climate"
    assert list(json.loads(manifest.read_text("utf-8"))) == ["domain", "name", "categories", "codeowners", "version"]
    assert json.loads(manifest.read_text("utf-8"))["categories"] == ["energy.ev_charging", "climate"]


@pytest.mark.unit
def test_writing_no_categories_removes_the_template_placeholder(tmp_path: Path) -> None:
    """Skipping the question must not leave the blueprint's placeholder category in a real integration."""
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"domain": "x", "name": "X", "categories": ["diy_makers.boards_hardware"]}), "utf-8")

    _initialize_function(tmp_path, "2026.11.0", "category_tool", "write", str(manifest))

    assert "categories" not in json.loads(manifest.read_text("utf-8"))


@pytest.mark.parametrize("title", ["Prices & Planning", r"Back\slash", "Pipe | Title", "Dots.*[x]"])
def test_a_title_is_replaced_literally(tmp_path: Path, title: str) -> None:
    """Characters sed treats specially in a replacement reach the files unchanged."""
    target = tmp_path / "README.md"
    target.write_text("# Integration Blueprint\n", encoding="utf-8")
    result = _initialize_function(
        tmp_path,
        "2026.11.0",
        "eval",
        f"DRY_RUN=false; replace_in_files 'Integration Blueprint' {shlex.quote(title)} title",
    )
    assert result.returncode == 0, result.stderr
    assert target.read_text(encoding="utf-8") == f"# {title}\n"


def test_the_seals_keep_pointing_at_the_template(tmp_path: Path) -> None:
    """The seals survive the replacements and still name the upstream repository, not the integration's own."""
    template = (REPO_ROOT / "README.template.md").read_text(encoding="utf-8")
    target = tmp_path / "README.md"
    target.write_text(template, encoding="utf-8")
    result = _initialize_function(
        tmp_path,
        "2026.11.0",
        "eval",
        "DRY_RUN=false; replace_in_files 'jpawlowski/ha-integration-blueprint' 'someone/ha-mine' repo; "
        "replace_in_files 'Integration Blueprint' 'Mine' title; rewrite_blueprint_origin",
    )
    assert result.returncode == 0, result.stderr
    text = target.read_text(encoding="utf-8")
    seals = text.split("<!-- blueprint-origin:start -->")[1].split("<!-- blueprint-origin:end -->")[0]
    page = (REPO_ROOT / "docs" / "blueprint" / "BUILT_ON.md").read_text(encoding="utf-8")
    assert 'alt="Built to last, HA Blueprint"' in seals
    assert '"docs/blueprint/' not in seals
    for name, heading in (("built-to-last", "Built to last"), ("cared-for", "Cared for")):
        assert f"jpawlowski/ha-integration-blueprint/blob/main/docs/blueprint/BUILT_ON.md#{name}" in seals
        assert f"\n## {heading}\n" in page
        for theme in ("light", "dark"):
            asset = f"{name}-{theme}.svg"
            assert (
                f'"https://raw.githubusercontent.com/jpawlowski/ha-integration-blueprint/main/docs/blueprint/assets/{asset}"'
                in seals
            )
            assert (REPO_ROOT / "docs" / "blueprint" / "assets" / asset).is_file()
    assert "someone/ha-mine/actions/workflows/lint.yml" in text


@pytest.mark.parametrize("own", ["", "Support: example\n", "Support: example"])
def test_the_release_notes_footer_gets_the_seals_once(tmp_path: Path, own: str) -> None:
    """The seals follow whatever the footer already says, and a second run adds nothing."""
    footer = tmp_path / ".github" / "release-notes" / "footer.md"
    if own:
        footer.parent.mkdir(parents=True)
        footer.write_text(own, encoding="utf-8")
    result = _initialize_function(
        tmp_path, "2026.11.0", "eval", "DRY_RUN=false; add_release_notes_seals; add_release_notes_seals"
    )
    assert result.returncode == 0, result.stderr
    text = footer.read_text(encoding="utf-8")
    assert text.startswith(own.rstrip("\n") + "\n\n<a " if own else "<a ")
    for name in ("built-to-last", "cared-for"):
        assert text.count(f"BUILT_ON.md#{name}") == 1
        for theme in ("light", "dark"):
            asset = f"{name}-{theme}.svg"
            assert text.count(f"/docs/blueprint/assets/{asset}") == 1
            assert (REPO_ROOT / "docs" / "blueprint" / "assets" / asset).is_file()


def test_the_manual_step_offers_what_initialize_would_have_written(tmp_path: Path) -> None:
    """An existing integration copies the seals by hand, so the snippets must not drift from initialize.sh."""
    target = tmp_path / "README.md"
    target.write_text((REPO_ROOT / "README.template.md").read_text(encoding="utf-8"), encoding="utf-8")
    result = _initialize_function(
        tmp_path, "2026.11.0", "eval", "DRY_RUN=false; rewrite_blueprint_origin; add_release_notes_seals"
    )
    assert result.returncode == 0, result.stderr
    steps = REPO_ROOT / ".agents" / "skills" / "blueprint-update" / "references" / "manual-steps.md"
    step = steps.read_text(encoding="utf-8").split("## `readme-seals`")[1].split("\n## ")[0]
    readme_snippet, footer_snippet = (
        textwrap.dedent(block) for block in re.findall(r"```html\n(.*?)\n *```", step, re.DOTALL)
    )
    assert readme_snippet in target.read_text(encoding="utf-8")
    assert footer_snippet + "\n" == (tmp_path / ".github" / "release-notes" / "footer.md").read_text(encoding="utf-8")


@pytest.mark.parametrize(("declined", "skipped"), [("false", None), ("true", ["readme-seals"])])
def test_a_declined_offer_of_the_seals_is_not_repeated(
    tmp_path: Path, declined: str, skipped: list[str] | None
) -> None:
    """Only a "no" somebody gave marks the manual step as skipped."""
    result = _initialize_function(
        tmp_path, "2026.11.0", "eval", f"DRY_RUN=false; SEALS_DECLINED={declined}; record_identity d t p o r a"
    )
    assert result.returncode == 0, result.stderr
    state = json.loads((tmp_path / ".agents" / "blueprint-update.json").read_text(encoding="utf-8"))
    assert state["identity"]["domain"] == "d"
    assert state.get("skipped") == skipped


def test_declined_seals_leave_no_trace_in_the_readme(tmp_path: Path) -> None:
    """Without the seals the header the Marketplace leaves out is followed by the features, one blank line between."""
    target = tmp_path / "README.md"
    target.write_text((REPO_ROOT / "README.template.md").read_text(encoding="utf-8"), encoding="utf-8")
    result = _initialize_function(tmp_path, "2026.11.0", "eval", "DRY_RUN=false; remove_blueprint_origin")
    assert result.returncode == 0, result.stderr
    text = target.read_text(encoding="utf-8")
    assert text.startswith("<!-- ha-marketplace:exclude-start -->\n\n# Integration Blueprint\n")
    assert "<!-- ha-marketplace:exclude-end -->\n\n## ✨ Features\n" in text
    assert "blueprint-origin" not in text and "BUILT_ON" not in text


def test_a_marker_block_without_its_end_marker_is_left_alone(tmp_path: Path) -> None:
    """A start marker without its end would swallow the rest of the file, so nothing is rewritten."""
    original = "# Title\n<!-- blueprint-origin:start -->\nkeep me\n"
    target = tmp_path / "README.md"
    target.write_text(original, encoding="utf-8")
    result = _initialize_function(
        tmp_path, "2026.11.0", "eval", "DRY_RUN=false; rewrite_blueprint_origin; remove_blueprint_origin"
    )
    assert result.returncode == 0, result.stderr
    assert target.read_text(encoding="utf-8") == original


def test_the_repository_role_block_is_rewritten_between_its_markers(tmp_path: Path) -> None:
    """The shared helper replaces the block in AGENTS.md and leaves the text around it intact."""
    target = tmp_path / "AGENTS.md"
    target.write_text("before\n<!-- repo-role:start -->\nold\n<!-- repo-role:end -->\nafter\n", encoding="utf-8")
    result = _initialize_function(tmp_path, "2026.11.0", "eval", "DRY_RUN=false; rewrite_repo_role")
    assert result.returncode == 0, result.stderr
    text = target.read_text(encoding="utf-8")
    assert text.startswith("before\n<!-- repo-role:start -->") and text.endswith("<!-- repo-role:end -->\nafter\n")
    assert "old" not in text


HACS_DATA = json.dumps(
    [
        {"domain": "tibber_prices", "full_name": "jpawlowski/hass.tibber_prices"},
        {"domain": "other_thing", "full_name": "someone/other"},
        {"domain": "nameless"},
    ]
)


def _domain_check(tmp_path: Path, domain: str, repo: str) -> subprocess.CompletedProcess[str]:
    """Run check_domain_availability with curl answering only the HACS data request."""
    data = tmp_path / "hacs.data.json"
    data.write_text(HACS_DATA, encoding="utf-8")
    stub = f'curl() {{ case "$*" in *data-v2.hacs.xyz*) cat {shlex.quote(str(data))} ;; *) return 22 ;; esac; }}'
    return _initialize_function(
        tmp_path, "2026.11.0", "eval", f"{stub}; check_domain_availability {shlex.quote(domain)} {shlex.quote(repo)}"
    )


def test_the_hacs_entry_of_the_repository_itself_is_no_conflict(tmp_path: Path) -> None:
    """An import keeps its domain, which HACS already lists for the same repository."""
    result = _domain_check(tmp_path, "tibber_prices", "JPawlowski/hass.tibber_prices")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Listed in HACS for this repository" in result.stdout + result.stderr


def test_the_hacs_entry_of_another_repository_is_a_conflict(tmp_path: Path) -> None:
    """The same domain under another repository still stops the run."""
    result = _domain_check(tmp_path, "tibber_prices", "someone/fork")
    assert result.returncode != 0
    assert "jpawlowski/hass.tibber_prices" in result.stdout + result.stderr


def test_a_hacs_entry_without_a_repository_is_a_conflict(tmp_path: Path) -> None:
    """An entry that names no repository cannot be the importing one, so the domain is still taken."""
    result = _domain_check(tmp_path, "nameless", "someone/fork")
    assert result.returncode != 0
    assert "(no repository named)" in result.stdout + result.stderr


@pytest.mark.unit
@pytest.mark.parametrize(
    ("namespace", "valid"),
    [("SampleDevice", True), ("Contest", True), ("TestInit", False), ("Testo", False), ("Test", False)],
)
def test_a_namespace_pytest_would_collect_is_rejected(tmp_path: Path, namespace: str, *, valid: bool) -> None:
    """Pytest collects every class named Test*, so a prefix starting with Test breaks the integration's test run."""
    result = _initialize_function(tmp_path, "2026.10.0", "validate_namespace", namespace)

    assert (result.returncode == 0) is valid, result.stdout + result.stderr
    assert ("must not start with 'Test'" in result.stdout + result.stderr) is not valid


@pytest.mark.unit
def test_native_windows_is_refused_before_anything_changes(tmp_path: Path, system_path: str) -> None:
    """The script rewrites the whole repository, which a native Windows checkout could not use afterwards."""
    (tmp_path / "uname").write_text("#!/usr/bin/env bash\necho MINGW64_NT-10.0-26100\n", encoding="utf-8")
    (tmp_path / "uname").chmod(0o755)
    shutil.copy(INITIALIZE, tmp_path / "initialize.sh")
    bash = shutil.which("bash")
    assert bash is not None

    result = subprocess.run(
        [bash, "initialize.sh", "--dry-run"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env={"PATH": f"{tmp_path}:{system_path}", "HOME": str(tmp_path)},
        check=False,
        timeout=30,
    )

    assert result.returncode == 1
    assert "natively on Windows" in result.stderr
    assert sorted(path.name for path in tmp_path.iterdir()) == ["initialize.sh", "uname"]
