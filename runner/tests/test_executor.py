"""Tests for query builder, linear executor, decision pause/resume, and escalation."""

from __future__ import annotations

import dataclasses
import json
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from hermes_runner.adapters.base import AdapterRunConfig, RunResult, usage_fields
from hermes_runner.config import (
    GatesConfig,
    ModelsConfig,
    ModelSpec,
    NotificationsConfig,
    ProviderQuotaConfig,
    QuotaConfig,
    RepoConfig,
    TierConfig,
    WorkerConfig,
)
from hermes_runner.executor import IssueExecutor, build_query_file
from hermes_runner.gates import GateResult
from hermes_runner.github import Issue
from hermes_runner.notify import Notifier
from hermes_runner.reviewer import Finding, Reviewer, ReviewResult
from hermes_runner.state import StateStore
from hermes_runner.templates import (
    extract_decision_needed,
    extract_pr_summary,
    format_pr_body,
)
from hermes_runner.worktree import WorktreeManager


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def _setup_repo(tmp_path: Path) -> Path:
    bare = tmp_path / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-b", "main")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "AGENTS.md").write_text("UNIQUE_AGENTS_SENTINEL_DO_NOT_DUPLICATE\n", encoding="utf-8")
    (repo / "STATE.md").write_text("# State\n- Active seam: core\n", encoding="utf-8")
    (repo / ".hermes").mkdir()
    (repo / ".hermes" / "PROMPT.md").write_text("STATIC_PROMPT_RULES\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial commit")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-u", "origin", "main")
    return repo


def _make_config() -> RepoConfig:
    return RepoConfig(
        repo="acme/demo",
        default_branch="main",
        gates=GatesConfig(test="pytest"),
        notifications=NotificationsConfig(enabled=False, github_progress_comment=True),
        quota=QuotaConfig(
            providers={
                "openrouter": ProviderQuotaConfig(5_000_000, max_free_requests_per_day=100),
                "copilot": ProviderQuotaConfig(2_000_000),
            }
        ),
        worker=WorkerConfig(test_fix_max_turns=8, review_fix_max_turns=10),
        models=ModelsConfig(
            tiers={
                "standard": TierConfig(
                    max_turns=25,
                    run_budget_seconds=900,
                    chain=[
                        ModelSpec("openrouter", "qwen/qwen3-coder:free", "medium"),
                        ModelSpec("copilot", "auto", "medium"),
                    ],
                ),
                "fast": TierConfig(
                    max_turns=15,
                    run_budget_seconds=600,
                    chain=[
                        ModelSpec("openrouter", "qwen/qwen3-coder:free", "low"),
                        ModelSpec("copilot", "auto", "low"),
                    ],
                ),
            }
        ),
    )


class FakeGH:
    def __init__(self) -> None:
        self.swaps: list[tuple[int, list[str], list[str]]] = []
        self.comments: list[tuple[int, str]] = []
        self.prs: list[dict[str, str]] = []
        self.progress_updates: int = 0

    def swap_labels(
        self, issue_number: int, *, add: list[str] = (), remove: list[str] = ()
    ) -> None:
        self.swaps.append((issue_number, list(add), list(remove)))

    def post_comment(self, issue_number: int, body: str) -> int:
        self.comments.append((issue_number, body))
        return 100

    def upsert_progress_comment(
        self, issue_number: int, body: str, *, comment_id: int | None = None
    ) -> int:
        self.progress_updates += 1
        return comment_id or 200

    def create_pr(self, *, head: str, base: str, title: str, body: str, draft: bool) -> str:
        self.prs.append({"head": head, "base": base, "title": title, "body": body, "draft": draft})
        return "https://github.com/acme/demo/pull/42"


