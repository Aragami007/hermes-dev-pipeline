"""Ultra-lean ~300-token git-worktree model handoff builder (W4, Z5)."""

from __future__ import annotations

import subprocess
from pathlib import Path

from hermes_runner.github import scrub_secrets


def _git_diff_stat(worktree_path: Path, base_ref: str) -> str:
    res = subprocess.run(
        ["git", "diff", "--stat", base_ref],
        cwd=worktree_path,
        shell=False,
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return "(no uncommitted diff)"
    lines = res.stdout.strip().splitlines()
    if len(lines) > 6:
        return "\n".join([*lines[:5], f"... ({len(lines) - 5} more lines)"])
    return "\n".join(lines)


def build_handoff(
    *,
    reason: str,
    worktree_path: Path,
    base_ref: str,
    gate_output: str = "",
    remaining_work: str = "",
    gate_tail_lines: int = 30,
) -> str:
    """Build a deterministic ~300-token git-worktree HANDOFF block for model switches (W4).

    Never passes raw chat history from Model A; preserves Model A's on-disk edits.
    """
    diff_stat = _git_diff_stat(worktree_path, base_ref)
    gate_lines = [ln for ln in scrub_secrets(gate_output).splitlines() if ln.strip()]
    tail = gate_lines[-gate_tail_lines:]
    # Keep compact (~15 lines total budget while preserving tail errors)
    if len(tail) > 8:
        tail = tail[-8:]
    gate_section = "\n".join(tail)[-1_000:] if tail else "(none)"
    remaining = (
        remaining_work.strip() or "Finish remaining acceptance criteria and make all gates green."
    )

    lines = [
        "---HANDOFF---",
        f"Reason: {reason.strip()}",
        "Worktree edits already on disk (git diff --stat):",
        diff_stat,
        "Latest gate failure tail:",
        gate_section,
        f"Next step: {remaining}",
        "---END_HANDOFF---",
    ]
    return "\n".join(lines)
