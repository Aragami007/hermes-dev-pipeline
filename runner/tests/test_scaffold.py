"""Tests for /bootstrap-repo scaffolder, architecture renderer, and Phase 5 packaging."""

from __future__ import annotations

import json
import plistlib
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
SCAFFOLD_SCRIPT = REPO_ROOT / "skills" / "bootstrap-repo" / "scripts" / "scaffold.py"
SCRIPTS_DIR = SCAFFOLD_SCRIPT.parent

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from scaffold import scaffold_repo  # noqa: E402

SAMPLE_PAYLOAD = {
    "purpose": "A tiny Python service for testing /bootstrap-repo.",
    "module_map": [
        {"path": "src/demo/", "description": "Core domain logic"},
        {"path": "tests/", "description": "Pytest unit and integration suite"},
    ],
    "gates": {
        "auto_fix": ["uv run ruff format .", "uv run ruff check --fix ."],
        "test": "uv run pytest",
        "lint": "uv run ruff check .",
        "format_check": "uv run ruff format --check .",
    },
}


def test_scaffold_cli_renders_all_files_and_registers_repo(tmp_path: Path) -> None:
    target = tmp_path / "demo-project"
    config_dir = tmp_path / "xdg-config" / "hermes-runner"

    proc = subprocess.run(
        [
            sys.executable,
            str(SCAFFOLD_SCRIPT),
            "--target",
            str(target),
            "--repo",
            "acme/demo-project",
            "--no-github",
            "--config-dir",
            str(config_dir),
            "--json",
            json.dumps(SAMPLE_PAYLOAD),
        ],
        check=True,
        capture_output=True,
        text=True,
        shell=False,
    )
    result = json.loads(proc.stdout)
    assert result["repo_slug"] == "acme/demo-project"
    assert not (target / "CLAUDE.md").exists()
    assert (target / ".git").is_dir()

    expected_files = [
        "AGENTS.md",
        "STATE.md",
        ".hermes/repo.yaml",
        ".hermes/PROMPT.md",
        ".github/ISSUE_TEMPLATE/agent-ticket.md",
        "docs/adr/0001-architecture.md",
        "docs/architecture.svg",
        "README.md",
        ".gitignore",
    ]
    for rel in expected_files:
        path = target / rel
        assert path.is_file(), f"Missing rendered file: {rel}"
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"\{\{[a-z0-9_]+\}\}", text), f"Unreplaced placeholder in {rel}"

    # Verify .hermes/repo.yaml parses cleanly and preserves free-first / adapter schema.
    repo_cfg = yaml.safe_load((target / ".hermes" / "repo.yaml").read_text(encoding="utf-8"))
    assert repo_cfg["repo"] == "acme/demo-project"
    assert repo_cfg["default_branch"] == "main"
    assert repo_cfg["worker"]["engine"] == "hermes"
    assert repo_cfg["quota"]["approval_mode"] == "whatsapp-plan"
    assert repo_cfg["quota"]["providers"]["openrouter"]["max_free_requests_per_day"] == 1000
    assert repo_cfg["gates"]["auto_fix"] == SAMPLE_PAYLOAD["gates"]["auto_fix"]
    assert repo_cfg["gates"]["test"] == "uv run pytest"
    assert set(repo_cfg["models"]["tiers"].keys()) == {"fast", "standard", "heavy"}

    # Verify AGENTS.md includes all 7 GitHub labels.
    agents_md = (target / "AGENTS.md").read_text(encoding="utf-8")
    for label in (
        "ready-for-agent",
        "in-progress",
        "standard-risk",
        "high-risk",
        "awaiting-human",
        "needs-human",
        "blocked",
    ):
        assert label in agents_md

    # Verify .hermes/PROMPT.md includes key headless invariants.
    prompt_md = (target / ".hermes" / "PROMPT.md").read_text(encoding="utf-8")
    assert "---PR_SUMMARY---" in prompt_md
    assert "---DECISION_NEEDED---" in prompt_md
    assert ">50 KB" in prompt_md
    assert "tdd" in prompt_md
    assert "ponytail" in prompt_md

    # Verify SVG is well-formed XML and README embeds it + Mermaid fallback.
    svg_root = ET.fromstring((target / "docs" / "architecture.svg").read_text(encoding="utf-8"))
    assert svg_root.tag.endswith("svg")
    readme = (target / "README.md").read_text(encoding="utf-8")
    assert "![Architecture](docs/architecture.svg)" in readme
    assert "```mermaid" in readme

    # Verify repos.yaml registration and idempotency.
    repos_yaml = yaml.safe_load((config_dir / "repos.yaml").read_text(encoding="utf-8"))
    assert repos_yaml["max_workers"] == 2
    assert len(repos_yaml["repos"]) == 1
    assert repos_yaml["repos"][0]["approval_mode"] == "whatsapp-plan"

    scaffold_repo(
        SAMPLE_PAYLOAD,
        target,
        repo_slug="acme/demo-project",
        no_github=True,
        config_dir=config_dir,
    )
    repos_yaml_again = yaml.safe_load((config_dir / "repos.yaml").read_text(encoding="utf-8"))
    assert len(repos_yaml_again["repos"]) == 1


