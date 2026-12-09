"""0-token pre-LLM WhatsApp command parser & dispatcher (W1, Z3)."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from hermes_runner.state import StateStore

_APPROVE_RE = re.compile(r"^\s*approve(?:\s+(\S+))?\s*$", re.IGNORECASE)
_PAUSE_RE = re.compile(r"^\s*pause(?:\s+(\S+))?\s*$", re.IGNORECASE)
_STATUS_RE = re.compile(r"^\s*status(?:\s+(\S+))?\s*$", re.IGNORECASE)
_REPLAN_RE = re.compile(
    r"^\s*replan(?:\s+([^\s#]\S*))?\s+#(\d+)\s+(fast|standard|heavy)\s*$",
    re.IGNORECASE,
)
_DECIDE_RE = re.compile(r"^\s*#(\d+)\s+(.+?)\s*$")
_PUSH_RE = re.compile(r"^\s*push(?:\s+([^\s#]\S*))?\s+#?(\d+)\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class ParsedCommand:
    action: str  # approve | replan | decide | push | pause | status
    repo: str | None = None
    issue_number: int | None = None
    tier: str | None = None
    choice: str | None = None


def parse_command(text: str) -> ParsedCommand | None:
    """Deterministically parse inbound WhatsApp control commands before any LLM wake-up (W1)."""
    if not text or not text.strip():
        return None
    if m := _APPROVE_RE.match(text):
        return ParsedCommand(action="approve", repo=m.group(1))
    if m := _PAUSE_RE.match(text):
        return ParsedCommand(action="pause", repo=m.group(1))
    if m := _STATUS_RE.match(text):
        return ParsedCommand(action="status", repo=m.group(1))
    if m := _REPLAN_RE.match(text):
        return ParsedCommand(
            action="replan",
            repo=m.group(1),
            issue_number=int(m.group(2)),
            tier=m.group(3).lower(),
        )
    if m := _PUSH_RE.match(text):
        return ParsedCommand(
            action="push",
            repo=m.group(1),
            issue_number=int(m.group(2)),
        )
    if m := _DECIDE_RE.match(text):
        return ParsedCommand(
            action="decide",
            issue_number=int(m.group(1)),
            choice=m.group(2).strip(),
        )
    return None


def dispatch_command(
    cmd: ParsedCommand,
    state: StateStore,
    *,
    default_repo: str | None = None,
    on_decide: Callable[[str | None, int, str], str] | None = None,
    on_push: Callable[[str | None, int], str] | None = None,
) -> str:
    """Execute a parsed WhatsApp command deterministically at 0 tokens (Z3)."""
    repo = cmd.repo or default_repo

    if cmd.action == "approve":
        if not repo:
            return "Specify a repo: `approve <owner/repo>`"
        state.set_plan_status(repo, "approved")
        return f"Plan approved for {repo}. Dispatching on next poll."

    if cmd.action == "pause":
        if not repo:
            return "Specify a repo: `pause <owner/repo>`"
        state.set_plan_status(repo, "paused")
        return f"Polling paused for {repo}."

    if cmd.action == "replan":
        if not repo or cmd.issue_number is None or not cmd.tier:
            return "Usage: `replan [repo] #<N> <fast|standard|heavy>`"
        state.set_plan_override(repo, cmd.issue_number, cmd.tier)
        state.set_plan_status(repo, "pending")
        return f"Updated {repo} #{cmd.issue_number} -> `{cmd.tier}` (plan reset to pending)."

    if cmd.action == "push":
        if cmd.issue_number is None:
            return "Usage: `push [repo] #<N>`"
        if on_push is not None:
            return on_push(repo, cmd.issue_number)
        return f"Push requested for #{cmd.issue_number}."

    if cmd.action == "decide":
        if cmd.issue_number is None or not cmd.choice:
            return "Usage: `#<N> <choice>`"
        if on_decide is not None:
            return on_decide(repo, cmd.issue_number, cmd.choice)
        return f"Recorded decision for #{cmd.issue_number}: {cmd.choice}"

    if cmd.action == "status":
        runs = state.list_runs(repo=repo, limit=10)
        active = [r for r in runs if r["status"] == "running"]
        awaiting = [r for r in runs if r["status"] == "awaiting_human"]
        needs = [r for r in runs if r["status"] == "needs_human"]
        opened = [r for r in runs if r["status"] in ("pr_opened", "merged")]
        label = repo or "all repos"
        return (
            f"hermes-runner status ({label}): "
            f"{len(active)} active · {len(awaiting)} awaiting · "
            f"{len(opened)} PRs · {len(needs)} needs-human"
        )

    return f"Unsupported command: {cmd.action}"
