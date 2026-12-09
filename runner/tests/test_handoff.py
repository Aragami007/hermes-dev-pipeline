"""Tests for ~300-token 15-line git-worktree model handoff builder (W4, Z5)."""

from __future__ import annotations

import subprocess
from pathlib import Path

from hermes_runner.handoff import build_handoff


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def test_build_handoff_is_compact_and_includes_diff_stat_and_gate_tail(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "app.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    (repo / "app.py").write_text("def f():\n    return 2\n", encoding="utf-8")

    gate_output = "\n".join(f"line {i}: assertion failed" for i in range(60))
    block = build_handoff(
        reason="429 rate limit on openrouter/qwen3-coder:free",
        worktree_path=repo,
        base_ref="HEAD",
        gate_output=gate_output,
        remaining_work="Fix failing assertion in test_app.py",
    )

    assert "HANDOFF" in block
    assert "429 rate limit" in block
    assert "app.py" in block
    assert "line 59: assertion failed" in block
    assert "line 0: assertion failed" not in block
    assert "Fix failing assertion in test_app.py" in block
    # Keep ultra-lean (~300 tokens / compact line count)
    assert len(block) < 2000
