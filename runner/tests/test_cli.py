"""Tests for watch dashboard rendering and CLI subcommands (O2, B4, D3, W1)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from hermes_runner.cli import main
from hermes_runner.config import ProviderQuotaConfig, QuotaConfig, RepoConfig
from hermes_runner.state import StateStore
from hermes_runner.watch import render_dashboard


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def test_watch_render_dashboard_shows_progress_quota_and_checkpoint_tree(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
    r1 = store.create_run(
        repo="acme/demo",
        issue_number=1,
        title="Done slice",
        provider="openrouter",
        model="qwen:free",
    )
    store.update_run(r1, status="pr_opened", pr_url="https://github.com/acme/demo/pull/1")
    for s in (
        "claim_and_baseline",
        "worktree",
        "hermes_implement",
        "local_gates",
        "fresh_review",
        "publish_pr",
        "finalize",
    ):
        store.update_checkpoint(r1, s, "done", "ok")

    r2 = store.create_run(
        repo="acme/demo", issue_number=2, title="Active slice", provider="copilot", model="auto"
    )
    store.update_checkpoint(r2, "claim_and_baseline", "done", "claimed")
    store.update_checkpoint(r2, "worktree", "done", "issue-2")
    store.update_checkpoint(r2, "hermes_implement", "active", "turn 6/25 · pytest")

    store.record_usage(
        provider="copilot",
        model="auto",
        repo="acme/demo",
        issue_number=2,
        risk_tier="standard-risk",
        uncached_tokens=400_000,
        total_tokens=450_000,
    )

    cfg = RepoConfig(
        repo="acme/demo",
        quota=QuotaConfig(providers={"copilot": ProviderQuotaConfig(1_000_000)}),
    )
    rendered = render_dashboard(store, config=cfg, repo="acme/demo", color=False)
    assert "1/2 issues" in rendered
    assert "50%" in rendered
    assert "copilot" in rendered
    assert "turn 6/25 · pytest" in rendered
    assert "✓" in rendered and "●" in rendered and "○" in rendered
    store.close()


def test_cli_approve_status_watch_command_and_doctor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_dir = tmp_path / "state"
    cfg_path = tmp_path / "repos.yaml"

    repo = tmp_path / "demo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / ".hermes").mkdir()
    (repo / ".hermes" / "repo.yaml").write_text(
        "repo: acme/demo\ndefault_branch: main\n", encoding="utf-8"
    )
    cfg_path.write_text(f"max_workers: 2\nrepos:\n  - path: {repo}\n", encoding="utf-8")

    monkeypatch.setenv("HERMES_RUNNER_STATE_DIR", str(state_dir))
    monkeypatch.setenv("HERMES_RUNNER_CONFIG", str(cfg_path))

    assert main(["approve", "acme/demo"]) == 0
    assert "approved" in capsys.readouterr().out.lower()

    assert main(["status"]) == 0
    assert "hermes-runner" in capsys.readouterr().out

    assert main(["watch", "--once"]) == 0
    assert "issues" in capsys.readouterr().out

    assert main(["command", "pause acme/demo"]) == 0
    assert "paused" in capsys.readouterr().out.lower()

    rc = main(["doctor"])
    out = capsys.readouterr().out
    assert rc in (0, 1)
    assert "repos.yaml" in out
    assert "issue-runner" in out


def test_cli_decide_enforces_trusted_origin_config_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hermes_runner.config import UntrustedConfigError

    state_dir = tmp_path / "state"
    repo = tmp_path / "local-only"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / ".hermes").mkdir()
    (repo / ".hermes" / "repo.yaml").write_text(
        "repo: acme/demo\ndefault_branch: main\n", encoding="utf-8"
    )

    monkeypatch.setenv("HERMES_RUNNER_STATE_DIR", str(state_dir))

    with pytest.raises(UntrustedConfigError):
        main(["decide", str(repo), "7", "1"])

    # Explicit opt-in flag allows local fallback (returns 1 because no awaiting_human run exists)
    assert main(["decide", str(repo), "7", "1", "--allow-local-config"]) == 1


def test_cli_doctor_honors_hermes_home_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    custom_hermes = tmp_path / "custom-hermes"
    profile = custom_hermes / "profiles" / "issue-runner"
    profile.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(custom_hermes))
    monkeypatch.setenv("HERMES_RUNNER_CONFIG", str(tmp_path / "missing-repos.yaml"))

    main(["doctor"])
    out = capsys.readouterr().out
    assert f"[OK] hermes -p issue-runner profile: {profile}" in out


def test_cli_command_wires_on_decide_and_optional_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from hermes_runner import cli as cli_mod
    from hermes_runner.github import Issue

    bare = tmp_path / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-b", "main")

    repo = tmp_path / "demo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / ".hermes").mkdir()
    (repo / ".hermes" / "repo.yaml").write_text(
        "repo: acme/demo\n"
        "default_branch: main\n"
        "notifications:\n"
        "  enabled: true\n"
        "  provider: hermes-send\n"
        "  target: whatsapp\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-u", "origin", "main")

    state_dir = tmp_path / "state"
    cfg_path = tmp_path / "repos.yaml"
    cfg_path.write_text(
        f"max_workers: 2\nrepos:\n  - path: {repo}\n    name: acme/demo\n", encoding="utf-8"
    )
    monkeypatch.setenv("HERMES_RUNNER_STATE_DIR", str(state_dir))
    monkeypatch.setenv("HERMES_RUNNER_CONFIG", str(cfg_path))

    store = StateStore(state_dir / "state.db")
    run_id = store.create_run(
        repo="acme/demo", issue_number=14, title="Auth choice", provider="codex", model="gpt"
    )
    store.update_run(run_id, status="awaiting_human", session_id="sess-14")
    store.close()

    resumed: list[tuple[int, int, str]] = []
    sent_replies: list[tuple[str, str]] = []

    class FakeGH:
        def __init__(self, *_a: object, **_kw: object) -> None:
            pass

        def get_issue(self, number: int) -> Issue:
            return Issue(number=number, title="Auth choice", body="", author="alice")

    class FakeExecutor:
        def __init__(self, **_kw: object) -> None:
            pass

        def resume_decision(self, rid: int, issue: Issue, choice: str) -> None:
            resumed.append((rid, issue.number, choice))

    class FakeNotifier:
        def __init__(self, *_a: object, **_kw: object) -> None:
            pass

        def send(self, event: str, message: str) -> bool:
            sent_replies.append((event, message))
            return True

    monkeypatch.setattr(cli_mod, "GitHubClient", FakeGH)
    monkeypatch.setattr(cli_mod, "IssueExecutor", FakeExecutor)
    monkeypatch.setattr(cli_mod, "Notifier", FakeNotifier)

    rc = main(["command", "--reply", "#14", "2"])
    out = capsys.readouterr().out
    assert rc == 0
    assert resumed == [(run_id, 14, "2")]
    assert "Resumed acme/demo #14" in out
    assert len(sent_replies) == 1
    assert "Resumed acme/demo #14" in sent_replies[0][1]


def test_s1_baseline_check_runs_against_clean_origin_not_dirty_working_tree(
    tmp_path: Path,
) -> None:
    import sys

    from hermes_runner.cli import _check_main_baseline
    from hermes_runner.config import GatesConfig
    from hermes_runner.worktree import WorktreeManager

    bare = tmp_path / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-b", "main")

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "status.txt").write_text("healthy\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "healthy main")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-u", "origin", "main")

    gates = GatesConfig(
        test=f"{sys.executable} -c \"assert open('status.txt').read().strip() == 'healthy'\""
    )
    wt_mgr = WorktreeManager(repo, default_branch="main")

    # Dirty working tree should NOT make healthy origin/main look red
    (repo / "status.txt").write_text("dirty-local-edit\n", encoding="utf-8")
    passed, _detail = _check_main_baseline(repo, wt_mgr, gates)
    assert passed is True

    # Reverse: broken origin/main must NOT look green just because local working tree is fixed
    _git(repo, "checkout", "--", "status.txt")
    (repo / "status.txt").write_text("broken\n", encoding="utf-8")
    _git(repo, "add", "status.txt")
    _git(repo, "commit", "-m", "break main")
    _git(repo, "push", "origin", "main")
    (repo / "status.txt").write_text("healthy\n", encoding="utf-8")

    passed_broken, _detail = _check_main_baseline(repo, wt_mgr, gates)
    assert passed_broken is False


def test_push_opens_a_pr_with_the_runners_own_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hermes_runner.cli as cli

    (tmp_path / ".worktrees" / "issue-7").mkdir(parents=True)
    cfg = RepoConfig(repo="acme/demo")
    calls: dict[str, object] = {}

    class FakeGH:
        def __init__(self, repo: str, *, cwd: Path) -> None:
            calls["gh"] = (repo, cwd)

        def get_issue(self, n: int) -> object:
            return type("I", (), {"title": "Thing"})()

        def list_open_prs_for_branch(self, branch: str) -> list[dict[str, str]]:
            return []

        def create_pr(self, **kwargs: object) -> str:
            calls["pr"] = kwargs["head"]
            return "https://github.com/acme/demo/pull/1"

        def swap_labels(self, n: int, **kwargs: object) -> None:
            calls["labels"] = kwargs

    class FakeWT(cli.WorktreeManager):
        def commit_if_dirty(self, wt_path: Path, message: str) -> bool:
            return False

        def push(self, wt_path: Path, branch: str) -> None:
            calls["push"] = (wt_path, branch, self.blocked_secret_globs)

    monkeypatch.setattr(cli, "GitHubClient", FakeGH)
    monkeypatch.setattr(cli, "WorktreeManager", FakeWT)
    ok, msg = cli._push_worktree_for_repo(tmp_path, cfg, 7)
    assert ok and "pull/1" in msg
    assert calls["gh"] == ("acme/demo", tmp_path)
    assert calls["push"] == (
        tmp_path / ".worktrees" / "issue-7",
        "issue-7",
        tuple(cfg.security.blocked_secret_globs),
    )
    assert calls["pr"] == "issue-7"