def test_scaffold_with_claude_pointer_and_editorial_diagram(tmp_path: Path) -> None:
    target = tmp_path / "editorial-proj"
    result = scaffold_repo(
        SAMPLE_PAYLOAD,
        target,
        repo_slug="acme/editorial-proj",
        with_claude_pointer=True,
        no_github=True,
        editorial_diagram=True,
        no_register=True,
    )

    claude_md = target / "CLAUDE.md"
    assert claude_md.is_file()
    assert "AGENTS.md" in claude_md.read_text(encoding="utf-8")

    assert not (target / "docs" / "architecture.svg").exists()
    digest = result["editorial_digest"]
    for key in ("TITLE:", "ZONES:", "NODES:", "EDGES:", "FOCAL:", "OUT_PATH:"):
        assert key in digest


def test_scaffold_empty_auto_fix_produces_valid_yaml(tmp_path: Path) -> None:
    payload = {
        "purpose": "Minimal project with no auto_fix.",
        "module_map": "- `src/` — Core module",
        "gates": {
            "auto_fix": [],
            "test": "pytest",
            "lint": "ruff check .",
            "format_check": "ruff format --check .",
        },
    }
    target = tmp_path / "no-autofix"
    scaffold_repo(payload, target, no_github=True, no_register=True)
    repo_cfg = yaml.safe_load((target / ".hermes" / "repo.yaml").read_text(encoding="utf-8"))
    assert repo_cfg["gates"]["auto_fix"] == []


