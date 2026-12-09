"""Linear 1:1 issue executor with static->dynamic query, decision pause, and escalation."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from hermes_runner.adapters import get_adapter
from hermes_runner.adapters.base import (
    AdapterRunConfig,
    RunnerAdapter,
    RunResult,
    looks_model_unavailable,
)
from hermes_runner.adapters.hermes_gateway import active_worktree_session
from hermes_runner.budget import estimate_issue_tokens, handle_429
from hermes_runner.config import GatesConfig, RepoConfig
from hermes_runner.gates import GateResult, run_gates
from hermes_runner.github import GitHubClient, Issue
from hermes_runner.handoff import build_handoff
from hermes_runner.notify import Notifier
from hermes_runner.reviewer import Reviewer, check_diff_guard, format_blocking_findings
from hermes_runner.router import RouteDecision, Router, classify_issue
from hermes_runner.state import StateStore
from hermes_runner.templates import (
    extract_decision_needed,
    extract_pr_summary,
    format_decision_prompt,
    format_github_progress_comment,
    format_needs_human,
    format_pr_body,
    format_pr_opened,
    format_stage_alert,
)
from hermes_runner.worktree import SecurityGuardError, WorktreeManager

# Retired model IDs do not come back: bench them for 30 days so no run dials them again.
_STALE_MODEL_COOLDOWN_S = 30 * 86400
_SESSION_COUNTERS = {
    "session_uncached": "uncached_tokens",
    "session_total": "total_tokens",
    "session_requests": "requests",
    "session_cache_read": "cache_read_tokens",
    "session_cache_write": "cache_write_tokens",
    "session_output": "output_tokens",
}

_FALLBACK_PROMPT = """\
Follow TDD (red -> green at public seams) and Ponytail minimalism (smallest diff, reuse first).
Do not read lockfiles, .venv, node_modules, dist, or files >50 KB whole; use targeted ranges.
If blocked by ambiguity, emit ---DECISION_NEEDED--- with Question + numbered options and exit.
Otherwise end with a compact fenced ---PR_SUMMARY--- block (Summary, Evidence, Merge Danger).
"""


def _recent_git_log(worktree: Path, limit: int = 3) -> str:
    res = subprocess.run(
        ["git", "log", "-n", str(limit), "--oneline"],
        cwd=worktree,
        shell=False,
        capture_output=True,
        text=True,
        check=False,
    )
    return res.stdout.strip()[:1_200] if res.returncode == 0 else ""


def _file_map(worktree: Path, issue: Issue, limit: int = 15) -> str:
    """Rank a short list of tracked paths by words shared with the ticket."""
    res = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=worktree,
        shell=False,
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )
    if res.returncode != 0:
        return ""
    words = re.compile(r"[\w-]{3,}")
    ticket_words = set(words.findall(f"{issue.title} {issue.body}".lower()))
    files = [path for path in res.stdout.split("\0") if path]

    def relevance(path: str) -> tuple[int, int]:
        matches = len(ticket_words.intersection(words.findall(path.lower())))
        return -matches, path.count("/")

    ranked = sorted(files, key=relevance)
    return "\n".join(path for path in ranked[:limit] if len(path) <= 180)


def _worktree_fingerprint(worktree: Path) -> bytes | None:
    """Compare tracked and untracked edits across repair attempts without staging them."""
    diff = subprocess.run(
        ["git", "diff", "--no-ext-diff", "--binary", "HEAD"],
        cwd=worktree,
        shell=False,
        capture_output=True,
        check=False,
    )
    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard", "-z"],
        cwd=worktree,
        shell=False,
        capture_output=True,
        check=False,
    )
    if diff.returncode or untracked.returncode:
        return None
    digest = hashlib.sha256(diff.stdout)
    digest.update(untracked.stdout)
    try:
        for name in untracked.stdout.split(b"\0"):
            if not name:
                continue
            path = worktree / os.fsdecode(name)
            if path.is_symlink():
                digest.update(os.fsencode(path.readlink()))
            elif path.is_file():
                with path.open("rb") as file:
                    digest.update(hashlib.file_digest(file, "sha256").digest())
            else:
                return None
    except OSError:
        return None
    return digest.digest()


def _gate_contract(
    gates: GatesConfig, *, runner_owns_checks: bool = False, file_only: bool = False
) -> str:
    if runner_owns_checks and gates.test.strip():
        tools_instruction = "The terminal is unavailable. " if file_only else ""
        return (
            "## Verification for this issue\n\n"
            "The runner runs all tests and lint after you exit. This overrides any prompt "
            "or skill that asks you to run checks before returning. Read implementation and tests "
            "together using parallel tool calls. Prepare the fix and its regression tests "
            "before editing either file. Send one assistant response with a parallel patch "
            "call for each file to edit, including the regression tests for behavior changes. "
            f"{tools_instruction}After the edits succeed, return ---PR_SUMMARY--- immediately "
            "with Evidence: runner checks pending. Skip test commands, status checks and readbacks."
        )
    cmds = [*gates.auto_fix, gates.test, gates.lint, gates.format_check]
    listed = "\n".join(f"- `{c}`" for c in cmds if c)
    return (
        "## Runner contract (saves turns — every turn re-sends this whole conversation)\n\n"
        "After you exit, the runner itself runs these on your worktree and sends you any "
        f"failure:\n{listed}\n\n"
        "So: run only the tests you add or touch; do not run formatters/linters or re-verify "
        "with git diff/status or by re-reading files you just wrote. Use the file list above "
        "instead of listing directories, batch independent tool calls in one turn, and emit "
        "---PR_SUMMARY--- as soon as your targeted tests pass."
    )


def _worktree_instruction(worktree: Path) -> str:
    return (
        f"Active issue worktree: `{worktree}`. "
        "Use paths relative to this directory for file tools and shell commands."
    )


def build_query_file(
    worktree: Path,
    issue: Issue,
    query_path: Path,
    *,
    handoff_block: str = "",
    scope_limits: tuple[int, int] | None = None,
    gates: GatesConfig | None = None,
    runner_owns_checks: bool = False,
    file_only: bool = False,
) -> Path:
    """Build static -> dynamic --query-file without AGENTS.md duplication or timestamps (T4)."""
    sections: list[str] = []

    prompt_file = worktree / ".hermes" / "PROMPT.md"
    if prompt_file.exists():
        sections.append(prompt_file.read_text(encoding="utf-8").strip())
    else:
        sections.append(_FALLBACK_PROMPT.strip())
    sections.append(_worktree_instruction(worktree))
    delegated_checks = runner_owns_checks and gates is not None and bool(gates.test.strip())
    if delegated_checks:
        sections.append(_gate_contract(gates, runner_owns_checks=True, file_only=file_only))

    state_file = worktree / "STATE.md"
    if state_file.exists():
        sections.append(
            "## Repository State (see STATE.md for details)\n\n"
            f"{state_file.read_text(encoding='utf-8').strip()[:3_500]}"
        )

    git_log = _recent_git_log(worktree)
    if git_log:
        sections.append(f"## Recent Commits\n\n```\n{git_log}\n```")

    if file_map := _file_map(worktree, issue):
        sections.append(f"## Files to check first\n\n```\n{file_map}\n```")

    sections.append(f"## GitHub Issue #{issue.number}: {issue.title}\n\n{issue.body.strip()}")

    if scope_limits:
        files, lines = scope_limits
        scope_check = (
            "The runner checks the edit size. "
            if file_only
            else "Check `git diff --stat` and untracked files before expanding the change. "
        )
        sections.append(
            f"Stay within {files} changed files and {lines} added or deleted lines, including "
            f"tests. {scope_check}"
            "If this issue needs broader changes, request a narrower slice."
        )
    if runner_owns_checks:
        sections.append(
            "Open files named in the ticket directly. Search only to locate unknown code, "
            "read focused ranges, and keep command output short."
        )
    else:
        sections.append(
            "Search for relevant symbols first, read focused ranges, and keep command output short."
        )
    if gates is not None and not delegated_checks:
        sections.append(_gate_contract(gates, runner_owns_checks=runner_owns_checks))

    if handoff_block.strip():
        sections.append(handoff_block.strip())

    query_path.parent.mkdir(parents=True, exist_ok=True)
    query_path.write_text("\n\n---\n\n".join(sections) + "\n", encoding="utf-8")
    return query_path


class IssueExecutor:
    """Strict linear pipeline: claim -> worktree -> implement -> gates -> review -> publish (S5)."""

    def __init__(
        self,
        *,
        config: RepoConfig,
        state: StateStore,
        gh: GitHubClient,
        worktrees: WorktreeManager,
        adapter: RunnerAdapter | None = None,
        reviewer: Reviewer | None = None,
        notifier: Notifier | None = None,
        gate_runner: Callable[..., GateResult] = run_gates,
    ) -> None:
        self.config = config
        self.state = state
        self.gh = gh
        self.worktrees = worktrees
        self.adapter = adapter or get_adapter(
            config.worker.engine, custom_command=config.worker.custom_command
        )
        self.reviewer = reviewer or Reviewer(config)
        self.notifier = notifier or Notifier(config.notifications, background=True)
        self.router = Router(config, state)
        self._gate_runner = gate_runner

    def _sync_progress(
        self, run_id: int, issue: Issue, stage: str, status: str, detail: str = ""
    ) -> None:
        self.state.update_checkpoint(run_id, stage, status, detail)
        run = self.state.get_run(run_id) or {}
        if self.config.notifications.github_progress_comment:
            body = format_github_progress_comment(
                issue.number,
                issue.title,
                self.state.get_checkpoints(run_id),
                run,
            )
            cid = self.gh.upsert_progress_comment(
                issue.number, body, comment_id=run.get("progress_comment_id")
            )
            if cid is not None and cid != run.get("progress_comment_id"):
                self.state.update_run(run_id, progress_comment_id=cid)
        if status in ("done", "failed"):
            self.notifier.send(
                "stage",
                format_stage_alert(
                    self.config.repo, issue.number, issue.title, stage, status, detail
                ),
            )

    def _escalate_needs_human(self, run_id: int, issue: Issue, stage: str, reason: str) -> int:
        if "Gateway draining" in reason:
            # A gateway draining for an update or restart is transient: return the issue to the
            # queue instead of parking it for a human. The issue budget still caps repeat work.
            self.state.update_run(run_id, status="requeued", error=reason)
            self._sync_progress(run_id, issue, stage, "failed", reason)
            self.gh.swap_labels(issue.number, add=["ready-for-agent"], remove=["in-progress"])
            self.gh.post_comment(
                issue.number, f"hermes-runner requeued this issue at `{stage}`: {reason}"
            )
            return run_id
        self.state.update_run(run_id, status="needs_human", error=reason)
        self._sync_progress(run_id, issue, stage, "failed", reason)
        self.gh.swap_labels(issue.number, add=["needs-human"], remove=["in-progress"])
        self.gh.post_comment(
            issue.number,
            f"hermes-runner escalated to `needs-human` at `{stage}`: {reason}\n"
            f"Worktree preserved at `.worktrees/issue-{issue.number}`.",
        )
        self.notifier.send(
            "needs_human",
            format_needs_human(self.config.repo, issue.number, issue.title, reason),
        )
        return run_id

    def _record_usage(
        self,
        issue: Issue,
        decision: RouteDecision,
        result: RunResult,
        *,
        stage: str = "hermes_implement",
        run_id: int | None = None,
    ) -> None:
        if result.has_token_usage or result.requests or result.provider_usage:
            provider = result.provider or decision.provider
            if provider == "github-copilot":
                provider = "copilot"
            model = result.model or (decision.model if provider == decision.provider else "")
            session_totals = None
            if run_id is not None:
                session_totals = {
                    column: getattr(result, field) for column, field in _SESSION_COUNTERS.items()
                }
                if not result.has_token_usage:
                    session_totals["session_total"] = None
                if result.cumulative_usage:
                    previous = self.state.get_run(run_id) or {}
                    delta = {}
                    for column, field in _SESSION_COUNTERS.items():
                        current = session_totals[column]
                        baseline = previous.get(column)
                        if current is None:
                            session_totals[column] = baseline
                            delta[field] = None
                        elif baseline is None and previous.get("session_total") is not None:
                            # A legacy run has no baseline for this counter. Seed it on first read.
                            delta[field] = None
                        else:
                            delta[field] = max(0, current - (baseline or 0))
                            session_totals[column] = max(current, baseline or 0)
                    delta["total_tokens"] = delta["total_tokens"] or 0
                    result = replace(result, **delta)
            result = result.with_provider_usage()
            self.state.record_usage(
                provider=provider,
                model=model,
                repo=self.config.repo,
                issue_number=issue.number,
                risk_tier=decision.risk_tier,
                uncached_tokens=result.uncached_tokens,
                total_tokens=result.total_tokens or 0,
                requests=result.requests or 0,
                is_free=(
                    model.endswith(":free")
                    or model == "openrouter/free"
                    or (run_id is not None and decision.is_free and provider == decision.provider)
                ),
                stage=stage,
                cache_read_tokens=result.cache_read_tokens,
                cache_write_tokens=result.cache_write_tokens,
                output_tokens=result.output_tokens,
                run_id=run_id,
                session_totals=session_totals,
            )

    def _remaining_tokens(self, issue_number: int) -> int | None:
        limit = self.config.quota.max_total_tokens_per_issue
        if limit is None:
            return None
        return max(0, limit - self.state.issue_total_tokens(self.config.repo, issue_number))

    def _budget_error(self, issue_number: int) -> str | None:
        if self._remaining_tokens(issue_number) == 0:
            limit = self.config.quota.max_total_tokens_per_issue
            return f"Issue token budget exhausted ({limit:,} total tokens)"
        return None

    def _park_over_budget(self, issue: Issue, reason: str) -> None:
        """Take an over-budget issue out of the queue once, so it never stalls silently."""
        used = self.state.issue_total_tokens(self.config.repo, issue.number)
        detail = f"{reason}; {used:,} used across earlier runs"
        self.gh.swap_labels(issue.number, add=["needs-human"], remove=["ready-for-agent"])
        self.gh.post_comment(
            issue.number,
            f"hermes-runner did not start this issue: {detail}.\n"
            "Raise `quota.max_total_tokens_per_issue` in `.hermes/repo.yaml` or split the "
            "issue, then re-add `ready-for-agent`.",
        )
        self.notifier.send(
            "needs_human",
            format_needs_human(self.config.repo, issue.number, issue.title, detail),
        )

    def _alert_stall(self, issue: Issue, kind: str, reason: str) -> None:
        """Tell a human once that a queued issue is waiting; it stays queued and retries."""
        if not self.state.claim_stall_alert(self.config.repo, f"issue-{issue.number}:{kind}"):
            return
        self.gh.post_comment(
            issue.number,
            f"hermes-runner is holding this issue: {reason}.\n"
            "It stays queued and retries every poll. See `docs/NEEDS_HUMAN.md`.",
        )
        self.notifier.send(
            "needs_human",
            format_needs_human(
                self.config.repo, issue.number, issue.title, f"Waiting (stays queued): {reason}"
            ),
        )

    def _make_adapter_cfg(
        self,
        worktree: Path,
        query_file: Path,
        decision: RouteDecision,
        usage_file: Path,
        run_id: int,
        *,
        issue_number: int,
        max_turns: int | None = None,
        stage: str = "hermes_implement",
    ) -> AdapterRunConfig:
        tier_cfg = self.config.models.tiers.get(decision.tier)
        turns = max_turns if max_turns is not None else (tier_cfg.max_turns if tier_cfg else 25)
        budget_s = tier_cfg.run_budget_seconds if tier_cfg else 900

        def scope_error() -> str | None:
            return self._scope_error(worktree, decision)

        return AdapterRunConfig(
            worktree=worktree,
            query_file=query_file,
            provider=decision.provider,
            model=decision.model,
            reasoning=decision.reasoning,
            max_turns=turns,
            run_budget_seconds=budget_s,
            usage_file=usage_file,
            profile=self.config.worker.profile,
            toolsets=list(self.config.worker.toolsets),
            skills=list(self.config.worker.skills),
            on_event=lambda detail: self.state.update_checkpoint(run_id, stage, "active", detail),
            scope_error=scope_error if decision.risk_tier != "high-risk" else None,
            remaining_tokens=self._remaining_tokens(issue_number),
        )

    @staticmethod
    def _unroutable_reason(res: RunResult) -> str | None:
        """Failures that say nothing about the issue: try the next model instead of a human."""
        if res.rate_limited:
            return "rate-limit"
        if (
            res.exit_code != 125
            and not res.timed_out
            and looks_model_unavailable(f"{res.error}\n{res.output}")
        ):
            return "stale model"
        return None

    def _scope_limits(self, decision: RouteDecision) -> tuple[int, int] | None:
        if decision.risk_tier == "high-risk":
            return None
        review = self.config.models.review
        return review.max_diff_files_standard, review.max_diff_lines_standard

    def _has_changes(self, worktree: Path) -> bool:
        _, _, files, _, _ = check_diff_guard(worktree, self.worktrees.base_ref(), "standard-risk")
        return files > 0

    def _scope_error(self, worktree: Path, decision: RouteDecision) -> str | None:
        limits = self._scope_limits(decision)
        if limits is None:
            return None
        files, lines = limits
        _, reason, actual_files, actual_lines, _ = check_diff_guard(
            worktree,
            self.worktrees.base_ref(),
            decision.risk_tier,
            max_files=files,
            max_lines=lines,
        )
        if reason == "oversized_diff":
            return (
                f"Diff guard tripped: {actual_files}/{files} files, "
                f"{actual_lines}/{lines} changed lines"
            )
        return None

    def _run_adapter_for_decision(
        self, decision: RouteDecision, acfg: AdapterRunConfig
    ) -> RunResult:
        if acfg.remaining_tokens == 0:
            return RunResult(ok=False, exit_code=125, error="Issue token budget exhausted")
        adapter = (
            get_adapter(decision.engine, custom_command=self.config.worker.custom_command)
            if decision.engine and decision.engine != self.adapter.name
            else self.adapter
        )
        acfg.usage_file.unlink(missing_ok=True)
        return self._check_worker_usage(adapter.run_once(acfg), acfg)

    def _resume_adapter(
        self,
        decision: RouteDecision,
        session_id: str,
        prompt: str,
        acfg: AdapterRunConfig,
    ) -> RunResult:
        if acfg.remaining_tokens == 0:
            return RunResult(ok=False, exit_code=125, error="Issue token budget exhausted")
        adapter = (
            get_adapter(decision.engine, custom_command=self.config.worker.custom_command)
            if decision.engine and decision.engine != self.adapter.name
            else self.adapter
        )
        acfg.usage_file.unlink(missing_ok=True)
        return self._check_worker_usage(adapter.resume(session_id, prompt, acfg), acfg)

    @staticmethod
    def _check_worker_usage(result: RunResult, config: AdapterRunConfig) -> RunResult:
        if (
            config.remaining_tokens is not None
            and result.ok
            and not result.with_provider_usage().has_token_usage
        ):
            return replace(
                result, ok=False, exit_code=125, error="Worker did not report token usage"
            )
        return result

    def _pause_for_decision(
        self, run_id: int, issue: Issue, session_id: str | None, question: str, options: list[str]
    ) -> int:
        self.state.update_run(
            run_id,
            status="awaiting_human",
            session_id=session_id,
            decision_question=question,
            decision_options_json=json.dumps(options),
        )
        self._sync_progress(
            run_id, issue, "hermes_implement", "active", f"awaiting human: {question}"
        )
        self.gh.swap_labels(issue.number, add=["awaiting-human"], remove=["in-progress"])
        msg = format_decision_prompt(self.config.repo, issue.number, issue.title, question, options)
        self.gh.post_comment(issue.number, msg)
        self.notifier.send("decision", msg)
        return run_id

    def _continue_from_gates(
        self,
        *,
        run_id: int,
        issue: Issue,
        worktree: Path,
        decision: RouteDecision,
        session_id: str | None,
        worker_output: str,
        estimated_tokens: int,
        temp_dir: Path,
    ) -> int:
        base_ref = self.worktrees.base_ref()
        query_file = temp_dir / "query.md"
        usage_file = temp_dir / "usage.json"
        runner_owns_checks = bool(self.config.worker.runner_owns_checks and self.config.gates.test)
        recheck = (
            "The runner will recheck the gates. Skip test and lint commands."
            if runner_owns_checks
            else "Re-verify after editing."
        )

        if reason := self._scope_error(worktree, decision):
            return self._escalate_needs_human(run_id, issue, "hermes_implement", reason)

        # Stage 4: Local gates and bounded repair attempts.
        self._sync_progress(run_id, issue, "local_gates", "active", "running local gates")
        gate_res = self._gate_runner(
            worktree,
            self.config.gates,
            tail_lines=self.config.worker.log_tail_lines,
        )

        repair_attempts = 0
        max_repairs = self.config.worker.test_fix_max_attempts
        fresh_repair = self.config.worker.fresh_gate_repairs
        while (
            not gate_res.passed and repair_attempts < max_repairs and (session_id or fresh_repair)
        ):
            previous_failure = (gate_res.failed_gate, gate_res.output_tail)
            previous_edits = _worktree_fingerprint(worktree)
            repair_attempts += 1
            self._sync_progress(
                run_id,
                issue,
                "local_gates",
                "active",
                f"repair {repair_attempts}/{max_repairs} ({gate_res.failed_gate})",
            )
            fix_prompt = (
                f"Local gate `{gate_res.failed_gate}` failed. "
                f"Fix the failures below. {recheck}\n\n"
                f"```\n{gate_res.output_tail}\n```"
            )
            repair_query = query_file
            if fresh_repair:
                repair_query = temp_dir / "gate-repair.md"
                handoff = build_handoff(
                    reason=f"Local gate `{gate_res.failed_gate}` failed",
                    worktree_path=worktree,
                    base_ref=base_ref,
                    gate_output=gate_res.output_tail,
                )
                repair_query.write_text(
                    f"{_worktree_instruction(worktree)}\n\n"
                    "Repair the edits already on disk. Follow the acceptance criteria and the "
                    "runner's failure output. Correct any test expectation added by the worker "
                    "that contradicts the ticket. Preserve the gate and existing coverage. "
                    "Make the smallest fix, then exit with a short ---PR_SUMMARY---. "
                    f"{recheck}\n\n"
                    f"## Issue #{issue.number}: {issue.title}\n\n{issue.body.strip()}\n\n"
                    f"{handoff}\n",
                    encoding="utf-8",
                )
            acfg = self._make_adapter_cfg(
                worktree,
                repair_query,
                decision,
                usage_file,
                run_id,
                issue_number=issue.number,
                max_turns=self.config.worker.test_fix_max_turns,
                stage="local_gates",
            )
            if fresh_repair:
                res = self._run_adapter_for_decision(decision, acfg)
                session_id = res.session_id
                self.state.update_run(run_id, session_id=session_id)
            else:
                assert session_id
                res = self._resume_adapter(decision, session_id, fix_prompt, acfg)
            self._record_usage(issue, decision, res, stage="local_gates", run_id=run_id)
            if not res.ok and not res.turns_exhausted and (res.timed_out or res.exit_code == 125):
                return self._escalate_needs_human(run_id, issue, "local_gates", res.error)
            if reason := self._scope_error(worktree, decision):
                return self._escalate_needs_human(run_id, issue, "local_gates", reason)
            if res.output:
                worker_output = res.output
            gate_res = self._gate_runner(
                worktree,
                self.config.gates,
                tail_lines=self.config.worker.log_tail_lines,
            )
            if res.turns_exhausted:
                # A stopped agent may have finished writing the fix before its final answer.
                break
            if (
                not gate_res.passed
                and previous_failure == (gate_res.failed_gate, gate_res.output_tail)
                and previous_edits is not None
                and previous_edits == _worktree_fingerprint(worktree)
            ):
                break

        # Free -> paid one-time escalation with ~300-tok HANDOFF (B3, W4)
        if not gate_res.passed and decision.is_free:
            if reason := self._budget_error(issue.number):
                return self._escalate_needs_human(run_id, issue, "local_gates", reason)
            escalated = self.router.next_escalation(decision, estimated_tokens)
            if escalated is not None:
                handoff = build_handoff(
                    reason=(
                        f"local gate `{gate_res.failed_gate}` failed on "
                        f"{decision.provider}/{decision.model}"
                    ),
                    worktree_path=worktree,
                    base_ref=base_ref,
                    gate_output=gate_res.output_tail,
                    remaining_work=(
                        f"Fix failing `{gate_res.failed_gate}` gate "
                        "and meet all acceptance criteria."
                    ),
                )
                build_query_file(
                    worktree,
                    issue,
                    query_file,
                    handoff_block=handoff,
                    scope_limits=self._scope_limits(escalated),
                    gates=self.config.gates,
                    runner_owns_checks=self.config.worker.runner_owns_checks,
                    file_only=self.config.worker.toolsets == ["file"],
                )
                decision = escalated
                self.state.update_run(
                    run_id,
                    provider=decision.provider,
                    model=decision.model,
                    tier=decision.tier,
                    attempt_count=2,
                )
                self._sync_progress(
                    run_id,
                    issue,
                    "local_gates",
                    "active",
                    f"escalated to {decision.provider}/{decision.model}",
                )
                acfg = self._make_adapter_cfg(
                    worktree,
                    query_file,
                    decision,
                    usage_file,
                    run_id,
                    issue_number=issue.number,
                    stage="local_gates",
                )
                esc_res = self._run_adapter_for_decision(decision, acfg)
                self._record_usage(issue, decision, esc_res, stage="local_gates", run_id=run_id)
                if not esc_res.ok:
                    return self._escalate_needs_human(
                        run_id,
                        issue,
                        "local_gates",
                        esc_res.error or f"worker exited with code {esc_res.exit_code}",
                    )
                session_id = esc_res.session_id
                self.state.update_run(run_id, session_id=session_id)
                if esc_res.output:
                    worker_output = esc_res.output
                if reason := self._scope_error(worktree, decision):
                    return self._escalate_needs_human(run_id, issue, "local_gates", reason)
                gate_res = self._gate_runner(
                    worktree,
                    self.config.gates,
                    tail_lines=self.config.worker.log_tail_lines,
                )

        if not gate_res.passed:
            return self._escalate_needs_human(
                run_id,
                issue,
                "local_gates",
                f"Gate `{gate_res.failed_gate}` failed after retries",
            )
        if reason := self._scope_error(worktree, decision):
            return self._escalate_needs_human(run_id, issue, "local_gates", reason)
        self._sync_progress(run_id, issue, "local_gates", "done", gate_res.summary_line())

        # Commit changes before diff-based review so `git diff base...HEAD` sees everything
        branch = self.worktrees.branch_name(issue.number)
        self.worktrees.commit_if_dirty(worktree, f"Implement #{issue.number}: {issue.title}")

        # Stage 5: Fresh review (S3, S5, T3, M1, W3)
        self._sync_progress(run_id, issue, "fresh_review", "active", "running fresh review")

        def record_review_usage(usage: RunResult) -> None:
            self._record_usage(issue, decision, usage, stage="fresh_review")

        budgeted = self.config.quota.max_total_tokens_per_issue is not None
        rev_res = self.reviewer.review(
            worktree,
            base_ref,
            issue,
            tier=decision.tier,
            risk_tier=decision.risk_tier,
            remaining_tokens=(lambda: self._remaining_tokens(issue.number)) if budgeted else None,
            on_usage=record_review_usage if budgeted else None,
        )
        if not budgeted:
            for usage in rev_res.usage:
                record_review_usage(usage)
        if rev_res.verdict not in ("PASS", "FAIL"):
            return self._escalate_needs_human(
                run_id,
                issue,
                "fresh_review",
                rev_res.escalate_reason or "Fresh review could not finish",
            )

        if rev_res.verdict == "FAIL":
            block_lines = format_blocking_findings(rev_res.findings)
            if not session_id or not block_lines:
                return self._escalate_needs_human(
                    run_id, issue, "fresh_review", "Review failed with no resumable session"
                )
            self._sync_progress(
                run_id,
                issue,
                "fresh_review",
                "active",
                f"applying 1 review repair pass ({len(rev_res.blocking_findings)} blockers)",
            )
            repair_prompt = f"Fix ONLY these blocking review findings. {recheck}\n{block_lines}"
            acfg = self._make_adapter_cfg(
                worktree,
                query_file,
                decision,
                usage_file,
                run_id,
                issue_number=issue.number,
                max_turns=self.config.worker.review_fix_max_turns,
                stage="fresh_review",
            )
            rep_res = self._resume_adapter(decision, session_id, repair_prompt, acfg)
            self._record_usage(issue, decision, rep_res, stage="fresh_review", run_id=run_id)
            if not rep_res.ok and not rep_res.turns_exhausted:
                return self._escalate_needs_human(
                    run_id,
                    issue,
                    "fresh_review",
                    rep_res.error or f"review repair exited with code {rep_res.exit_code}",
                )
            if rep_res.output:
                worker_output = rep_res.output

            # Strict linear S5: 1 final gates check after review fix, NEVER re-review
            final_gates = self._gate_runner(
                worktree,
                self.config.gates,
                tail_lines=self.config.worker.log_tail_lines,
            )
            if not final_gates.passed:
                return self._escalate_needs_human(
                    run_id,
                    issue,
                    "fresh_review",
                    f"Final gates failed after review repair ({final_gates.failed_gate})",
                )
            if not rep_res.ok:
                # Green gates alone cannot establish that a blocking review finding is resolved.
                return self._escalate_needs_human(
                    run_id,
                    issue,
                    "fresh_review",
                    f"Final gates passed, but review repair was incomplete ({rep_res.error})",
                )
            if reason := self._scope_error(worktree, decision):
                return self._escalate_needs_human(run_id, issue, "fresh_review", reason)
            gate_res = final_gates
            self._sync_progress(run_id, issue, "fresh_review", "done", "repaired + gates green")
        else:
            detail = rev_res.skipped_reason or f"PASS ({rev_res.engine_used})"
            self._sync_progress(run_id, issue, "fresh_review", "done", detail)

        # Stage 6: Publish PR (X4, M2)
        self._sync_progress(run_id, issue, "publish_pr", "active", f"pushing {branch}")
        self.worktrees.commit_if_dirty(worktree, f"Address review for #{issue.number}")
        try:
            self.worktrees.push(worktree, branch)
        except SecurityGuardError as exc:
            return self._escalate_needs_human(run_id, issue, "publish_pr", str(exc))

        pr_summary = extract_pr_summary(worker_output)
        pr_body = format_pr_body(
            issue.number,
            pr_summary,
            gate_res.summary_line(),
            rev_res.verdict,
            f"{decision.provider}/{decision.model}",
        )
        pr_url = self.gh.create_pr(
            head=branch,
            base=self.config.default_branch,
            title=f"#{issue.number}: {issue.title}",
            body=pr_body,
            draft=self.config.merge_policy == "human-draft",
        )
        self.state.update_run(run_id, pr_url=pr_url, status="pr_opened")
        self.gh.swap_labels(issue.number, remove=["in-progress", "awaiting-human"])
        self._sync_progress(run_id, issue, "publish_pr", "done", pr_url)

        # Stage 7: Finalize
        self._sync_progress(
            run_id, issue, "finalize", "done", f"merge_policy={self.config.merge_policy}"
        )
        self.notifier.send(
            "pr_opened",
            format_pr_opened(self.config.repo, issue.number, issue.title, pr_url),
        )
        return run_id

    def run_issue(self, issue: Issue, *, overrides: dict[int, str] | None = None) -> int:
        """Run a full 1:1 isolated issue session from claim through PR (O1, S5)."""
        if reason := self._budget_error(issue.number):
            self._park_over_budget(issue, reason)
            raise RuntimeError(reason)
        worktree = self.worktrees.worktree_path(issue.number)
        if session := active_worktree_session(self.config.worker.profile, worktree):
            reason = f"Hermes session {session} is still active in {worktree}"
            self._alert_stall(issue, "session", reason)
            raise RuntimeError(reason)
        tier, risk_tier = classify_issue(issue, overrides=overrides)
        estimated = estimate_issue_tokens(issue, risk_tier, self.state, self.config.repo)
        decision = self.router.select_model(tier, estimated, risk_tier=risk_tier)
        if decision is None:
            reason = f"No eligible provider under 80% cap for tier '{tier}'"
            self._alert_stall(issue, "provider", reason)
            raise RuntimeError(reason)
        self.state.clear_stall_alerts(self.config.repo, issue.number)

        branch = self.worktrees.branch_name(issue.number)
        wt_path = self.worktrees.worktree_path(issue.number)
        run_id = self.state.create_run(
            repo=self.config.repo,
            issue_number=issue.number,
            title=issue.title,
            tier=decision.tier,
            risk_tier=decision.risk_tier,
            provider=decision.provider,
            model=decision.model,
            pid=os.getpid(),
            branch=branch,
            worktree_path=str(wt_path),
        )

        # Stage 1: Claim
        self._sync_progress(run_id, issue, "claim_and_baseline", "active", "claiming issue")
        self.gh.swap_labels(issue.number, add=["in-progress"], remove=["ready-for-agent"])
        self._sync_progress(
            run_id, issue, "claim_and_baseline", "done", f"{decision.provider}/{decision.model}"
        )

        # Stage 2: Worktree
        self._sync_progress(run_id, issue, "worktree", "active", f"creating {branch}")
        worktree = self.worktrees.create_or_reset(issue.number)
        # A saved earlier run (tag hermes/resume/issue-N) is continued, never redone from scratch.
        resumed = self.worktrees.apply_resume_point(issue.number, worktree)
        resume_handoff = (
            build_handoff(
                reason=(
                    f"Continuing an earlier run's work (resume point {resumed}). Its edits are "
                    "already applied below: build on them, do not restart from scratch."
                ),
                worktree_path=worktree,
                base_ref=self.worktrees.base_ref(),
            )
            if resumed
            else ""
        )
        self._sync_progress(
            run_id,
            issue,
            "worktree",
            "done",
            f"{worktree} (resumed from {resumed})" if resumed else str(worktree),
        )

        # Stage 3: Implement
        with tempfile.TemporaryDirectory(prefix=f"hermes-issue-{issue.number}-") as td:
            temp_dir = Path(td)
            query_file = build_query_file(
                worktree,
                issue,
                temp_dir / "query.md",
                handoff_block=resume_handoff,
                scope_limits=self._scope_limits(decision),
                gates=self.config.gates,
                runner_owns_checks=self.config.worker.runner_owns_checks,
                file_only=self.config.worker.toolsets == ["file"],
            )
            usage_file = temp_dir / "usage.json"

            self._sync_progress(
                run_id,
                issue,
                "hermes_implement",
                "active",
                f"{decision.provider}/{decision.model}",
            )
            acfg = self._make_adapter_cfg(
                worktree, query_file, decision, usage_file, run_id, issue_number=issue.number
            )
            res = self._run_adapter_for_decision(decision, acfg)
            self._record_usage(issue, decision, res, run_id=run_id)

            # Walk the chain past 429s and dead models with a ~300-tok HANDOFF (S2, W4, B2).
            tried = {(decision.provider, decision.model)}
            while not res.ok and (unroutable := self._unroutable_reason(res)):
                if reason := self._budget_error(issue.number):
                    return self._escalate_needs_human(run_id, issue, "hermes_implement", reason)
                if unroutable == "rate-limit":
                    handle_429(
                        decision.provider,
                        decision.model,
                        self.state,
                        window_hours=self.config.quota.window_hours,
                    )
                else:
                    self.state.set_cooldown(
                        decision.provider,
                        decision.model,
                        _STALE_MODEL_COOLDOWN_S,
                        reason=f"stale model: {(res.output or res.error)[-160:]}",
                    )
                fallback = self.router.select_model(
                    decision.tier, estimated, risk_tier=decision.risk_tier, exclude=tried
                )
                if fallback is None:
                    return self._escalate_needs_human(
                        run_id,
                        issue,
                        "hermes_implement",
                        f"{unroutable} on {decision.provider}/{decision.model} (no fallback)",
                    )
                tried.add((fallback.provider, fallback.model))
                handoff = build_handoff(
                    reason=f"{unroutable} on {decision.provider}/{decision.model}",
                    worktree_path=worktree,
                    base_ref=self.worktrees.base_ref(),
                )
                build_query_file(
                    worktree,
                    issue,
                    query_file,
                    handoff_block=handoff,
                    scope_limits=self._scope_limits(fallback),
                    gates=self.config.gates,
                    runner_owns_checks=self.config.worker.runner_owns_checks,
                    file_only=self.config.worker.toolsets == ["file"],
                )
                decision = fallback
                self.state.update_run(
                    run_id,
                    provider=decision.provider,
                    model=decision.model,
                    attempt_count=len(tried),
                )
                acfg = self._make_adapter_cfg(
                    worktree, query_file, decision, usage_file, run_id, issue_number=issue.number
                )
                res = self._run_adapter_for_decision(decision, acfg)
                self._record_usage(issue, decision, res, run_id=run_id)

            if res.session_id:
                self.state.update_run(run_id, session_id=res.session_id)

            # Out of turns with work on disk: let the gate-repair loop finish it (runs 17, 19).
            out_of_turns = (
                not res.ok
                and res.turns_exhausted
                and bool(res.session_id)
                and self._has_changes(worktree)
            )
            if not res.ok and not out_of_turns:
                return self._escalate_needs_human(
                    run_id,
                    issue,
                    "hermes_implement",
                    res.error or f"worker exited with code {res.exit_code}",
                )

            # Check for structured ---DECISION_NEEDED--- pause (D2)
            decision_needed = extract_decision_needed(res.output)
            if decision_needed is not None:
                question, options = decision_needed
                return self._pause_for_decision(run_id, issue, res.session_id, question, options)

            self._sync_progress(
                run_id,
                issue,
                "hermes_implement",
                "done",
                "out of turns; handing partial work to gate repair"
                if out_of_turns
                else "implementation complete",
            )
            return self._continue_from_gates(
                run_id=run_id,
                issue=issue,
                worktree=worktree,
                decision=decision,
                session_id=res.session_id,
                worker_output=res.output,
                estimated_tokens=estimated,
                temp_dir=temp_dir,
            )

    def resume_decision(self, run_id: int, issue: Issue, choice: str) -> int:
        """Resume an awaiting_human run after receiving WhatsApp or GitHub /decide reply (D3)."""
        run = self.state.get_run(run_id)
        if not run or run["status"] != "awaiting_human":
            raise ValueError(f"Run {run_id} is not awaiting_human")
        if reason := self._budget_error(issue.number):
            raise RuntimeError(reason)
        session_id = run.get("session_id")
        if not session_id:
            raise ValueError(f"Run {run_id} has no saved session_id to resume")

        worktree = Path(str(run["worktree_path"]))
        if session := active_worktree_session(self.config.worker.profile, worktree):
            raise RuntimeError(f"Hermes session {session} is still active in {worktree}")
        tier = str(run["tier"])
        provider = str(run["provider"])
        model = str(run["model"])
        tier_config = self.config.models.tiers.get(tier)
        spec = (
            next((s for s in tier_config.chain if (s.provider, s.model) == (provider, model)), None)
            if tier_config
            else None
        )
        decision = RouteDecision(
            tier=tier,
            risk_tier=str(run["risk_tier"]),
            provider=provider,
            model=model,
            reasoning=spec.reasoning if spec else "medium",
            is_free=spec.is_free if spec else model.endswith(":free") or model == "openrouter/free",
            engine=(spec.engine if spec else None) or ("agy" if provider == "agy" else None),
        )
        estimated = estimate_issue_tokens(issue, decision.risk_tier, self.state, self.config.repo)

        self.state.update_run(run_id, status="running", pid=os.getpid())
        self.gh.swap_labels(issue.number, add=["in-progress"], remove=["awaiting-human"])
        self._sync_progress(
            run_id, issue, "hermes_implement", "active", f"resumed with choice: {choice}"
        )

        with tempfile.TemporaryDirectory(prefix=f"hermes-resume-{issue.number}-") as td:
            temp_dir = Path(td)
            query_file = temp_dir / "query.md"
            usage_file = temp_dir / "usage.json"
            acfg = self._make_adapter_cfg(
                worktree, query_file, decision, usage_file, run_id, issue_number=issue.number
            )
            res = self._resume_adapter(
                decision,
                str(session_id),
                f"Human decision selected: {choice}\n"
                "Proceed with implementation and emit ---PR_SUMMARY--- when done.",
                acfg,
            )
            self._record_usage(issue, decision, res, run_id=run_id)
            if not res.ok:
                return self._escalate_needs_human(
                    run_id,
                    issue,
                    "hermes_implement",
                    res.error or f"resumed session failed ({res.exit_code})",
                )
            self._sync_progress(
                run_id, issue, "hermes_implement", "done", "resumed implementation complete"
            )
            return self._continue_from_gates(
                run_id=run_id,
                issue=issue,
                worktree=worktree,
                decision=decision,
                session_id=res.session_id or str(session_id),
                worker_output=res.output,
                estimated_tokens=estimated,
                temp_dir=temp_dir,
            )