def test_build_query_file_static_to_dynamic_and_no_agents_duplication(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    issue = Issue(7, "Build widget", "## What to build\nWidget code", ["standard-risk"], "me")
    qf = build_query_file(repo, issue, tmp_path / "query.md")
    text = qf.read_text(encoding="utf-8")

    assert "UNIQUE_AGENTS_SENTINEL_DO_NOT_DUPLICATE" not in text
    p_idx = text.index("STATIC_PROMPT_RULES")
    s_idx = text.index("Active seam: core")
    g_idx = text.index("initial commit")
    i_idx = text.index("Build widget")
    assert p_idx < s_idx < g_idx < i_idx


def test_build_query_file_gives_file_map_and_runner_gate_contract(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    issue = Issue(7, "Build widget", "Widget", ["standard-risk"], "me")
    gates = GatesConfig(auto_fix=["ruff format ."], test="pytest -q", lint="ruff check .")
    text = build_query_file(repo, issue, tmp_path / "q.md", gates=gates).read_text("utf-8")

    # 0-token file map replaces the worker's directory-by-directory exploration turns.
    assert "## Files" in text and "STATE.md" in text and ".hermes/PROMPT.md" in text
    # The worker must know the runner re-runs these, so it stops self-verifying.
    assert "ruff format ." in text and "ruff check ." in text
    assert "batch independent tool calls" in text


def test_runner_owned_checks_keep_gate_commands_out_of_the_worker_prompt(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    issue = Issue(7, "Build widget", "Widget", ["standard-risk"], "me")
    gates = GatesConfig(test="pytest -q", lint="ruff check .", auto_fix=["ruff format ."])

    text = build_query_file(
        repo,
        issue,
        tmp_path / "worker.md",
        gates=gates,
        scope_limits=(5, 100),
        runner_owns_checks=True,
        file_only=True,
    ).read_text("utf-8")

    assert "The runner runs all tests and lint after you exit." in text
    assert "one assistant response with a parallel patch call for each file to edit" in text
    assert "including the regression tests for behavior changes" in text
    assert "The terminal is unavailable" in text and "git diff --stat" not in text
    assert text.index("## Verification for this issue") < text.index("## GitHub Issue #7")
    assert "Evidence: runner checks pending" in text
    assert all(command not in text for command in (gates.test, gates.lint, *gates.auto_fix))


def test_templates_extract_pr_summary_and_decision_needed() -> None:
    out = (
        "chatter\n"
        "---PR_SUMMARY---\n"
        "Summary: Added feature\n"
        "Evidence: 12 tests pass\n"
        "Merge Danger: low\n"
        "---PR_SUMMARY---\n"
    )
    summary = extract_pr_summary(out)
    assert summary is not None and "Added feature" in summary
    body = format_pr_body(7, summary, "PASS (test, lint)", "PASS", "openrouter/qwen")
    assert "Closes #7" in body
    assert "Added feature" in body

    dec = (
        "---DECISION_NEEDED---\n"
        "Question: Which storage format?\n"
        "1. SQLite WAL\n"
        "2. JSON file\n"
        "---DECISION_NEEDED---\n"
    )
    parsed = extract_decision_needed(dec)
    assert parsed == ("Which storage format?", ["SQLite WAL", "JSON file"])


def test_executor_linear_pipeline_with_review_fix_never_rereviews(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    store = StateStore(tmp_path / "state.db")
    gh = FakeGH()
    cfg = _make_config()
    wt_mgr = WorktreeManager(repo, default_branch="main")

    resume_calls: list[tuple[str, int, str]] = []

    class FakeAdapter:
        name = "fake"

        def run_once(self, acfg: AdapterRunConfig) -> RunResult:
            (acfg.worktree / "feat.py").write_text("def ok(): return True\n", encoding="utf-8")
            return RunResult(
                ok=True,
                exit_code=0,
                session_id="sess-1",
                output="---PR_SUMMARY---\nSummary: feat\n---PR_SUMMARY---",
                uncached_tokens=10_000,
                total_tokens=12_000,
            )

        def resume(self, session_id: str, prompt: str, acfg: AdapterRunConfig) -> RunResult:
            resume_calls.append((session_id, acfg.max_turns, prompt))
            (acfg.worktree / "feat.py").write_text("def ok(): return 1\n", encoding="utf-8")
            return RunResult(
                ok=True,
                exit_code=0,
                session_id=session_id,
                output="---PR_SUMMARY---\nSummary: fixed\n---PR_SUMMARY---",
                uncached_tokens=5_000,
                total_tokens=6_000,
            )

        def parse_usage(self, usage_file: Path) -> tuple[int, int, int]:
            return 0, 0, 1

        def check_installed(self) -> tuple[bool, str]:
            return True, "ok"

    review_calls = 0

    class FakeReviewer:
        def review(self, *args: Any, **kwargs: Any) -> ReviewResult:
            nonlocal review_calls
            review_calls += 1
            return ReviewResult(
                verdict="FAIL",
                findings=[
                    Finding("block", "feat.py:1", "wrong return", "return int"),
                    Finding("nit", "feat.py:1", "docstring", "add doc"),
                ],
                engine_used="agy",
            )

    gate_calls = 0

    def fake_gates(*args: Any, **kwargs: Any) -> GateResult:
        nonlocal gate_calls
        gate_calls += 1
        return GateResult(passed=True, details={"test": (0, "ok")})

    ex = IssueExecutor(
        config=cfg,
        state=store,
        gh=gh,  # type: ignore[arg-type]
        worktrees=wt_mgr,
        adapter=FakeAdapter(),
        reviewer=FakeReviewer(),  # type: ignore[arg-type]
        notifier=Notifier(cfg.notifications),
        gate_runner=fake_gates,
    )
    issue = Issue(
        10,
        "Add feature",
        "## What to build\nFeature\n## Acceptance criteria\n- [ ] a\n- [ ] b\n- [ ] c",
        ["standard-risk", "ready-for-agent"],
        "me",
    )
    run_id = ex.run_issue(issue)
    run = store.get_run(run_id)
    assert run is not None
    assert run["status"] == "pr_opened"
    assert run["pr_url"] == "https://github.com/acme/demo/pull/42"
    # S5: review ran ONCE, 1 repair pass with max_turns=10 and block-only line, then final gates
    assert review_calls == 1
    assert gate_calls == 2
    assert len(resume_calls) == 1
    assert resume_calls[0][1] == 10
    assert "wrong return" in resume_calls[0][2]
    assert "docstring" not in resume_calls[0][2]
    assert len(gh.prs) == 1
    assert "Closes #10" in gh.prs[0]["body"]
    # Default merge_policy `human-review`: ready for review; the human still merges.
    assert gh.prs[0]["draft"] is False
    store.close()


def test_executor_pauses_on_decision_needed_and_resumes_cleanly(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    store = StateStore(tmp_path / "state.db")
    gh = FakeGH()
    cfg = dataclasses.replace(_make_config(), merge_policy="human-draft")
    wt_mgr = WorktreeManager(repo, default_branch="main")

    class DecisionAdapter:
        name = "fake"

        def run_once(self, acfg: AdapterRunConfig) -> RunResult:
            return RunResult(
                ok=True,
                exit_code=0,
                session_id="sess-dec",
                output=(
                    "---DECISION_NEEDED---\n"
                    "Question: Use REST or gRPC?\n"
                    "1. REST\n"
                    "2. gRPC\n"
                    "---DECISION_NEEDED---"
                ),
            )

        def resume(self, session_id: str, prompt: str, acfg: AdapterRunConfig) -> RunResult:
            assert "1" in prompt
            (acfg.worktree / "api.py").write_text("REST = True\n", encoding="utf-8")
            return RunResult(
                ok=True,
                exit_code=0,
                session_id=session_id,
                output="---PR_SUMMARY---\nSummary: REST API\n---PR_SUMMARY---",
            )

        def parse_usage(self, usage_file: Path) -> tuple[int, int, int]:
            return 0, 0, 1

        def check_installed(self) -> tuple[bool, str]:
            return True, "ok"

    class PassReviewer:
        def review(self, *args: Any, **kwargs: Any) -> ReviewResult:
            return ReviewResult(verdict="PASS", engine_used="agy")

    ex = IssueExecutor(
        config=cfg,
        state=store,
        gh=gh,  # type: ignore[arg-type]
        worktrees=wt_mgr,
        adapter=DecisionAdapter(),
        reviewer=PassReviewer(),  # type: ignore[arg-type]
        notifier=Notifier(cfg.notifications),
        gate_runner=lambda *a, **k: GateResult(passed=True, details={"test": (0, "ok")}),
    )
    issue = Issue(14, "Build API", "- [ ] a\n- [ ] b\n- [ ] c", ["standard-risk"], "me")
    run_id = ex.run_issue(issue)
    run = store.get_run(run_id)
    assert run is not None
    assert run["status"] == "awaiting_human"
    assert run["session_id"] == "sess-dec"
    assert (14, ["awaiting-human"], ["in-progress"]) in gh.swaps

    # Now resume with user's choice "1"
    ex.resume_decision(run_id, issue, "1")
    run2 = store.get_run(run_id)
    assert run2 is not None
    assert run2["status"] == "pr_opened"
    assert len(gh.prs) == 1
    assert gh.prs[0]["draft"] is True
    store.close()


def test_executor_escalates_from_free_to_paid_with_handoff_on_gate_failure(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    store = StateStore(tmp_path / "state.db")
    gh = FakeGH()
    cfg = _make_config()
    wt_mgr = WorktreeManager(repo, default_branch="main")

    seen_providers: list[str] = []
    seen_queries: list[str] = []
    repair_sessions: list[str] = []

    class EscalationAdapter:
        name = "fake"

        def run_once(self, acfg: AdapterRunConfig) -> RunResult:
            seen_providers.append(acfg.provider)
            seen_queries.append(acfg.query_file.read_text(encoding="utf-8"))
            (acfg.worktree / "mod.py").write_text(f"v = '{acfg.provider}'\n", encoding="utf-8")
            return RunResult(
                ok=True,
                exit_code=0,
                session_id=f"s-{acfg.provider}",
                output="---PR_SUMMARY---\nSummary: ok\n---PR_SUMMARY---",
            )

        def resume(self, session_id: str, prompt: str, acfg: AdapterRunConfig) -> RunResult:
            repair_sessions.append(session_id)
            return RunResult(ok=True, exit_code=0, session_id=session_id, output="tried fix")

        def parse_usage(self, usage_file: Path) -> tuple[int, int, int]:
            return 0, 0, 1

        def check_installed(self) -> tuple[bool, str]:
            return True, "ok"

    def provider_aware_gates(wt: Path, *args: Any, **kwargs: Any) -> GateResult:
        txt = (wt / "mod.py").read_text(encoding="utf-8")
        if "copilot" in txt:
            return GateResult(passed=True, details={"test": (0, "ok")})
        return GateResult(
            passed=False, failed_gate="test", output_tail="AssertionError: bad free code"
        )

    class PassReviewer:
        def review(self, *args: Any, **kwargs: Any) -> ReviewResult:
            return ReviewResult(verdict="PASS", engine_used="agy")

    ex = IssueExecutor(
        config=cfg,
        state=store,
        gh=gh,  # type: ignore[arg-type]
        worktrees=wt_mgr,
        adapter=EscalationAdapter(),
        reviewer=PassReviewer(),  # type: ignore[arg-type]
        notifier=Notifier(cfg.notifications),
        gate_runner=provider_aware_gates,
    )
    issue = Issue(20, "Solve tricky bug", "- [ ] a\n- [ ] b\n- [ ] c", ["standard-risk"], "me")
    run_id = ex.run_issue(issue)
    run = store.get_run(run_id)
    assert run is not None
    assert run["status"] == "pr_opened"
    assert seen_providers == ["openrouter", "copilot"]
    assert repair_sessions == ["s-openrouter"]
    assert "---HANDOFF---" in seen_queries[1]
    assert "AssertionError: bad free code" in seen_queries[1]
    store.close()


def test_executor_skips_stale_model_and_falls_through_chain(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    store = StateStore(tmp_path / "state.db")
    gh = FakeGH()
    cfg = _make_config()
    models_tried: list[tuple[str, str]] = []

    class FakeAdapter:
        name = "fake"

        def run_once(self, acfg: AdapterRunConfig) -> RunResult:
            models_tried.append((acfg.provider, acfg.model))
            if acfg.model == "qwen/qwen3-coder:free":
                return RunResult(
                    ok=False,
                    exit_code=1,
                    output='HTTP 400: The requested model "qwen" has been deprecated',
                    error="hermes exited with code 1",
                )
            (acfg.worktree / "feat.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
            return RunResult(ok=True, exit_code=0, session_id="s", output="done")

        def resume(self, session_id: str, prompt: str, acfg: AdapterRunConfig) -> RunResult:
            raise AssertionError("no resume expected")

        def parse_usage(self, usage_file: Path) -> tuple[int, int, int]:
            return 0, 0, 1

        def check_installed(self) -> tuple[bool, str]:
            return True, "ok"

    class PassReviewer:
        def review(self, *args: Any, **kwargs: Any) -> ReviewResult:
            return ReviewResult(verdict="PASS", findings=[], engine_used="fake")

    ex = IssueExecutor(
        config=cfg,
        state=store,
        gh=gh,  # type: ignore[arg-type]
        worktrees=WorktreeManager(repo, default_branch="main"),
        adapter=FakeAdapter(),
        reviewer=PassReviewer(),  # type: ignore[arg-type]
        notifier=Notifier(cfg.notifications),
        gate_runner=lambda *a, **k: GateResult(passed=True, details={"test": (0, "ok")}),
    )
    issue = Issue(11, "Tiny", "Add ok()", ["standard-risk", "ready-for-agent"], "me")
    run = store.get_run(ex.run_issue(issue))
    assert run is not None and run["status"] == "pr_opened"
    assert models_tried == [("openrouter", "qwen/qwen3-coder:free"), ("copilot", "auto")]
    # Stale models stay benched for weeks, not the 15-minute 429 cooldown.
    assert store.is_cooled_down(
        "openrouter", "qwen/qwen3-coder:free", now=__import__("time").time() + 7 * 86400
    )
    store.close()


def _turn_budget_executor(
    tmp_path: Path,
    *,
    writes_code: bool,
    repair_runs_out: bool = False,
    error: str = "Turn budget exhausted (25/25)",
) -> tuple[Any, Any, list[int]]:
    repo = _setup_repo(tmp_path)
    store = StateStore(tmp_path / "state.db")
    cfg = _make_config()
    resume_turns: list[int] = []

    class OutOfTurnsAdapter:
        name = "fake"

        def run_once(self, acfg: AdapterRunConfig) -> RunResult:
            if writes_code:
                (acfg.worktree / "feat.py").write_text("def ok(): return 0\n", encoding="utf-8")
            return RunResult(
                ok=False,
                exit_code=1,
                session_id="sess-turns",
                error=error,
                turns_exhausted=True,
            )

        def resume(self, session_id: str, prompt: str, acfg: AdapterRunConfig) -> RunResult:
            resume_turns.append(acfg.max_turns)
            (acfg.worktree / "feat.py").write_text("def ok(): return 1\n", encoding="utf-8")
            if repair_runs_out:
                return RunResult(
                    ok=False,
                    exit_code=125,
                    session_id=session_id,
                    error="Turn budget exhausted (8/8)",
                    turns_exhausted=True,
                )
            return RunResult(
                ok=True,
                exit_code=0,
                session_id=session_id,
                output="---PR_SUMMARY---\nSummary: done\n---PR_SUMMARY---",
            )

        def parse_usage(self, usage_file: Path) -> tuple[int, int, int]:
            return 0, 0, 1

        def check_installed(self) -> tuple[bool, str]:
            return True, "ok"

    def gates(wt: Path, *args: Any, **kwargs: Any) -> GateResult:
        if "return 1" in (wt / "feat.py").read_text(encoding="utf-8"):
            return GateResult(passed=True, details={"test": (0, "ok")})
        return GateResult(passed=False, failed_gate="test", output_tail="FAILED test_ok")

    class PassReviewer:
        def review(self, *args: Any, **kwargs: Any) -> ReviewResult:
            return ReviewResult(verdict="PASS", engine_used="agy")

    ex = IssueExecutor(
        config=cfg,
        state=store,
        gh=FakeGH(),  # type: ignore[arg-type]
        worktrees=WorktreeManager(repo, default_branch="main"),
        adapter=OutOfTurnsAdapter(),
        reviewer=PassReviewer(),  # type: ignore[arg-type]
        notifier=Notifier(cfg.notifications),
        gate_runner=gates,
    )
    return ex, store, resume_turns


@pytest.mark.parametrize("repair_runs_out", [False, True])
def test_executor_sends_out_of_turns_work_to_the_gate_repair_loop(
    tmp_path: Path, repair_runs_out: bool
) -> None:
    # Runs 17 and 19 (#28): 35/35 turns with 367/371 tests passing went straight to a human.
    ex, store, resume_turns = _turn_budget_executor(
        tmp_path, writes_code=True, repair_runs_out=repair_runs_out
    )
    issue = Issue(30, "Feature", "- [ ] a\n- [ ] b\n- [ ] c", ["standard-risk"], "me")
    run = store.get_run(ex.run_issue(issue))
    assert run is not None and run["status"] == "pr_opened"
    assert resume_turns == [ex.config.worker.test_fix_max_turns]
    store.close()


def test_executor_still_escalates_out_of_turns_with_no_changes(tmp_path: Path) -> None:
    ex, store, resume_turns = _turn_budget_executor(tmp_path, writes_code=False)
    issue = Issue(31, "Feature", "- [ ] a\n- [ ] b\n- [ ] c", ["standard-risk"], "me")
    run = store.get_run(ex.run_issue(issue))
    assert run is not None and run["status"] == "needs_human"
    assert "Turn budget exhausted" in run["error"]
    assert resume_turns == []
    store.close()


def test_executor_requeues_when_the_gateway_is_draining(tmp_path: Path) -> None:
    # Benchmark run 28: a Hermes update fenced the gateway and the issue went to a human.
    ex, store, _ = _turn_budget_executor(
        tmp_path, writes_code=False, error="Gateway draining: update_paused"
    )
    issue = Issue(32, "Feature", "- [ ] a", ["standard-risk"], "me")
    run = store.get_run(ex.run_issue(issue))
    assert run is not None and run["status"] == "requeued"
    assert (32, ["ready-for-agent"], ["in-progress"]) in ex.gh.swaps
    assert not any("needs-human" in add for _, add, _ in ex.gh.swaps)
    store.close()


def test_held_issue_alerts_once_and_stays_queued(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex, store, _ = _turn_budget_executor(tmp_path, writes_code=False)
    issue = Issue(33, "Feature", "- [ ] a", ["ready-for-agent", "standard-risk"], "me")
    monkeypatch.setattr("hermes_runner.executor.active_worktree_session", lambda *_: "sess-9")
    for _ in range(3):
        with pytest.raises(RuntimeError, match="sess-9 is still active"):
            ex.run_issue(issue)
    assert len(ex.gh.comments) == 1 and "stays queued" in ex.gh.comments[0][1]
    assert ex.gh.swaps == []
    # Claiming the issue re-arms its alert for a later stall.
    monkeypatch.setattr("hermes_runner.executor.active_worktree_session", lambda *_: None)
    ex.run_issue(issue)
    assert store.claim_stall_alert(ex.config.repo, "issue-33:session")
    store.close()


def test_fresh_gate_repair_uses_the_ticket_and_failure_on_the_same_worktree(
    tmp_path: Path,
) -> None:
    repo = _setup_repo(tmp_path)
    store = StateStore(tmp_path / "state.db")
    cfg = _make_config()
    cfg = dataclasses.replace(cfg, worker=dataclasses.replace(cfg.worker, fresh_gate_repairs=True))
    prompts = []
    gate_results = []

    class FreshRepairAdapter:
        name = "fake"

        def run_once(self, acfg: AdapterRunConfig) -> RunResult:
            prompt = acfg.query_file.read_text(encoding="utf-8")
            prompts.append(prompt)
            path = acfg.worktree / "pricing.py"
            if len(prompts) == 1:
                path.write_text("price = 750\n", encoding="utf-8")
                return RunResult(ok=True, exit_code=0, total_tokens=50, session_id="implementation")
            assert path.read_text(encoding="utf-8") == "price = 750\n"
            assert acfg.max_turns == cfg.worker.test_fix_max_turns
            path.write_text("price = 749\n", encoding="utf-8")
            return RunResult(
                ok=False,
                exit_code=125,
                total_tokens=20,
                session_id="repair",
                turns_exhausted=True,
                error="Turn budget exhausted",
            )

        def resume(self, *_args: object) -> RunResult:
            pytest.fail("The gate repair should use a fresh session")

    def gates(worktree: Path, *_args: Any, **_kwargs: Any) -> GateResult:
        passed = (worktree / "pricing.py").read_text(encoding="utf-8") == "price = 749\n"
        gate_results.append(passed)
        return GateResult(
            passed=passed,
            failed_gate=None if passed else "test",
            output_tail="" if passed else "AssertionError: got 750; expected 749",
        )

    class PassReviewer:
        def review(self, *_args: Any, **_kwargs: Any) -> ReviewResult:
            return ReviewResult(verdict="PASS", engine_used="agy")

    ex = IssueExecutor(
        config=cfg,
        state=store,
        gh=FakeGH(),  # type: ignore[arg-type]
        worktrees=WorktreeManager(repo, default_branch="main"),
        adapter=FreshRepairAdapter(),  # type: ignore[arg-type]
        reviewer=PassReviewer(),  # type: ignore[arg-type]
        gate_runner=gates,
    )
    issue = Issue(
        32,
        "Discount rounding",
        "## Acceptance criteria\n- [ ] Round the final price down to whole cents.",
        ["standard-risk"],
        "me",
    )
    run = store.get_run(ex.run_issue(issue))
    assert run and run["status"] == "pr_opened" and run["session_id"] == "repair"
    assert len(prompts) == 2
    assert "Round the final price down" in prompts[1]
    assert "got 750; expected 749" in prompts[1]
    assert "STATIC_PROMPT_RULES" not in prompts[1]
    assert gate_results == [False, True]
    assert store.issue_total_tokens(cfg.repo, issue.number) == 70
    store.close()


_LONG_LINE_CHECK = (
    "import pathlib, sys; "
    "bad = [f'{p}:{i}:89: E501 Line too long' for p in sorted(pathlib.Path('.').glob('*.py')) "
    "for i, line in enumerate(p.read_text().splitlines(), 1) if len(line) > 88]; "
    "print(*bad, sep='\\n'); sys.exit(1 if bad else 0)"
)


def test_one_gate_repair_fixes_every_failure_it_is_shown(tmp_path: Path) -> None:
    # Run 33 (#27): the worker's test miscounted rows (26 vs 24) and a line broke E501.
    # Gates stopped at the test failure and the tail cut the assertion, so one repair could
    # not fix both. Real gates + pytest here; the fake repair fixes only what its prompt shows.
    repo = _setup_repo(tmp_path)
    store = StateStore(tmp_path / "state.db")
    py = shlex.quote(sys.executable)
    cfg = _make_config()
    cfg = dataclasses.replace(
        cfg,
        gates=GatesConfig(
            test=f"{py} -m pytest -q -rN -p no:cacheprovider test_rows.py",
            lint=f"{py} -c {shlex.quote(_LONG_LINE_CHECK)}",
        ),
        # One repair, as ask-swift ran; a 2-line tail drops pytest's `E` line.
        worker=dataclasses.replace(cfg.worker, test_fix_max_attempts=1, log_tail_lines=2),
    )
    repair_prompts: list[str] = []
    long_line = "ROWS = list(range(24))  # " + "candidate question-to-source mapping " * 3

    class MistakeAdapter:
        name = "fake"

        def run_once(self, acfg: AdapterRunConfig) -> RunResult:
            (acfg.worktree / "rows.py").write_text(long_line + "\n", encoding="utf-8")
            (acfg.worktree / "test_rows.py").write_text(
                "from rows import ROWS\n\n\ndef test_count():\n    assert len(ROWS) == 26\n",
                encoding="utf-8",
            )
            return RunResult(ok=True, exit_code=0, session_id="impl")

        def resume(self, session_id: str, prompt: str, acfg: AdapterRunConfig) -> RunResult:
            repair_prompts.append(prompt)
            if "assert 24 == 26" in prompt:
                test = acfg.worktree / "test_rows.py"
                test.write_text(test.read_text().replace("== 26", "== 24"), encoding="utf-8")
            if "E501" in prompt:
                (acfg.worktree / "rows.py").write_text("ROWS = list(range(24))\n")
            return RunResult(
                ok=True,
                exit_code=0,
                session_id=session_id,
                output="---PR_SUMMARY---\nSummary: fixed\n---PR_SUMMARY---",
            )

    class PassReviewer:
        def review(self, *_args: Any, **_kwargs: Any) -> ReviewResult:
            return ReviewResult(verdict="PASS", engine_used="agy")

    ex = IssueExecutor(
        config=cfg,
        state=store,
        gh=FakeGH(),  # type: ignore[arg-type]
        worktrees=WorktreeManager(repo, default_branch="main"),
        adapter=MistakeAdapter(),  # type: ignore[arg-type]
        reviewer=PassReviewer(),  # type: ignore[arg-type]
    )
    issue = Issue(27, "Map candidates", "- [ ] Map all 24 rows", ["standard-risk"], "me")
    run = store.get_run(ex.run_issue(issue))
    assert len(repair_prompts) == 1
    assert "assert 24 == 26" in repair_prompts[0] and "E501" in repair_prompts[0]
    assert run is not None and run["status"] == "pr_opened", run and run["error"]
    store.close()


def test_executor_continues_from_a_saved_resume_point(tmp_path: Path) -> None:
    repo = _setup_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "saved")
    (repo / "feat.py").write_text("def ok(): return 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "earlier run")
    _git(repo, "tag", "hermes/resume/issue-40")
    _git(repo, "checkout", "-q", "main")
    store = StateStore(tmp_path / "state.db")
    cfg = _make_config()
    seen: dict[str, Any] = {}

    class ContinueAdapter:
        name = "fake"

        def run_once(self, acfg: AdapterRunConfig) -> RunResult:
            seen["file_present"] = (acfg.worktree / "feat.py").exists()
            seen["query"] = acfg.query_file.read_text(encoding="utf-8")
            return RunResult(
                ok=True,
                exit_code=0,
                session_id="s",
                output="---PR_SUMMARY---\nSummary: continued\n---PR_SUMMARY---",
            )

        def resume(self, session_id: str, prompt: str, acfg: AdapterRunConfig) -> RunResult:
            return RunResult(ok=True, exit_code=0, session_id=session_id)

        def parse_usage(self, usage_file: Path) -> tuple[int, int, int]:
            return 0, 0, 1

        def check_installed(self) -> tuple[bool, str]:
            return True, "ok"

    class PassReviewer:
        def review(self, *args: Any, **kwargs: Any) -> ReviewResult:
            return ReviewResult(verdict="PASS", engine_used="agy")

    ex = IssueExecutor(
        config=cfg,
        state=store,
        gh=FakeGH(),  # type: ignore[arg-type]
        worktrees=WorktreeManager(repo, default_branch="main"),
        adapter=ContinueAdapter(),
        reviewer=PassReviewer(),  # type: ignore[arg-type]
        notifier=Notifier(cfg.notifications),
        gate_runner=lambda *a, **k: GateResult(passed=True, details={"test": (0, "ok")}),
    )
    issue = Issue(40, "Feature", "- [ ] a\n- [ ] b\n- [ ] c", ["standard-risk"], "me")
    run = store.get_run(ex.run_issue(issue))
    assert run is not None and run["status"] == "pr_opened"
    assert seen["file_present"] is True
    assert "---HANDOFF---" in seen["query"] and "feat.py" in seen["query"]
    store.close()


@pytest.mark.parametrize("recorder_enabled", [False, True])
def test_session_cumulative_resume_usage_books_only_the_delta(
    tmp_path: Path, recorder_enabled: bool
) -> None:
    """Hermes `--resume` reports the whole session's tokens: book the increase, not the sum."""
    repo = _setup_repo(tmp_path)
    store = StateStore(tmp_path / "state.db")
    cfg = _make_config()

    class FakeAdapter:
        name = "fake"

        def run_once(self, acfg: AdapterRunConfig) -> RunResult:
            (acfg.worktree / "feat.py").write_text("def ok(): return True\n", encoding="utf-8")
            return RunResult(
                ok=True,
                exit_code=0,
                session_id="sess-1",
                output="---PR_SUMMARY---\nSummary: feat\n---PR_SUMMARY---",
                uncached_tokens=10_000,
                total_tokens=12_000,
                requests=3,
                cache_read_tokens=1_800,
                output_tokens=200,
                provider_usage=usage_fields(
                    {
                        "uncached_tokens": 10_000,
                        "total_tokens": 14_000,
                        "api_calls": 4,
                        "cache_read_tokens": 3_800,
                        "output_tokens": 200,
                    }
                )
                if recorder_enabled
                else None,
            )

        def resume(self, session_id: str, prompt: str, acfg: AdapterRunConfig) -> RunResult:
            (acfg.worktree / "feat.py").write_text("def ok(): return 1\n", encoding="utf-8")
            return RunResult(
                ok=True,
                exit_code=0,
                session_id=session_id,
                output="---PR_SUMMARY---\nSummary: fixed\n---PR_SUMMARY---",
                uncached_tokens=10_400,
                total_tokens=19_000,
                requests=4,
                cache_read_tokens=8_200,
                output_tokens=400,
                cumulative_usage=True,
                provider_usage=usage_fields(
                    {
                        "uncached_tokens": 500,
                        "total_tokens": 8_000,
                        "api_calls": 2,
                        "cache_read_tokens": 7_200,
                        "output_tokens": 300,
                    }
                )
                if recorder_enabled
                else None,
            )

        def parse_usage(self, usage_file: Path) -> tuple[int, int, int]:
            return 0, 0, 1

        def check_installed(self) -> tuple[bool, str]:
            return True, "ok"

    class FakeReviewer:
        def review(self, *args: Any, **kwargs: Any) -> ReviewResult:
            return ReviewResult(
                verdict="FAIL",
                findings=[Finding("block", "feat.py:1", "wrong return", "return int")],
                engine_used="agy",
            )

    ex = IssueExecutor(
        config=cfg,
        state=store,
        gh=FakeGH(),  # type: ignore[arg-type]
        worktrees=WorktreeManager(repo, default_branch="main"),
        adapter=FakeAdapter(),
        reviewer=FakeReviewer(),  # type: ignore[arg-type]
        notifier=Notifier(cfg.notifications),
        gate_runner=lambda *a, **k: GateResult(passed=True, details={"test": (0, "ok")}),
    )
    issue = Issue(
        10,
        "Add feature",
        "## What to build\nFeature\n## Acceptance criteria\n- [ ] a\n- [ ] b\n- [ ] c",
        ["standard-risk", "ready-for-agent"],
        "me",
    )
    ex.run_issue(issue)
    rows = store._conn.execute(
        "SELECT stage, uncached_tokens, total_tokens, requests, cache_read_tokens, output_tokens "
        "FROM usage_ledger ORDER BY id"
    ).fetchall()
    expected = (
        [
            ("hermes_implement", 10_000, 14_000, 4, 3_800, 200),
            ("fresh_review", 500, 8_000, 2, 7_200, 300),
        ]
        if recorder_enabled
        else [
            ("hermes_implement", 10_000, 12_000, 3, 1_800, 200),
            ("fresh_review", 400, 7_000, 1, 6_400, 200),
        ]
    )
    assert [tuple(r) for r in rows] == expected


@pytest.mark.parametrize("stop_at", ["fallback", "gate repair", "review repair"])
def test_issue_budget_blocks_next_attempt_across_stages(tmp_path: Path, stop_at: str) -> None:
    repo = _setup_repo(tmp_path)
    store = StateStore(tmp_path / "state.db")
    cfg = _make_config()
    cfg = dataclasses.replace(
        cfg, quota=dataclasses.replace(cfg.quota, max_total_tokens_per_issue=100)
    )
    issue = Issue(10, "Add feature", "- [ ] Add module", ["standard-risk"], "me")
    store.record_usage(
        provider="openrouter",
        model="previous:free",
        repo=cfg.repo,
        issue_number=issue.number,
        risk_tier="standard-risk",
        uncached_tokens=0,
        total_tokens=20,
        is_free=True,
    )
    store.record_usage(
        provider="openrouter",
        model="previous:free",
        repo=cfg.repo,
        issue_number=11,
        risk_tier="standard-risk",
        uncached_tokens=0,
        total_tokens=200,
        is_free=True,
    )
    gh = FakeGH()
    worker_calls = []
    review_calls = []

    class FakeAdapter:
        name = "fake"

        def run_once(self, acfg: AdapterRunConfig) -> RunResult:
            worker_calls.append(acfg.remaining_tokens)
            (acfg.worktree / "feat.py").write_text("x = 1\n", encoding="utf-8")
            return RunResult(
                ok=stop_at != "fallback",
                exit_code=1 if stop_at == "fallback" else 0,
                session_id="sess-1",
                rate_limited=stop_at == "fallback",
                total_tokens=60 if stop_at == "review repair" else 80,
                requests=1,
            )

        def resume(self, *_args: object) -> RunResult:
            pytest.fail("The runner resumed a worker after the issue spent its budget")

    def fake_review(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        review_calls.append(cmd[0])
        reply = {
            "response": {
                "verdict": "FAIL",
                "findings": [
                    {"sev": "block", "file": "feat.py:1", "issue": "incorrect", "fix": "fix"}
                ],
            },
            "usage": {"input_tokens": 18, "output_tokens": 2},
        }
        return subprocess.CompletedProcess(cmd, 0, json.dumps(reply), "")

    manager = WorktreeManager(repo, default_branch="main")
    executor = IssueExecutor(
        config=cfg,
        state=store,
        gh=gh,
        worktrees=manager,  # type: ignore[arg-type]
        adapter=FakeAdapter(),  # type: ignore[arg-type]
        reviewer=Reviewer(cfg, runner=fake_review),
        gate_runner=lambda *args, **kwargs: GateResult(
            passed=stop_at != "gate repair",
            failed_gate="test",
        ),
    )

    run_id = executor.run_issue(issue)
    run = store.get_run(run_id)
    assert run and run["status"] == "needs_human"
    assert "Issue token budget exhausted" in run["error"]
    assert worker_calls == [80]
    assert review_calls == (["agy"] if stop_at == "review repair" else [])
    assert store.issue_total_tokens(cfg.repo, issue.number) == 100
    assert gh.prs == []
    with pytest.raises(RuntimeError, match="Issue token budget exhausted"):
        executor.run_issue(issue)
    # Parked once with an explanation, so the next poll does not skip it silently.
    assert gh.swaps[-1] == (issue.number, ["needs-human"], ["ready-for-agent"])
    assert "100 used across earlier runs" in gh.comments[-1][1]
    assert (manager.worktree_path(issue.number) / "feat.py").is_file()
