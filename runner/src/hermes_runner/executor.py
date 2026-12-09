"""Linear 1:1 issue executor with static->dynamic query, decision pause, and escalation."""

from __future__ import annotations

import json
import os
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

_FALLBACK_PROMPT = """\
Follow TDD (red -> green at public seams) and Ponytail minimalism (smallest diff, reuse first).
Do not read lockfiles, .venv, node_modules, dist, or files >50 KB whole; use targeted ranges.
If blocked by ambiguity, emit ---DECISION_NEEDED--- with Question + numbered options and exit.
Otherwise end with a compact fenced ---PR_SUMMARY--- block (Summary, Evidence, Merge Danger).
"""


def _recent_git_log(worktree: Path, limit: int = 10) -> str:
    res = subprocess.run(
        ["git", "log", "-n", str(limit), "--oneline"],
        cwd=worktree,
        shell=False,
        capture_output=True,
        text=True,
        check=False,
    )
    return res.stdout.strip() if res.returncode == 0 else ""


def _file_map(worktree: Path, limit: int = 80) -> str:
    """Tracked files (0 tokens) so the worker skips directory-by-directory exploration turns."""
    res = subprocess.run(
        ["git", "ls-files"], cwd=worktree, shell=False, capture_output=True, text=True, check=False
    )
    files = res.stdout.split() if res.returncode == 0 else []
    if len(files) > limit:
        return "\n".join([*files[:limit], f"... ({len(files) - limit} more; search, don't list)"])
    return "\n".join(files)


def _gate_contract(gates: GatesConfig) -> str:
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


