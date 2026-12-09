"""Tests for filtered diff, S3 diff guard, tier-scaled M2M JSON review, and fallback."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from hermes_runner.adapters.base import RunResult
from hermes_runner.config import ModelsConfig, RepoConfig, ReviewConfig, ReviewEngineSpec
from hermes_runner.github import Issue
from hermes_runner.reviewer import (
    Finding,
    Reviewer,
    check_diff_guard,
    format_blocking_findings,
    get_filtered_diff,
    is_docs_or_config_only,
)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def _make_git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    _git(repo, "checkout", "-b", "issue-1")
    return repo


def test_diff_guard_rejects_empty_and_oversized_standard_diffs(tmp_path: Path) -> None:
    repo = _make_git_repo(tmp_path)
    ok, reason, *_ = check_diff_guard(repo, "main", "standard-risk")
    assert ok is False
    assert reason == "empty_diff"

    # Oversized (> 2 files with custom max_files=2)
    for i in range(3):
        (repo / f"f{i}.py").write_text("a = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add 3 files")
    ok2, reason2, files, _, _ = check_diff_guard(repo, "main", "standard-risk", max_files=2)
    assert ok2 is False
    assert reason2 == "oversized_diff"
    assert files == 3
    # High-risk is allowed wider diffs
    ok3, _, _, _, _ = check_diff_guard(repo, "main", "high-risk", max_files=2)
    assert ok3 is True


def test_filtered_diff_excludes_lockfiles_and_assets_and_formats_blocks_only(
    tmp_path: Path,
) -> None:
    repo = _make_git_repo(tmp_path)
    (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
    (repo / "uv.lock").write_text("giant lockfile content\n", encoding="utf-8")
    (repo / "arch.svg").write_text("<svg>noise</svg>\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "changes")

    diff = get_filtered_diff(repo, "main")
    assert "app.py" in diff
    assert "uv.lock" not in diff
    assert "arch.svg" not in diff

    formatted = format_blocking_findings(
        [
            Finding("nit", "app.py:1", "rename x", "use count"),
            Finding("block", "app.py:2", "missing null check", "guard None before deref"),
        ]
    )
    assert "missing null check" in formatted
    assert "rename x" not in formatted
    assert "app.py:2 | missing null check -> guard None before deref" in formatted


def test_reviewer_skips_fast_docs_only_and_scales_calls_by_tier(tmp_path: Path) -> None:
    repo = _make_git_repo(tmp_path)
    (repo / "README.md").write_text("# Updated\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "docs")
    assert is_docs_or_config_only(["README.md", "pyproject.toml"]) is True
    assert is_docs_or_config_only(["README.md", "app.py"]) is False

    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        payload = {
            "verdict": "FAIL",
            "findings": [
                {"sev": "block", "file": "app.py:1", "issue": "sql injection", "fix": "use params"},
                {"sev": "nit", "file": "app.py:1", "issue": "style", "fix": "format"},
            ],
        }
        return subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout=json.dumps(payload), stderr=""
        )

    cfg = RepoConfig(
        repo="acme/demo",
        models=ModelsConfig(
            review=ReviewConfig(
                disable_slash_commands=True,
                chain=[ReviewEngineSpec(engine="agy", effort="high")],
            )
        ),
    )
    reviewer = Reviewer(cfg, runner=fake_run)
    issue = Issue(1, "Docs", "Update README", ["standard-risk"], "me")

    # Fast + docs-only skips LLM review at 0 tokens
    res_docs = reviewer.review(repo, "main", issue, tier="fast", risk_tier="standard-risk")
    assert res_docs.verdict == "PASS"
    assert res_docs.skipped_reason == "docs_config_only"
    assert calls == []

    # Add python change -> standard makes 1 call; heavy makes 2 parallel calls
    (repo / "app.py").write_text("x = 99\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "code")

    res_std = reviewer.review(repo, "main", issue, tier="standard", risk_tier="standard-risk")
    assert len(calls) == 1
    assert "--disable-slash-commands" in calls[0]
    assert "--json-schema" in calls[0]
    assert res_std.verdict == "FAIL"
    assert len(res_std.blocking_findings) == 1

    calls.clear()
    res_heavy = reviewer.review(repo, "main", issue, tier="heavy", risk_tier="high-risk")
    assert len(calls) == 2
    assert res_heavy.verdict == "FAIL"


def test_invalid_or_missing_review_cannot_approve_a_change(tmp_path: Path) -> None:
    repo = _make_git_repo(tmp_path)
    (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
    cfg = RepoConfig(
        repo="acme/demo",
        models=ModelsConfig(
            review=ReviewConfig(
                chain=[
                    ReviewEngineSpec(engine="agy"),
                    ReviewEngineSpec(engine="codex"),
                ]
            )
        ),
    )
    issue = Issue(1, "Change", "Change app.py", ["standard-risk"], "me")
    outputs = iter(
        [
            (0, '{"result":"not a verdict"}'),
            (0, '{"verdict":"PASS","findings":[]}'),
            (0, '{"verdict":"PASS","findings":{}}'),
            (1, ""),
        ]
    )

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        code, output = next(outputs)
        return subprocess.CompletedProcess(cmd, code, stdout=output, stderr="")

    reviewer = Reviewer(cfg, runner=fake_run)
    assert reviewer.review(repo, "main", issue).engine_used == "codex"
    assert reviewer.review(repo, "main", issue).verdict == "ESCALATE"


@pytest.mark.parametrize("valid", [True, False])
def test_review_attempt_uses_shared_budget_before_next_attempt(tmp_path: Path, valid: bool) -> None:
    repo = _make_git_repo(tmp_path)
    (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
    config = RepoConfig(repo="acme/demo")
    issue = Issue(1, "Change", "Change app.py", ["high-risk"], "me")
    spent = 0
    calls = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd[0])
        report = {
            "result": {"verdict": "PASS", "findings": []} if valid else "malformed",
            "usage": {"input_tokens": 90, "output_tokens": 10},
        }
        return subprocess.CompletedProcess(cmd, 0, json.dumps(report), "")

    def record(usage: RunResult) -> None:
        nonlocal spent
        spent += usage.total_tokens

    result = Reviewer(config, runner=fake_run).review(
        repo,
        "main",
        issue,
        tier="heavy",
        risk_tier="high-risk",
        remaining_tokens=lambda: 100 - spent,
        on_usage=record,
    )
    assert result.verdict == "ESCALATE"
    assert "Issue token budget exhausted" in result.escalate_reason
    assert spent == 100
    assert calls == ["agy"]


@pytest.mark.parametrize("second_ok", [True, False])
def test_budgeted_review_keeps_engine_error_and_falls_through(
    tmp_path: Path, second_ok: bool
) -> None:
    repo = _make_git_repo(tmp_path)
    (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
    config = RepoConfig(
        repo="acme/demo",
        models=ModelsConfig(
            review=ReviewConfig(
                chain=[ReviewEngineSpec(engine="claude"), ReviewEngineSpec(engine="agy")]
            )
        ),
    )
    issue = Issue(1, "Change", "Change app.py", ["standard-risk"], "me")

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "claude" or not second_ok:
            return subprocess.CompletedProcess(cmd, 1, "", "Gateway draining: update_paused")
        report = {
            "result": {"verdict": "PASS", "findings": []},
            "usage": {"input_tokens": 90, "output_tokens": 10},
        }
        return subprocess.CompletedProcess(cmd, 0, json.dumps(report), "")

    result = Reviewer(config, runner=fake_run).review(
        repo, "main", issue, remaining_tokens=lambda: 1_000
    )
    if second_ok:
        assert (result.verdict, result.engine_used) == ("PASS", "agy")
    else:
        assert result.verdict == "ESCALATE"
        assert "claude unavailable: Gateway draining: update_paused" in result.escalate_reason
        assert "did not report review token usage" not in result.escalate_reason


def test_hermes_review_gets_schema_and_valid_json_survives_nonzero_exit(tmp_path: Path) -> None:
    repo = _make_git_repo(tmp_path)
    (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
    _git(repo, "commit", "-am", "code")
    cfg = RepoConfig(
        repo="acme/demo",
        models=ModelsConfig(
            review=ReviewConfig(
                chain=[
                    ReviewEngineSpec(engine="hermes", provider="copilot", model="gpt-4.1"),
                    ReviewEngineSpec(engine="hermes", provider="openrouter", model="x:free"),
                ]
            )
        ),
    )
    prompts: list[str] = []
    outputs = iter(
        [
            (0, '[{"sev":"pass","area":"spec"}]'),  # wrong shape: must not approve
            # Real hermes stream: echoed query full of braces, then the result event.
            (
                1,
                '{"type": "progress", "detail": "Query: schema {\\"verdict\\": ...}"}\n'
                '{"type": "result", "exit_code": 1, '
                '"text": "{\\"verdict\\":\\"PASS\\",\\"findings\\":[]}"}\n',
            ),
        ]
    )
    cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        prompts.append(kwargs.get("input") or "")
        cmds.append(cmd)
        code, output = next(outputs)
        return subprocess.CompletedProcess(cmd, code, stdout=output, stderr="")

    res = Reviewer(cfg, runner=fake_run).review(
        repo, "main", Issue(1, "C", "c", [], "me"), tier="fast"
    )
    assert res.verdict == "PASS" and res.engine_used == "hermes"
    assert cmds[0][cmds[0].index("--format") + 1] == "stream-json"
    assert all(cmd[cmd.index("--reasoning") + 1] == "low" for cmd in cmds)
    # Engines without a --json-schema flag must see the schema in the prompt itself.
    assert '"required":["verdict","findings"]' in prompts[0]
    # Gates already ran green: reviewers must not re-litigate test results.
    assert "already passed" in prompts[0]
