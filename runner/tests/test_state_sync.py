"""Tests for 0-token post-merge STATE.md deterministic sync (T6, Z5)."""

from __future__ import annotations

from pathlib import Path

from hermes_runner.state_sync import sync_state_md

REPO_ROOT = Path(__file__).resolve().parents[2]


def _render_state_tmpl() -> str:
    tmpl = (REPO_ROOT / "skills/bootstrap-repo/templates/STATE.md.tmpl").read_text(encoding="utf-8")
    for key, val in {
        "project_name": "demo",
        "default_branch": "main",
        "date": "2026-01-01",
        "purpose": "Demo project",
        "module_map": "- `src/` — Core application",
    }.items():
        tmpl = tmpl.replace(f"{{{{{key}}}}}", val)
    return tmpl


def test_sync_state_md_updates_rendered_template_recent_prs_and_module_tree(
    tmp_path: Path,
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / ".git").mkdir()
    (tmp_path / ".worktrees").mkdir()
    state_file = tmp_path / "STATE.md"
    state_file.write_text(_render_state_tmpl(), encoding="utf-8")

    assert (
        sync_state_md(
            tmp_path,
            pr_number=12,
            issue_number=5,
            title="Add API handler",
            merged_at="2026-04-01",
        )
        is True
    )
    first = state_file.read_text(encoding="utf-8")
    assert "## Recent Merged PRs" in first
    assert "## Last Merged" not in first
    assert "_None yet._" not in first
    assert "- 2026-04-01: PR #12 · Closes #5 — Add API handler" in first
    assert "## Active Modules & Seams" in first
    assert "## Top-Level Modules" in first
    assert "- `src/`" in first
    assert "- `tests/`" in first
    assert ".git" not in first
    assert ".worktrees" not in first

    # Add a new top-level module and merge another PR; tree & PR list both refresh cleanly
    (tmp_path / "api").mkdir()
    assert (
        sync_state_md(
            tmp_path,
            pr_number=13,
            issue_number=6,
            title="Add API module",
            merged_at="2026-04-02",
        )
        is True
    )
    second = state_file.read_text(encoding="utf-8")
    assert second.count("## Recent Merged PRs") == 1
    assert second.count("## Top-Level Modules") == 1
    assert "## Last Merged" not in second
    assert "PR #13 · Closes #6" in second
    assert "PR #12 · Closes #5" in second
    assert "- `api/`" in second
