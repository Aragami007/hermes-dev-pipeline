"""0-token issue gatekeeper: spec-skip, trust, Blocked-by, S1 main health, S2 PID recovery, S6."""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable
from pathlib import Path

from hermes_runner.config import RepoConfig
from hermes_runner.github import GitHubClient, Issue
from hermes_runner.state import StateStore

_BLOCKED_INLINE_RE = re.compile(r"(?im)blocked\s+by\s*:?\s*([^\n]+)")
_BLOCKED_SECTION_RE = re.compile(
    r"(?is)^##\s*blocked\s+by\s*$(.*?)(?=^##\s|\Z)",
    re.MULTILINE,
)
_ISSUE_REF_RE = re.compile(r"#(\d+)")


def is_spec_or_epic(issue: Issue) -> bool:
    """Skip spec/epic parent issues at 0 tokens (H1)."""
    lower_labels = {lbl.lower() for lbl in issue.labels}
    if "spec" in lower_labels or "epic" in lower_labels:
        return True
    return "## Problem Statement" in issue.body and "## User Stories" in issue.body


def parse_blocked_by(body: str) -> list[int]:
    """Parse `Blocked by` issue references from both ## section and inline lines."""
    refs: list[int] = []
    seen: set[int] = set()

    for match in _BLOCKED_SECTION_RE.finditer(body):
        for num_str in _ISSUE_REF_RE.findall(match.group(1)):
            num = int(num_str)
            if num not in seen:
                seen.add(num)
                refs.append(num)

    for match in _BLOCKED_INLINE_RE.finditer(body):
        for num_str in _ISSUE_REF_RE.findall(match.group(1)):
            num = int(num_str)
            if num not in seen:
                seen.add(num)
                refs.append(num)

    return refs


def is_pid_alive(pid: int | None) -> bool:
    """Return True if process PID exists on this host."""
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class Gatekeeper:
    """Deterministic 0-token gatekeeper enforcing H1, X1, S1, S2, S6, B4."""

    def __init__(
        self,
        config: RepoConfig,
        state: StateStore,
        gh: GitHubClient,
        repo_path: Path,
        *,
        main_health_checker: Callable[[], tuple[bool, str]] | None = None,
    ) -> None:
        self.config = config
        self.state = state
        self.gh = gh
        self.repo_path = repo_path
        self._main_health_checker = main_health_checker

    def recover_dead_runs(self) -> list[int]:
        """Mark runs whose worker PID died as needs-human (S2, no infinite retry)."""
        recovered: list[int] = []
        for run in self.state.list_runs(repo=self.config.repo, status="running"):
            if not is_pid_alive(run.get("pid")):
                issue_num = int(run["issue_number"])
                self.state.update_run(
                    int(run["id"]),
                    status="needs_human",
                    error=f"Worker PID {run.get('pid')} died unexpectedly",
                )
                self.gh.swap_labels(issue_num, add=["needs-human"], remove=["in-progress"])
                self.gh.post_comment(
                    issue_num,
                    f"hermes-runner: worker process (PID {run.get('pid')}) exited unexpectedly. "
                    "Marked `needs-human` for manual inspection.",
                )
                recovered.append(issue_num)
        return recovered

    def check_main_health(self, head_sha: str) -> tuple[bool, str]:
        """Verify and cache origin/<default_branch> SHA health once per commit (S1)."""
        cached = self.state.get_main_health(self.config.repo, head_sha)
        if cached is not None:
            return cached
        if self._main_health_checker is None:
            return True, "no checker configured"
        healthy, output = self._main_health_checker()
        self.state.set_main_health(self.config.repo, head_sha, healthy, output)
        return healthy, output

    def is_plan_approved(self, approval_mode: str | None = None) -> bool:
        mode = approval_mode or self.config.quota.approval_mode
        if mode == "auto":
            return True
        plan = self.state.get_plan(self.config.repo)
        return bool(plan and plan["status"] == "approved")

    def plan_is_stale(self, issues: list[Issue], *, now: float | None = None) -> bool:
        """An approval covers only the issues and 5h windows the human actually saw (B4)."""
        plan = self.state.get_plan(self.config.repo)
        if not plan or plan["status"] != "approved":
            return False
        windows = plan["plan"].get("windows") or []
        covered = {item.get("issue_number") for w in windows for item in w.get("items", [])}
        if any(i.number not in covered for i in issues):
            return True
        lifetime = self.config.quota.window_hours * 3600 * max(1, len(windows))
        return (now if now is not None else time.time()) - plan["updated_at"] > lifetime

    def select_dispatchable(
        self,
        issues: list[Issue],
        *,
        global_max_workers: int,
        global_active: int,
        main_healthy: bool = True,
        approval_mode: str | None = None,
    ) -> tuple[list[Issue], dict[int, str]]:
        """Filter open ready-for-agent issues down to dispatchable vertical slices."""
        eligible: list[Issue] = []
        skipped: dict[int, str] = {}

        if not main_healthy:
            for issue in issues:
                skipped[issue.number] = "main_red"
            return eligible, skipped

        if not self.is_plan_approved(approval_mode):
            for issue in issues:
                skipped[issue.number] = "plan_unapproved"
            return eligible, skipped

        repo_active = self.state.active_run_count(self.config.repo)
        repo_slots = max(0, self.config.max_workers - repo_active)
        global_slots = max(0, global_max_workers - global_active)
        available_slots = min(repo_slots, global_slots)

        for issue in issues:
            lower_labels = {lbl.lower() for lbl in issue.labels}
            if is_spec_or_epic(issue):
                skipped[issue.number] = "spec_or_epic"
                continue
            if "in-progress" in lower_labels:
                skipped[issue.number] = "already_claimed"
                continue
            if "needs-human" in lower_labels:
                skipped[issue.number] = "needs_human"
                continue
            if "awaiting-human" in lower_labels:
                skipped[issue.number] = "awaiting_human"
                continue

            latest = self.state.get_latest_run(self.config.repo, issue.number)
            # Only block on locally active/paused runs; if a human cleared `needs-human`
            # and re-applied `ready-for-agent` on GitHub, allow retry cleanly.
            if latest and latest["status"] in ("running", "awaiting_human"):
                skipped[issue.number] = f"state_{latest['status']}"
                continue

            if self.config.security.require_trusted_author and not self.gh.is_trusted_issue(
                issue, self.config.security.allowed_authors
            ):
                skipped[issue.number] = "untrusted_author"
                continue

            if self.gh.has_existing_pr(f"issue-{issue.number}"):
                skipped[issue.number] = "duplicate_pr"
                continue

            blockers = parse_blocked_by(issue.body)
            # A blocker may be a PR: `gh issue view` reports a merged one as MERGED.
            if any(self.gh.get_issue_state(b) not in ("CLOSED", "MERGED") for b in blockers):
                skipped[issue.number] = "blocked_by_open_issue"
                continue

            if len(eligible) >= available_slots:
                skipped[issue.number] = "concurrency_cap"
                continue

            eligible.append(issue)

        return eligible, skipped
