"""Tests for 0-token deterministic message and extraction templates (Z2, M2, D2)."""

from __future__ import annotations

from pathlib import Path

from hermes_runner.templates import (
    extract_decision_needed,
    format_needs_human,
    format_pr_opened,
    format_stage_alert,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_extract_decision_needed_parses_prompt_template_format() -> None:
    prompt_tmpl = (REPO_ROOT / "skills/bootstrap-repo/templates/PROMPT.md.tmpl").read_text(
        encoding="utf-8"
    )
    # Extract the exact fenced example from PROMPT.md.tmpl so any drift is caught
    start = prompt_tmpl.index("---DECISION_NEEDED---")
    end = prompt_tmpl.index("---DECISION_NEEDED---", start + 1) + len("---DECISION_NEEDED---")
    fenced = prompt_tmpl[start:end]

    parsed = extract_decision_needed(fenced)
    assert parsed == (
        "<1-line question>",
        ["<option 1>", "<option 2>", "<option 3>"],
    )


def test_extract_decision_needed_accepts_colon_dot_and_paren_options() -> None:
    sample = (
        "---DECISION_NEEDED---\n"
        "question: Which storage backend?\n"
        "options:\n"
        "  1: SQLite\n"
        "  2. Postgres\n"
        "  3) DuckDB\n"
        "---END_DECISION_NEEDED---\n"
    )
    parsed = extract_decision_needed(sample)
    assert parsed == ("Which storage backend?", ["SQLite", "Postgres", "DuckDB"])


def test_mobile_notifications_are_clean_and_strip_clutter() -> None:
    wt_msg = format_stage_alert(
        "Aragami007/ask-swift",
        28,
        "P02 — Add fail-closed exact-source selection to the offline extraction CLI",
        "worktree",
        "done",
        "/home/user/Projects/ask-swift/.worktrees/issue-28",
    )
    assert "/home/user" not in wt_msg
    assert "`[2/7]` Worktree ready" in wt_msg
    assert "`issue-28`" in wt_msg

    noisy_err = (
        "usage: hermes [-h] [--version]\n"
        "  [--yolo] [--dev]\n"
        "hermes: error: unrecognized arguments: --usage-file /tmp/x.json"
    )
    err_msg = format_needs_human("Aragami007/ask-swift", 28, "P02 — Fail-closed CLI", noisy_err)
    assert "usage: hermes" not in err_msg
    assert "hermes: error: unrecognized arguments" in err_msg
    assert len(err_msg.splitlines()) == 3

    pr_msg = format_pr_opened(
        "Aragami007/ask-swift",
        28,
        "P02 — Add fail-closed exact-source selection",
        "https://github.com/Aragami007/ask-swift/pull/35",
    )
    assert "🚀 **ask-swift #28** · PR ready for review" in pr_msg
    assert "https://github.com/Aragami007/ask-swift/pull/35" in pr_msg