def test_scaffold_rejects_missing_required_fields(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Missing required input field"):
        scaffold_repo({"purpose": "only purpose"}, tmp_path / "bad", no_github=True)


def test_no_hardcoded_personal_paths_in_skills_and_packaging() -> None:
    scan_roots = [
        REPO_ROOT / "skills" / "bootstrap-repo",
        REPO_ROOT / "skills" / "hermes-auto-issue",
        REPO_ROOT / "runner" / "systemd",
        REPO_ROOT / "runner" / "launchd",
        REPO_ROOT / "scripts" / "install.sh",
    ]
    forbidden = re.compile(r"(/home/[a-zA-Z0-9._-]+|/Users/[a-zA-Z0-9._-]+)")
    for root in scan_roots:
        files = (
            [root]
            if root.is_file()
            else [
                p
                for p in root.rglob("*")
                if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"
            ]
        )
        for file_path in files:
            content = file_path.read_text(encoding="utf-8")
            assert not forbidden.search(content), f"Hardcoded user path found in {file_path}"


def test_phase5_packaging_files_are_valid() -> None:
    service = (REPO_ROOT / "runner" / "systemd" / "hermes-runner.service").read_text(
        encoding="utf-8"
    )
    timer = (REPO_ROOT / "runner" / "systemd" / "hermes-runner.timer").read_text(encoding="utf-8")
    plist_bytes = (REPO_ROOT / "runner" / "launchd" / "com.hermes.runner.plist").read_bytes()
    install_sh = (REPO_ROOT / "scripts" / "install.sh").read_text(encoding="utf-8")
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")

    assert "hermes-runner poll" in service
    assert "OnUnitActiveSec=2m" in timer
    # Without a login-relative trigger, a reboot leaves the user timer "elapsed" forever.
    assert "OnActiveSec=" in timer

    plist_data = plistlib.loads(plist_bytes)
    assert plist_data["Label"] == "com.hermes.runner"
    assert plist_data["StartInterval"] == 120
    assert "poll" in plist_data["ProgramArguments"]

    assert "issue-runner" in install_sh
    assert "hermes-runner.timer" in install_sh
    assert "com.hermes.runner.plist" in install_sh
    assert "hermes-runner doctor" in readme


def test_scaffold_round_trip_with_config_loaders(tmp_path: Path) -> None:
    from hermes_runner.config import load_repo_config, load_repos_registry

    target = tmp_path / "roundtrip-app"
    config_dir = tmp_path / "xdg-config" / "hermes-runner"

    subprocess.run(
        [
            sys.executable,
            str(SCAFFOLD_SCRIPT),
            "--target",
            str(target),
            "--repo",
            "acme/roundtrip",
            "--no-github",
            "--config-dir",
            str(config_dir),
            "--json",
            json.dumps(SAMPLE_PAYLOAD),
        ],
        check=True,
        capture_output=True,
        text=True,
        shell=False,
    )

    registry = load_repos_registry(config_dir / "repos.yaml")
    assert len(registry.repos) == 1
    assert registry.repos[0].name == "acme/roundtrip"
    assert registry.repos[0].path == target.resolve()
    assert registry.repos[0].approval_mode == "whatsapp-plan"

    cfg = load_repo_config(target, allow_local_fallback=True)
    assert cfg.repo == "acme/roundtrip"
    assert cfg.default_branch == "main"
    assert cfg.gates.test == SAMPLE_PAYLOAD["gates"]["test"]
    assert cfg.gates.auto_fix == SAMPLE_PAYLOAD["gates"]["auto_fix"]


def test_scaffold_with_github_commits_and_pushes_default_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import scaffold

    from hermes_runner.config import load_repo_config

    bare = tmp_path / "origin.git"
    bare.mkdir()
    subprocess.run(["git", "init", "--bare", "-b", "main"], cwd=bare, check=True)

    target = tmp_path / "pushed-app"
    gh_calls: list[list[str]] = []
    real_run = scaffold._run_cmd

    def fake_run(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "gh":
            gh_calls.append(cmd)
            if cmd[:3] == ["gh", "repo", "create"]:
                real_run(["git", "remote", "add", "origin", str(bare)], cwd=cwd)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:2] == ["git", "commit"]:
            real_run(["git", "config", "user.email", "test@example.com"], cwd=cwd)
            real_run(["git", "config", "user.name", "Test User"], cwd=cwd)
        return real_run(cmd, cwd=cwd)

    monkeypatch.setattr(scaffold, "_run_cmd", fake_run)

    scaffold_repo(
        SAMPLE_PAYLOAD,
        target,
        repo_slug="acme/pushed-app",
        default_branch="main",
        no_github=False,
        no_register=True,
    )

    assert any(c[:3] == ["gh", "repo", "create"] for c in gh_calls)
    # origin/main must exist immediately so X2 trusted-branch config loading succeeds
    cfg = load_repo_config(target, allow_local_fallback=False)
    assert cfg.repo == "acme/pushed-app"
    assert cfg.gates.test == SAMPLE_PAYLOAD["gates"]["test"]


def test_install_sh_preserves_profile_config_unless_force_and_escapes_home(tmp_path: Path) -> None:
    install_sh = REPO_ROOT / "scripts" / "install.sh"
    # Verify valid bash syntax
    subprocess.run(["bash", "-n", str(install_sh)], check=True, shell=False)

    fake_home = tmp_path / "home"
    fake_xdg = tmp_path / "xdg"
    fake_hermes = tmp_path / "hermes"
    profile_cfg = fake_hermes / "profiles" / "issue-runner" / "config.yaml"
    profile_cfg.parent.mkdir(parents=True)
    sentinel = "# user custom config\nmcp_servers: {custom: true}\n"
    profile_cfg.write_text(sentinel, encoding="utf-8")

    env = {
        "PATH": "/usr/bin:/bin:/usr/local/bin",
        "HOME": str(fake_home),
        "XDG_CONFIG_HOME": str(fake_xdg),
        "HERMES_HOME": str(fake_hermes),
    }

    # Without --force: must NOT clobber existing profile config.yaml
    subprocess.run(
        ["bash", str(install_sh), "--skip-tool-install"],
        check=True,
        capture_output=True,
        text=True,
        env=env,
        shell=False,
    )
    assert profile_cfg.read_text(encoding="utf-8") == sentinel

    # With --force: overwrites profile config.yaml
    subprocess.run(
        ["bash", str(install_sh), "--skip-tool-install", "--force"],
        check=True,
        capture_output=True,
        text=True,
        env=env,
        shell=False,
    )
    overwritten = profile_cfg.read_text(encoding="utf-8")
    assert overwritten != sentinel
    assert "mcp_servers: {}" in overwritten

    # Launchd plist substitution must escape $HOME safely
    script_text = install_sh.read_text(encoding="utf-8")
    assert "ESCAPED_HOME" in script_text
    assert "s|__HOME__|${HOME}|g" not in script_text


def test_install_sh_freezes_installer_path_into_systemd_dropin(tmp_path: Path) -> None:
    script = (REPO_ROOT / "scripts" / "install.sh").read_text(encoding="utf-8")
    start = script.index("write_systemd_path_dropin() {")
    func = script[start : script.index("\n}\n", start) + 3]
    subprocess.run(
        ["bash", "-c", f'{func}\nwrite_systemd_path_dropin "$1"', "_", str(tmp_path)],
        check=True,
        capture_output=True,
        env={"PATH": "/opt/agents/%bin:/usr/bin:/bin"},
        shell=False,
    )
    conf = (tmp_path / "hermes-runner.service.d" / "path.conf").read_text(encoding="utf-8")
    # Agent CLIs outside the unit's generic PATH stay reachable; % is escaped for systemd.
    assert 'Environment="PATH=/opt/agents/%%bin:/usr/bin:/bin"' in conf
    assert "write_systemd_path_dropin" in script[script.index("[4/4]") :]


def test_scaffold_bootstraps_uv_project_so_main_passes_its_own_gates(tmp_path: Path) -> None:
    target = tmp_path / "Fresh App"
    scaffold_repo(SAMPLE_PAYLOAD, target, no_github=True, no_register=True)

    pyproject = (target / "pyproject.toml").read_text(encoding="utf-8")
    assert 'name = "fresh-app"' in pyproject
    # Exactly the tools the gates invoke, as dev deps; no package build needed for `uv run`.
    assert '"pytest' in pyproject and '"ruff' in pyproject
    assert "package = false" in pyproject
    # pytest exits 5 on "no tests collected", which would fail the test gate on day one.
    assert (target / "tests" / "test_smoke.py").is_file()


def test_scaffold_never_overwrites_an_existing_python_project(tmp_path: Path) -> None:
    target = tmp_path / "existing"
    (target / "tests").mkdir(parents=True)
    (target / "pyproject.toml").write_text("[project]\nname = 'mine'\n", encoding="utf-8")
    (target / "tests" / "test_real.py").write_text("def test_x(): pass\n", encoding="utf-8")
    scaffold_repo(SAMPLE_PAYLOAD, target, no_github=True, no_register=True)

    assert (target / "pyproject.toml").read_text(encoding="utf-8") == "[project]\nname = 'mine'\n"
    assert not (target / "tests" / "test_smoke.py").exists()
