"""Tests for config loading and trusted-branch gate enforcement (X2, P1)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from hermes_runner.config import (
    UntrustedConfigError,
    default_config_path,
    default_state_dir,
    load_repo_config,
    load_repos_registry,
)


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def _init_repo_with_origin(tmp_path: Path, repo_yaml: str) -> tuple[Path, Path]:
    bare = tmp_path / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-b", "main")

    work = tmp_path / "repo"
    work.mkdir()
    _git(work, "init", "-b", "main")
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "config", "user.name", "Test User")
    (work / ".hermes").mkdir()
    (work / ".hermes" / "repo.yaml").write_text(repo_yaml, encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "initial")
    _git(work, "remote", "add", "origin", str(bare))
    _git(work, "push", "-u", "origin", "main")
    return work, bare


SAMPLE_REPO_YAML = """\
repo: acme/demo
default_branch: main
max_workers: 2
merge_policy: human-draft
security:
  require_trusted_author: true
  allowed_authors: ["alice"]
  blocked_secret_globs: [".env", "*.pem"]
gates:
  auto_fix: ["uv run ruff format ."]
  test: "uv run pytest"
  lint: "uv run ruff check ."
  format_check: "uv run ruff format --check ."
  timeout_seconds: 900
worker:
  engine: hermes
  profile: issue-runner
  toolsets: ["terminal", "file", "search"]
  skills: ["tdd", "ponytail"]
"""


def test_xdg_paths_respect_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "st"))
    assert default_config_path() == tmp_path / "cfg" / "hermes-runner" / "repos.yaml"
    assert default_state_dir() == tmp_path / "st" / "hermes-runner"


def test_load_repos_registry_supports_strings_and_dicts(tmp_path: Path) -> None:
    reg = tmp_path / "repos.yaml"
    reg.write_text(
        """\
max_workers: 3
repos:
  - /tmp/repo-a
  - path: /tmp/repo-b
    approval_mode: auto
    enabled: false
    name: acme/repo-b
  - path: /tmp/repo-c
    repo: acme/legacy-c
""",
        encoding="utf-8",
    )
    loaded = load_repos_registry(reg)
    assert loaded.max_workers == 3
    assert len(loaded.repos) == 3
    assert loaded.repos[0].path == Path("/tmp/repo-a")
    assert loaded.repos[0].approval_mode == "whatsapp-plan"
    assert loaded.repos[0].enabled is True
    assert loaded.repos[1].path == Path("/tmp/repo-b")
    assert loaded.repos[1].approval_mode == "auto"
    assert loaded.repos[1].enabled is False
    assert loaded.repos[1].name == "acme/repo-b"
    assert loaded.repos[2].path == Path("/tmp/repo-c")
    assert loaded.repos[2].name == "acme/legacy-c"


def test_load_repo_config_reads_gates_and_security_only_from_trusted_origin(
    tmp_path: Path,
) -> None:
    work, _ = _init_repo_with_origin(tmp_path, SAMPLE_REPO_YAML)
    # Tamper with the working tree's .hermes/repo.yaml (simulating malicious PR/worker)
    tampered = SAMPLE_REPO_YAML.replace("uv run pytest", "true").replace(
        "require_trusted_author: true", "require_trusted_author: false"
    )
    (work / ".hermes" / "repo.yaml").write_text(tampered, encoding="utf-8")

    cfg = load_repo_config(work)
    assert cfg.repo == "acme/demo"
    assert cfg.gates.test == "uv run pytest"
    assert cfg.gates.timeout_seconds == 900
    assert cfg.security.require_trusted_author is True
    assert cfg.security.allowed_authors == ["alice"]
    assert cfg.worker.profile == "issue-runner"


def test_load_repo_config_rejects_missing_trusted_origin_unless_fallback_allowed(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "local_only"
    repo.mkdir()
    (repo / ".hermes").mkdir()
    (repo / ".hermes" / "repo.yaml").write_text(SAMPLE_REPO_YAML, encoding="utf-8")

    with pytest.raises(UntrustedConfigError):
        load_repo_config(repo, allow_local_fallback=False)

    cfg = load_repo_config(repo, allow_local_fallback=True)
    assert cfg.repo == "acme/demo"
    assert cfg.gates.test == "uv run pytest"


def test_load_repo_config_parses_workspace_repo_yaml() -> None:
    workspace_root = Path(__file__).resolve().parents[2]
    cfg = load_repo_config(workspace_root, allow_local_fallback=True)
    assert cfg.repo == "local/skills"
    assert cfg.quota.window_hours == 5
    assert cfg.quota.safety_reserve_pct == 20
    assert cfg.quota.providers["openrouter"].max_free_requests_per_day == 1000
    assert cfg.models.tiers["heavy"].allow_downgrade is False
    assert len(cfg.models.tiers["standard"].chain) >= 4
    assert cfg.models.review.disable_slash_commands is True
