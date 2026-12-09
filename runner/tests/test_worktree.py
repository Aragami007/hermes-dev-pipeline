"""Tests for worktree isolation, pre-push branch/secret guards, and STATE.md sync (X4, Z5)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from hermes_runner.state_sync import sync_state_md
from hermes_runner.worktree import SecurityGuardError, WorktreeManager


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def _setup_repo(tmp_path: Path) -> tuple[Path, Path]:
    bare = tmp_path / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-b", "main")

    work = tmp_path / "repo"
    work.mkdir()
    _git(work, "init", "-b", "main")
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "config", "user.name", "Test")
    (work / "README.md").write_text("# Demo\n", encoding="utf-8")
    (work / "STATE.md").write_text(
        "# Repository State Snapshot\n\n- **Status:** Active\n", encoding="utf-8"
    )
    _git(work, "add", ".")
    _git(work, "commit", "-m", "init")
    _git(work, "remote", "add", "origin", str(bare))
    _git(work, "push", "-u", "origin", "main")
    return work, bare


def test_worktree_create_commit_push_and_cleanup(tmp_path: Path) -> None:
    repo, bare = _setup_repo(tmp_path)
    mgr = WorktreeManager(repo, default_branch="main")

    wt = mgr.create_or_reset(14)
    assert wt == repo / ".worktrees" / "issue-14"
    assert (wt / "README.md").exists()
    assert _git(wt, "rev-parse", "--abbrev-ref", "HEAD") == "issue-14"

    (wt / "feature.py").write_text("x = 1\n", encoding="utf-8")
    assert mgr.commit_if_dirty(wt, "Implement #14") is True
    mgr.push(wt, "issue-14")

    # Verify remote branch exists
    refs = _git(bare, "branch", "--list")
    assert "issue-14" in refs

    mgr.cleanup_merged(14, pr_title="Add feature", pr_number=99, sync_state=True)
    assert not wt.exists()
    state_text = (repo / "STATE.md").read_text(encoding="utf-8")
    assert "#14" in state_text
    assert "PR #99" in state_text


def test_worktree_pre_push_blocks_main_branch_and_secret_files(tmp_path: Path) -> None:
    repo, _ = _setup_repo(tmp_path)
    mgr = WorktreeManager(repo, default_branch="main")
    wt = mgr.create_or_reset(15)

    # Disallow pushing to main/master
    with pytest.raises(SecurityGuardError, match="branch"):
        mgr.push(wt, "main")

    # Disallow untracked secret files (.env, *.pem, id_rsa*)
    (wt / ".env").write_text("SECRET=123\n", encoding="utf-8")
    violations = mgr.validate_pre_push(wt, "issue-15")
    assert any(".env" in v for v in violations)
    with pytest.raises(SecurityGuardError, match=r"\.env"):
        mgr.push(wt, "issue-15")


def test_sync_state_md_is_idempotent_and_preserves_existing_sections(tmp_path: Path) -> None:
    state_file = tmp_path / "STATE.md"
    state_file.write_text("# State\n\n## Active Seams\n- core\n", encoding="utf-8")
    assert sync_state_md(tmp_path, pr_number=10, issue_number=3, title="Add router") is True
    first = state_file.read_text(encoding="utf-8")
    assert "## Active Seams" in first
    assert "PR #10" in first and "#3" in first

    assert sync_state_md(tmp_path, pr_number=11, issue_number=4, title="Add budget") is True
    second = state_file.read_text(encoding="utf-8")
    assert "PR #11" in second
    assert second.count("## Recent Merged PRs") == 1
    assert "## Last Merged" not in second


def _save_resume_point(work: Path, mgr: WorktreeManager, issue: int, files: dict[str, str]) -> None:
    wt = mgr.create_or_reset(issue)
    for name, text in files.items():
        (wt / name).write_text(text, encoding="utf-8")
    _git(wt, "add", "-A")
    _git(wt, "-c", "user.email=t@e.com", "-c", "user.name=T", "commit", "-m", "wip")
    _git(work, "tag", f"hermes/resume/issue-{issue}", f"issue-{issue}")


def test_resume_point_applies_only_the_saved_changes_onto_newer_main(tmp_path: Path) -> None:
    work, _ = _setup_repo(tmp_path)
    mgr = WorktreeManager(work, default_branch="main")
    _save_resume_point(work, mgr, 28, {"feat.py": "x = 1\n"})
    # main moves on after the save; restoring must not revert it
    (work / "README.md").write_text("# Demo v2\n", encoding="utf-8")
    _git(work, "commit", "-am", "main moved")
    _git(work, "push", "origin", "main")

    wt = mgr.create_or_reset(28)
    restored = mgr.apply_resume_point(28, wt)
    assert restored is not None
    assert (wt / "feat.py").read_text(encoding="utf-8") == "x = 1\n"
    assert (wt / "README.md").read_text(encoding="utf-8") == "# Demo v2\n"
    assert "feat.py" in _git(wt, "diff", "--name-only", "origin/main")  # new files visible
    assert _git(wt, "rev-parse", "HEAD") == _git(work, "rev-parse", "origin/main")  # not committed


def test_resume_point_absent_or_conflicting_leaves_a_clean_worktree(tmp_path: Path) -> None:
    work, _ = _setup_repo(tmp_path)
    mgr = WorktreeManager(work, default_branch="main")
    wt = mgr.create_or_reset(5)
    assert mgr.apply_resume_point(5, wt) is None

    _save_resume_point(work, mgr, 6, {"README.md": "# saved\n"})
    (work / "README.md").write_text("# conflicting main\n", encoding="utf-8")
    _git(work, "commit", "-am", "conflict")
    _git(work, "push", "origin", "main")
    wt = mgr.create_or_reset(6)
    assert mgr.apply_resume_point(6, wt) is None
    assert _git(wt, "status", "--porcelain") == ""
    assert (wt / "README.md").read_text(encoding="utf-8") == "# conflicting main\n"
