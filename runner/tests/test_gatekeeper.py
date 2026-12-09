"""Tests for github.py and gatekeeper.py (X1, X3, X4, H1, S1, S2, S6, D3)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from hermes_runner.config import RepoConfig, SecurityConfig
from hermes_runner.gatekeeper import Gatekeeper, is_spec_or_epic, parse_blocked_by
from hermes_runner.github import GitHubClient, Issue, scrub_secrets
from hermes_runner.state import StateStore


def _proc(stdout: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["gh"], returncode=returncode, stdout=stdout, stderr="")


def test_scrub_secrets_redacts_tokens() -> None:
    text = (
        "ghp_1234567890abcdefghijklmnopqrstuvwxyz "
        "sk-or-v1-abcdef1234567890abcdef1234567890 "
        "Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig "
        "API_TOKEN=supersecretvalue"
    )
    scrubbed = scrub_secrets(text)
    assert "ghp_" not in scrubbed
    assert "sk-or-v1-" not in scrubbed
    assert "eyJhbGciOiJIUzI1NiJ9" not in scrubbed
    assert "supersecretvalue" not in scrubbed
    assert "[REDACTED]" in scrubbed


def test_github_client_uses_shell_false_and_trusts_labeler_and_finds_decide(
    tmp_path: Path,
) -> None:
    calls: list[tuple[list[str], bool]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((cmd, kwargs.get("shell", False)))
        if cmd[:3] == ["gh", "api", "repos/acme/demo/issues/5/events"]:
            return _proc(
                json.dumps(
                    [
                        {
                            "event": "labeled",
                            "label": {"name": "ready-for-agent"},
                            "actor": {"login": "acme"},
                        }
                    ]
                )
            )
        if cmd[:3] == ["gh", "pr", "list"]:
            return _proc(
                json.dumps([{"url": "https://github.com/acme/demo/pull/9", "state": "OPEN"}])
            )
        if cmd[:3] == ["gh", "api", "repos/acme/demo/issues/5/comments"]:
            return _proc(
                json.dumps(
                    [
                        {"id": 1, "user": {"login": "stranger"}, "body": "/decide 2"},
                        {"id": 2, "user": {"login": "acme"}, "body": "/decide 1"},
                    ]
                )
            )
        return _proc("")

    gh = GitHubClient("acme/demo", cwd=tmp_path, runner=fake_run)
    ext_issue = Issue(
        number=5, title="External PR", body="hi", labels=["ready-for-agent"], author="stranger"
    )
    assert gh.is_trusted_issue(ext_issue, allowed_authors=[]) is True
    assert gh.has_existing_pr("issue-5") == "https://github.com/acme/demo/pull/9"
    assert gh.find_decide_comment(5, trusted_users={"acme"}) == ("1", "acme")
    assert all(shell is False for _, shell in calls)


def test_is_spec_or_epic_and_parse_blocked_by() -> None:
    spec_label = Issue(
        number=1, title="Spec", body="details", labels=["spec", "ready-for-agent"], author="acme"
    )
    spec_body = Issue(
        number=2,
        title="Full spec",
        body="## Problem Statement\nfoo\n## User Stories\nbar",
        labels=["ready-for-agent"],
        author="acme",
    )
    normal = Issue(
        number=3,
        title="Slice",
        body=(
            "## Blocked by\n- #10\n- #11\n\n"
            "Also Blocked by: #12, #10\n"
            "## Acceptance criteria\n- [ ] works"
        ),
        labels=["ready-for-agent"],
        author="acme",
    )
    assert is_spec_or_epic(spec_label) is True
    assert is_spec_or_epic(spec_body) is True
    assert is_spec_or_epic(normal) is False
    assert parse_blocked_by(normal.body) == [10, 11, 12]


def test_gatekeeper_filters_spec_untrusted_blocked_duplicate_and_caps(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
    store.set_plan_status("acme/demo", "approved")
    cfg = RepoConfig(
        repo="acme/demo",
        max_workers=2,
        security=SecurityConfig(require_trusted_author=True, allowed_authors=["bob"]),
    )

    class FakeGH:
        repo = "acme/demo"

        def is_trusted_issue(self, issue: Issue, allowed_authors: list[str]) -> bool:
            return issue.author in {"acme", *allowed_authors}

        def has_existing_pr(self, head_branch: str) -> str | None:
            return "https://example/pr/4" if head_branch == "issue-4" else None

        def get_issue_state(self, number: int) -> str:
            # #88 is a merged PR: `gh issue view` reports MERGED, which is done too.
            return {99: "OPEN", 88: "MERGED"}.get(number, "CLOSED")

        def swap_labels(self, *args: Any, **kwargs: Any) -> None:
            pass

        def post_comment(self, *args: Any, **kwargs: Any) -> None:
            pass

    gk = Gatekeeper(cfg, store, FakeGH(), tmp_path)  # type: ignore[arg-type]
    issues = [
        Issue(1, "Spec", "body", ["spec", "ready-for-agent"], "acme"),
        Issue(2, "Untrusted", "body", ["ready-for-agent"], "mallory"),
        Issue(3, "Blocked", "Blocked by: #99", ["ready-for-agent"], "acme"),
        Issue(4, "Dup PR", "body", ["ready-for-agent"], "acme"),
        Issue(5, "Unblocked", "Blocked by: #88", ["ready-for-agent"], "bob"),
        Issue(6, "Good 2", "body", ["ready-for-agent"], "acme"),
        Issue(7, "Over cap", "body", ["ready-for-agent"], "acme"),
    ]
    eligible, skipped = gk.select_dispatchable(issues, global_max_workers=2, global_active=0)
    assert [i.number for i in eligible] == [5, 6]
    assert skipped[1] == "spec_or_epic"
    assert skipped[2] == "untrusted_author"
    assert skipped[3] == "blocked_by_open_issue"
    assert skipped[4] == "duplicate_pr"
    assert skipped[7] == "concurrency_cap"
    store.close()


def test_gatekeeper_recovers_dead_pid_and_caches_main_health(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
    cfg = RepoConfig(repo="acme/demo")
    swapped: list[tuple[int, list[str], list[str]]] = []

    class FakeGH:
        repo = "acme/demo"

        def swap_labels(
            self, issue_number: int, add: list[str] = (), remove: list[str] = ()
        ) -> None:
            swapped.append((issue_number, list(add), list(remove)))

        def post_comment(self, issue_number: int, body: str) -> None:
            pass

    # Dead PID (guaranteed nonexistent huge PID)
    dead_run_id = store.create_run(repo="acme/demo", issue_number=42, pid=999_999_999)
    live_run_id = store.create_run(repo="acme/demo", issue_number=43, pid=os.getpid())

    gate_calls = 0

    def fake_gate_runner() -> tuple[bool, str]:
        nonlocal gate_calls
        gate_calls += 1
        return True, "all green"

    gk = Gatekeeper(cfg, store, FakeGH(), tmp_path, main_health_checker=fake_gate_runner)  # type: ignore[arg-type]
    recovered = gk.recover_dead_runs()
    assert recovered == [42]
    assert store.get_run(dead_run_id)["status"] == "needs_human"  # type: ignore[index]
    assert store.get_run(live_run_id)["status"] == "running"  # type: ignore[index]
    assert swapped == [(42, ["needs-human"], ["in-progress"])]

    # S1 main health cache: runs once per SHA
    assert gk.check_main_health("sha-1") == (True, "all green")
    assert gk.check_main_health("sha-1") == (True, "all green")
    assert gate_calls == 1
    store.close()


def test_approved_plan_goes_stale_when_expired_or_missing_a_ready_issue(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
    gk = Gatekeeper(RepoConfig(repo="acme/demo"), store, None, tmp_path)  # type: ignore[arg-type]
    plan = {"windows": [{"window_index": 1, "items": [{"issue_number": 1}]}]}
    issue1 = Issue(1, "a", "", ["ready-for-agent"], "me")
    issue2 = Issue(2, "b", "", ["ready-for-agent"], "me")

    assert gk.plan_is_stale([issue1]) is False  # no plan: nothing to invalidate
    store.save_plan("acme/demo", plan, status="approved")
    assert gk.plan_is_stale([issue1]) is False
    # A new ready issue was never shown to the human: re-propose.
    assert gk.plan_is_stale([issue1, issue2]) is True
    # Approvals cover the 5h windows they forecast, not forever (run 8 Dec: codex plan).
    later = store.get_plan("acme/demo")["updated_at"] + 5 * 3600 + 1
    assert gk.plan_is_stale([issue1], now=later) is True
    store.close()