def build_query_file(
    worktree: Path,
    issue: Issue,
    query_path: Path,
    *,
    handoff_block: str = "",
    scope_limits: tuple[int, int] | None = None,
    gates: GatesConfig | None = None,
) -> Path:
    """Build static -> dynamic --query-file without AGENTS.md duplication or timestamps (T4)."""
    sections: list[str] = []

    prompt_file = worktree / ".hermes" / "PROMPT.md"
    if prompt_file.exists():
        sections.append(prompt_file.read_text(encoding="utf-8").strip())
    else:
        sections.append(_FALLBACK_PROMPT.strip())

    state_file = worktree / "STATE.md"
    if state_file.exists():
        sections.append(
            f"## Repository State (STATE.md)\n\n{state_file.read_text(encoding='utf-8').strip()}"
        )

    git_log = _recent_git_log(worktree, limit=10)
    if git_log:
        sections.append(f"## Recent Commits\n\n```\n{git_log}\n```")

    if file_map := _file_map(worktree):
        sections.append(f"## Files (git ls-files)\n\n```\n{file_map}\n```")

    sections.append(f"## GitHub Issue #{issue.number}: {issue.title}\n\n{issue.body.strip()}")

    if scope_limits:
        files, lines = scope_limits
        sections.append(
            f"Stay within {files} changed files and {lines} added or deleted lines, including "
            "tests. Check `git diff --stat` and untracked files before expanding the change. "
            "If this issue needs broader changes, request a narrower slice."
        )
    sections.append(
        "Search for relevant symbols first, read focused ranges, and keep command output short."
    )
    if gates is not None:
        sections.append(_gate_contract(gates))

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
    ) -> None:
        if result.uncached_tokens or result.total_tokens or result.requests:
            provider = result.provider or decision.provider
            if provider == "github-copilot":
                provider = "copilot"
            self.state.record_usage(
                provider=provider,
                model=result.model or (decision.model if provider == decision.provider else ""),
                repo=self.config.repo,
                issue_number=issue.number,
                risk_tier=decision.risk_tier,
                uncached_tokens=result.uncached_tokens,
                total_tokens=result.total_tokens,
                requests=result.requests,
                is_free=decision.is_free and provider == decision.provider,
                stage=stage,
            )

    def _make_adapter_cfg(
        self,
        worktree: Path,
        query_file: Path,
        decision: RouteDecision,
        usage_file: Path,
        run_id: int,
        *,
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
        )

    @staticmethod
    def _unroutable_reason(res: RunResult) -> str | None:
        """Failures that say nothing about the issue: try the next model instead of a human."""
        if res.rate_limited:
            return "rate-limit"
        if not res.timed_out and looks_model_unavailable(f"{res.error}\n{res.output}"):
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
        self, decision: RouteDecision, acfg: AdapterRunConfig, *, run_id: int
    ) -> RunResult:
        adapter = (
            get_adapter(decision.engine, custom_command=self.config.worker.custom_command)
            if decision.engine and decision.engine != self.adapter.name
            else self.adapter
        )
        acfg.usage_file.unlink(missing_ok=True)
        return self._session_call_usage(run_id, adapter.run_once(acfg))

    def _resume_adapter(
        self,
        decision: RouteDecision,
        session_id: str,
        prompt: str,
        acfg: AdapterRunConfig,
        *,
        run_id: int,
    ) -> RunResult:
        adapter = (
            get_adapter(decision.engine, custom_command=self.config.worker.custom_command)
            if decision.engine and decision.engine != self.adapter.name
            else self.adapter
        )
        acfg.usage_file.unlink(missing_ok=True)
        return self._session_call_usage(run_id, adapter.resume(session_id, prompt, acfg))

    def _session_call_usage(self, run_id: int, res: RunResult) -> RunResult:
        """This call's own spend; remember the session's running totals for the next resume."""
        call = res
        if res.cumulative_usage:
            run = self.state.get_run(run_id) or {}
            prev_uncached = run.get("session_uncached") or 0
            call = replace(
                res,
                uncached_tokens=(
                    None
                    if res.uncached_tokens is None
                    else max(0, res.uncached_tokens - prev_uncached)
                ),
                total_tokens=max(0, res.total_tokens - (run.get("session_total") or 0)),
                cumulative_usage=False,
            )
        self.state.update_run(
            run_id, session_uncached=res.uncached_tokens, session_total=res.total_tokens
        )
        return call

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

        if reason := self._scope_error(worktree, decision):
            return self._escalate_needs_human(run_id, issue, "hermes_implement", reason)

        # Stage 4: Local gates (0-token auto_fix + up to 2 repair turns @ max_turns=8)
        self._sync_progress(run_id, issue, "local_gates", "active", "running local gates")
        gate_res = self._gate_runner(
            worktree,
            self.config.gates,
            tail_lines=self.config.worker.log_tail_lines,
        )

        repair_attempts = 0
        while not gate_res.passed and repair_attempts < 2 and session_id:
            repair_attempts += 1
            self._sync_progress(
                run_id,
                issue,
                "local_gates",
                "active",
                f"repair {repair_attempts}/2 ({gate_res.failed_gate})",
            )
            fix_prompt = (
                f"Local gate `{gate_res.failed_gate}` failed. "
                f"Fix the failures below and re-verify.\n\n"
                f"```\n{gate_res.output_tail}\n```"
            )
            acfg = self._make_adapter_cfg(
                worktree,
                query_file,
                decision,
                usage_file,
                run_id,
                max_turns=self.config.worker.test_fix_max_turns,
                stage="local_gates",
            )
            res = self._resume_adapter(decision, session_id, fix_prompt, acfg, run_id=run_id)
            self._record_usage(issue, decision, res, stage="local_gates")
            if not res.ok and (res.timed_out or res.exit_code == 125):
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

        # Free -> paid one-time escalation with ~300-tok HANDOFF (B3, W4)
        if not gate_res.passed and decision.is_free:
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
                    worktree, query_file, decision, usage_file, run_id, stage="local_gates"
                )
                esc_res = self._run_adapter_for_decision(decision, acfg, run_id=run_id)
                self._record_usage(issue, decision, esc_res, stage="local_gates")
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
        rev_res = self.reviewer.review(
            worktree,
            base_ref,
            issue,
            tier=decision.tier,
            risk_tier=decision.risk_tier,
        )
        for usage in rev_res.usage:
            self._record_usage(issue, decision, usage, stage="fresh_review")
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
            repair_prompt = (
                "Fix ONLY these blocking review findings, then re-verify tests/lint:\n"
                f"{block_lines}"
            )
            acfg = self._make_adapter_cfg(
                worktree,
                query_file,
                decision,
                usage_file,
                run_id,
                max_turns=self.config.worker.review_fix_max_turns,
                stage="fresh_review",
            )
            rep_res = self._resume_adapter(decision, session_id, repair_prompt, acfg, run_id=run_id)
            self._record_usage(issue, decision, rep_res, stage="fresh_review")
            if not rep_res.ok:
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
            if reason := self._scope_error(worktree, decision):
                return self._escalate_needs_human(run_id, issue, "fresh_review", reason)
            gate_res = final_gates
            self._sync_progress(run_id, issue, "fresh_review", "done", "repaired + gates green")
        else:
            detail = rev_res.skipped_reason or f"PASS ({rev_res.engine_used})"
            self._sync_progress(run_id, issue, "fresh_review", "done", detail)

        # Stage 6: Publish Draft PR (X4, M2)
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
        """Run a full 1:1 isolated issue session from claim through Draft PR (O1, S5)."""
        tier, risk_tier = classify_issue(issue, overrides=overrides)
        estimated = estimate_issue_tokens(issue, risk_tier, self.state, self.config.repo)
        decision = self.router.select_model(tier, estimated, risk_tier=risk_tier)
        if decision is None:
            raise RuntimeError(f"No eligible provider under 80% cap for tier '{tier}'")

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
            )
            usage_file = temp_dir / "usage.json"

            self._sync_progress(
                run_id,
                issue,
                "hermes_implement",
                "active",
                f"{decision.provider}/{decision.model}",
            )
            acfg = self._make_adapter_cfg(worktree, query_file, decision, usage_file, run_id)
            res = self._run_adapter_for_decision(decision, acfg, run_id=run_id)
            self._record_usage(issue, decision, res)

            # Walk the chain past 429s and dead models with a ~300-tok HANDOFF (S2, W4, B2).
            tried = {(decision.provider, decision.model)}
            while not res.ok and (unroutable := self._unroutable_reason(res)):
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
                )
                decision = fallback
                self.state.update_run(
                    run_id,
                    provider=decision.provider,
                    model=decision.model,
                    attempt_count=len(tried),
                )
                acfg = self._make_adapter_cfg(worktree, query_file, decision, usage_file, run_id)
                res = self._run_adapter_for_decision(decision, acfg, run_id=run_id)
                self._record_usage(issue, decision, res)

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
        session_id = run.get("session_id")
        if not session_id:
            raise ValueError(f"Run {run_id} has no saved session_id to resume")

        worktree = Path(str(run["worktree_path"]))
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
            acfg = self._make_adapter_cfg(worktree, query_file, decision, usage_file, run_id)
            res = self._resume_adapter(
                decision,
                str(session_id),
                f"Human decision selected: {choice}\n"
                "Proceed with implementation and emit ---PR_SUMMARY--- when done.",
                acfg,
                run_id=run_id,
            )
            self._record_usage(issue, decision, res)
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
