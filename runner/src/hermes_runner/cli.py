"""CLI entrypoints for hermes-runner (poll, run-issue, plan, approve, decide, watch, status)."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

from hermes_runner.budget import plan_backlog
from hermes_runner.commands import dispatch_command, parse_command
from hermes_runner.config import (
    ConfigError,
    GatesConfig,
    RegisteredRepo,
    RepoConfig,
    default_config_path,
    default_state_dir,
    load_repo_config,
    load_repos_registry,
)
from hermes_runner.executor import IssueExecutor
from hermes_runner.gatekeeper import Gatekeeper, is_spec_or_epic
from hermes_runner.gates import run_gates
from hermes_runner.github import GitHubClient, GitHubError
from hermes_runner.notify import Notifier
from hermes_runner.state import LockError, StateStore, repo_lock
from hermes_runner.templates import format_whatsapp_plan
from hermes_runner.watch import render_dashboard, watch_loop
from hermes_runner.worktree import WorktreeManager


def _open_state() -> StateStore:
    home = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes").expanduser().resolve()
    profile = home / "profiles" / "issue-runner"
    shared_db = None
    try:
        if (
            (profile / "auth.json").samefile(home / "auth.json")
            and not (profile / "state.db").is_symlink()
            and (home / "state.db").is_file()
        ):
            shared_db = home / "state.db"
    except OSError:
        pass
    return StateStore(default_state_dir() / "state.db", shared_codex_db=shared_db)


def _resolve_repo_entry(
    target: str | None, repos: list[RegisteredRepo]
) -> tuple[Path, RepoConfig] | None:
    if target:
        p = Path(target).expanduser()
        if p.exists() and (p / ".hermes" / "repo.yaml").exists():
            return p, load_repo_config(p, allow_local_fallback=True)
        for entry in repos:
            try:
                cfg = load_repo_config(entry.path, allow_local_fallback=True)
            except ConfigError:
                continue
            if cfg.repo == target or entry.name == target or entry.path.name == target:
                return entry.path, cfg
        return None
    for entry in repos:
        if entry.enabled and entry.path.exists():
            try:
                return entry.path, load_repo_config(entry.path, allow_local_fallback=True)
            except ConfigError:
                continue
    return None


def _cmd_poll(_args: argparse.Namespace) -> int:
    registry = load_repos_registry()
    state = _open_state()
    try:
        for entry in registry.repos:
            if not entry.enabled or not entry.path.exists():
                continue
            lock_file = default_state_dir() / "locks" / f"{entry.path.name}.lock"
            try:
                with repo_lock(lock_file, non_blocking=True):
                    _poll_single_repo(entry, registry.max_workers, state)
            except LockError:
                continue
        return 0
    finally:
        state.close()


def _check_main_baseline(
    repo_path: Path, wt_mgr: WorktreeManager, gates: GatesConfig
) -> tuple[bool, str]:
    """Run S1 baseline gates against a clean origin/<default_branch> ref (S1)."""
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=repo_path,
        shell=False,
        capture_output=True,
        text=True,
        check=False,
    )
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_path,
        shell=False,
        capture_output=True,
        text=True,
        check=False,
    )
    origin_sha = wt_mgr.origin_head_sha()
    if (
        status.returncode == 0
        and not status.stdout.strip()
        and head.returncode == 0
        and head.stdout.strip() == origin_sha
    ):
        res = run_gates(repo_path, gates, run_auto_fix=False)
        return res.passed, res.output_tail or res.summary_line()

    tmp_dir = Path(tempfile.mkdtemp(prefix="hermes-baseline-"))
    try:
        add = subprocess.run(
            ["git", "worktree", "add", "--detach", str(tmp_dir), wt_mgr.base_ref()],
            cwd=repo_path,
            shell=False,
            capture_output=True,
            text=True,
            check=False,
        )
        if add.returncode != 0:
            return False, add.stderr.strip() or "failed to create clean baseline worktree"
        res = run_gates(tmp_dir, gates, run_auto_fix=False)
        return res.passed, res.output_tail or res.summary_line()
    finally:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(tmp_dir)],
            cwd=repo_path,
            shell=False,
            capture_output=True,
            text=True,
            check=False,
        )
        shutil.rmtree(tmp_dir, ignore_errors=True)
        subprocess.run(
            ["git", "worktree", "prune"],
            cwd=repo_path,
            shell=False,
            capture_output=True,
            text=True,
            check=False,
        )


def _poll_single_repo(entry: RegisteredRepo, global_max_workers: int, state: StateStore) -> None:
    try:
        cfg = load_repo_config(entry.path, allow_local_fallback=False)
    except ConfigError as exc:
        print(f"[skip] {entry.path}: {exc}", file=sys.stderr)
        return

    gh = GitHubClient(cfg.repo, cwd=entry.path)
    wt_mgr = WorktreeManager(
        entry.path,
        default_branch=cfg.default_branch,
        blocked_secret_globs=cfg.security.blocked_secret_globs,
    )
    notifier = Notifier(cfg.notifications)

    # 1. Clean up merged PR worktrees & sync STATE.md (B4, Z5)
    for run in state.list_runs(repo=cfg.repo, status="pr_opened"):
        branch = str(run.get("branch") or f"issue-{run['issue_number']}")
        if gh.is_pr_merged(branch):
            wt_mgr.cleanup_merged(
                int(run["issue_number"]),
                pr_title=str(run.get("title", "")),
                sync_state=True,
            )
            state.update_run(int(run["id"]), status="merged")

    # 2. Check /decide comments on awaiting_human runs (D3)
    trusted_users = {gh.repo_owner(), *cfg.security.allowed_authors}
    for run in state.list_runs(repo=cfg.repo, status="awaiting_human"):
        issue_num = int(run["issue_number"])
        reply = gh.find_decide_comment(issue_num, trusted_users=trusted_users)
        if reply is not None:
            choice, _actor = reply
            try:
                issue = gh.get_issue(issue_num)
                IssueExecutor(
                    config=cfg, state=state, gh=gh, worktrees=wt_mgr, notifier=notifier
                ).resume_decision(int(run["id"]), issue, choice)
            except (GitHubError, ValueError, RuntimeError) as exc:
                print(f"[decide-error] {cfg.repo} #{issue_num}: {exc}", file=sys.stderr)

    # 3. Dead PID recovery & S1 main baseline health
    def _check_main() -> tuple[bool, str]:
        return _check_main_baseline(entry.path, wt_mgr, cfg.gates)

    gk = Gatekeeper(cfg, state, gh, entry.path, main_health_checker=_check_main)
    gk.recover_dead_runs()

    try:
        issues = gh.list_issues(label="ready-for-agent", state="open")
    except GitHubError as exc:
        print(f"[gh-error] {cfg.repo}: {exc}", file=sys.stderr)
        return

    if not issues:
        return

    # 4. Plan approval gate (B4): propose plan once if whatsapp-plan is pending
    approval_mode = entry.approval_mode or cfg.quota.approval_mode
    candidates = [i for i in issues if not is_spec_or_epic(i)]
    stale = approval_mode == "whatsapp-plan" and gk.plan_is_stale(candidates)
    if approval_mode == "whatsapp-plan" and (stale or not gk.is_plan_approved(approval_mode)):
        existing_plan = state.get_plan(cfg.repo)
        if existing_plan is None or stale:
            plan = plan_backlog(
                [i for i in issues if not is_spec_or_epic(i)],
                cfg,
                state,
            )
            state.save_plan(cfg.repo, plan.to_dict(), status="pending")
            notifier.send("plan", format_whatsapp_plan(cfg.repo, plan))
        return

    wt_mgr.fetch_origin()
    head_sha = wt_mgr.origin_head_sha()
    main_healthy, main_msg = gk.check_main_health(head_sha)
    if not main_healthy:
        print(f"[main-red] {cfg.repo}: skipping dispatch ({main_msg})", file=sys.stderr)
        # Once per failing commit: a new push re-arms it.
        if state.claim_stall_alert(cfg.repo, f"main:{head_sha}"):
            notifier.send(
                "needs_human",
                f"🚨 **{cfg.repo}** · main is red at `{head_sha[:7]}`; nothing is dispatched "
                f"until it passes.\n> `{main_msg[-300:]}`",
            )
        return

    eligible, _skipped = gk.select_dispatchable(
        issues,
        global_max_workers=global_max_workers,
        global_active=state.active_run_count(),
        main_healthy=main_healthy,
        approval_mode=approval_mode,
    )

    plan_row = state.get_plan(cfg.repo)
    overrides = plan_row["overrides"] if plan_row else None
    executor = IssueExecutor(config=cfg, state=state, gh=gh, worktrees=wt_mgr, notifier=notifier)
    for issue in eligible:
        try:
            executor.run_issue(issue, overrides=overrides)
        except RuntimeError as exc:
            print(f"[defer] {cfg.repo} #{issue.number}: {exc}", file=sys.stderr)


def _cmd_run_issue(args: argparse.Namespace) -> int:
    repo_path = Path(args.repo_path).expanduser().resolve()
    cfg = load_repo_config(repo_path, allow_local_fallback=args.allow_local_config)
    state = _open_state()
    try:
        gh = GitHubClient(cfg.repo, cwd=repo_path)
        wt_mgr = WorktreeManager(
            repo_path,
            default_branch=cfg.default_branch,
            blocked_secret_globs=cfg.security.blocked_secret_globs,
        )
        issue = gh.get_issue(args.issue_number)
        lock_file = default_state_dir() / "locks" / f"{repo_path.name}.lock"
        with repo_lock(lock_file, non_blocking=True):
            run_id = IssueExecutor(config=cfg, state=state, gh=gh, worktrees=wt_mgr).run_issue(
                issue
            )
        run = state.get_run(run_id)
        print(f"Run #{run_id}: status={run['status'] if run else 'unknown'}")
        return 0 if run and run["status"] in ("pr_opened", "awaiting_human") else 1
    except (LockError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        state.close()


def _cmd_plan(args: argparse.Namespace) -> int:
    registry = load_repos_registry()
    resolved = _resolve_repo_entry(args.repo, registry.repos)
    if resolved is None:
        print("No matching registered repository found.", file=sys.stderr)
        return 1
    repo_path, cfg = resolved
    state = _open_state()
    try:
        gh = GitHubClient(cfg.repo, cwd=repo_path)
        issues = [
            i
            for i in gh.list_issues(label="ready-for-agent", state="open")
            if not is_spec_or_epic(i)
        ]
        existing = state.get_plan(cfg.repo)
        overrides = existing["overrides"] if existing else None
        plan = plan_backlog(issues, cfg, state, overrides=overrides)
        text = format_whatsapp_plan(cfg.repo, plan)
        print(text)
        if args.propose:
            state.save_plan(cfg.repo, plan.to_dict(), status="pending", overrides=overrides)
            Notifier(cfg.notifications).send("plan", text)
        return 0
    finally:
        state.close()


def _cmd_approve(args: argparse.Namespace) -> int:
    state = _open_state()
    try:
        state.set_plan_status(args.repo, "approved")
        print(f"Approved execution plan for {args.repo}.")
        return 0
    finally:
        state.close()


def _resume_decision_for_repo(
    repo_path: Path,
    cfg: RepoConfig,
    state: StateStore,
    issue_number: int,
    choice: str,
) -> tuple[bool, str]:
    lock_file = default_state_dir() / "locks" / f"{repo_path.name}.lock"
    try:
        with repo_lock(lock_file):
            run = state.get_latest_run(cfg.repo, issue_number)
            if not run or run["status"] != "awaiting_human":
                return False, f"No awaiting_human run found for {cfg.repo} #{issue_number}."
            gh = GitHubClient(cfg.repo, cwd=repo_path)
            wt_mgr = WorktreeManager(
                repo_path,
                default_branch=cfg.default_branch,
                blocked_secret_globs=cfg.security.blocked_secret_globs,
            )
            issue = gh.get_issue(issue_number)
            IssueExecutor(config=cfg, state=state, gh=gh, worktrees=wt_mgr).resume_decision(
                int(run["id"]), issue, choice
            )
    except (LockError, RuntimeError) as exc:
        return False, str(exc)
    return True, f"Resumed {cfg.repo} #{issue_number} with choice '{choice}'."


def _cmd_decide(args: argparse.Namespace) -> int:
    repo_path = Path(args.repo_path).expanduser().resolve()
    cfg = load_repo_config(repo_path, allow_local_fallback=args.allow_local_config)
    state = _open_state()
    try:
        ok, msg = _resume_decision_for_repo(repo_path, cfg, state, args.issue_number, args.choice)
        print(msg, file=sys.stdout if ok else sys.stderr)
        return 0 if ok else 1
    finally:
        state.close()


def _cmd_watch(args: argparse.Namespace) -> int:
    registry = load_repos_registry()
    resolved = _resolve_repo_entry(args.repo, registry.repos)
    cfg = resolved[1] if resolved else None
    repo_name = cfg.repo if cfg else args.repo
    state = _open_state()
    try:
        watch_loop(state, config=cfg, repo=repo_name, interval=args.interval, once=args.once)
        return 0
    finally:
        state.close()


def _cmd_status(args: argparse.Namespace) -> int:
    registry = load_repos_registry()
    resolved = _resolve_repo_entry(args.repo, registry.repos)
    cfg = resolved[1] if resolved else None
    repo_name = cfg.repo if cfg else args.repo
    state = _open_state()
    try:
        print(render_dashboard(state, config=cfg, repo=repo_name, color=sys.stdout.isatty()))
        return 0
    finally:
        state.close()


def _push_worktree_for_repo(
    repo_path: Path,
    cfg: RepoConfig,
    issue_num: int,
) -> tuple[bool, str]:
    """Commit, secret-check, push `issue-<N>` worktree, and open a PR at 0 tokens."""
    wt_mgr = WorktreeManager(
        repo_path,
        default_branch=cfg.default_branch,
        blocked_secret_globs=cfg.security.blocked_secret_globs,
    )
    wt_path = wt_mgr.worktree_path(issue_num)
    if not wt_path.exists():
        return False, f"No worktree found at {wt_path} for #{issue_num}."
    gh = GitHubClient(cfg.repo, cwd=repo_path)
    issue = gh.get_issue(issue_num)
    title = issue.title if issue else f"Issue #{issue_num}"
    wt_mgr.commit_if_dirty(wt_path, f"feat: resolve #{issue_num} ({title})")
    wt_mgr.push(wt_path, wt_mgr.branch_name(issue_num))
    existing = gh.list_open_prs_for_branch(f"issue-{issue_num}")
    if existing:
        pr_url = str(existing[0].get("url") or "")
        return True, f"🚀 Pushed `issue-{issue_num}` (existing PR: {pr_url})"
    pr_url = gh.create_pr(
        head=f"issue-{issue_num}",
        base=cfg.default_branch,
        title=f"feat: {title} (#{issue_num})",
        body=f"Automated worktree push for issue #{issue_num}.\n\nCloses #{issue_num}\n",
        draft=cfg.merge_policy == "human-draft",
    )
    gh.swap_labels(issue_num, add=[], remove=["in-progress", "needs-human", "ready-for-agent"])
    return True, f"🚀 Pushed `issue-{issue_num}` & opened PR: {pr_url}"


def _cmd_push(args: argparse.Namespace) -> int:
    registry = load_repos_registry()
    resolved = _resolve_repo_entry(args.repo, registry.repos)
    if resolved is None:
        print(f"No matching repository found for '{args.repo}'.", file=sys.stderr)
        return 2
    repo_path, _ = resolved
    cfg = load_repo_config(repo_path, allow_local_fallback=args.allow_local_config)
    ok, msg = _push_worktree_for_repo(repo_path, cfg, args.issue_number)
    print(msg)
    if ok:
        Notifier(cfg.notifications).send("pr_opened", msg)
    return 0 if ok else 1


def _cmd_command(args: argparse.Namespace) -> int:
    text = " ".join(args.text)
    parsed = parse_command(text)
    if parsed is None:
        return 2
    state = _open_state()
    try:
        registry = load_repos_registry()
        resolved = _resolve_repo_entry(parsed.repo, registry.repos)
        default_repo = resolved[1].repo if resolved else None

        def _on_decide(repo_name: str | None, issue_num: int, choice: str) -> str:
            target = _resolve_repo_entry(repo_name, registry.repos) or resolved
            if target is None:
                return f"No matching repository found for #{issue_num}."
            target_path, _ = target
            trusted_cfg = load_repo_config(
                target_path, allow_local_fallback=args.allow_local_config
            )
            _ok, msg = _resume_decision_for_repo(target_path, trusted_cfg, state, issue_num, choice)
            return msg

        def _on_push(repo_name: str | None, issue_num: int) -> str:
            target = _resolve_repo_entry(repo_name, registry.repos) or resolved
            if target is None:
                return f"No matching repository found for #{issue_num}."
            target_path, _ = target
            trusted_cfg = load_repo_config(
                target_path, allow_local_fallback=args.allow_local_config
            )
            _ok, msg = _push_worktree_for_repo(target_path, trusted_cfg, issue_num)
            return msg

        reply = dispatch_command(
            parsed,
            state,
            default_repo=default_repo,
            on_decide=_on_decide,
            on_push=_on_push,
        )
        print(reply)
        if args.reply and resolved is not None:
            Notifier(resolved[1].notifications).send("command", reply)
        return 0
    finally:
        state.close()


def _cmd_doctor(_args: argparse.Namespace) -> int:
    ok_all = True

    def _report(name: str, ok: bool, detail: str) -> None:
        nonlocal ok_all
        if not ok:
            ok_all = False
        glyph = "OK" if ok else "WARN"
        print(f"[{glyph}] {name}: {detail}")

    for binary in ("git", "gh", "hermes", "agy"):
        path = shutil.which(binary)
        _report(binary, path is not None, path or "not found on PATH")

    if shutil.which("gh"):
        res = subprocess.run(
            ["gh", "auth", "status"],
            shell=False,
            capture_output=True,
            text=True,
            check=False,
        )
        _report(
            "gh auth",
            res.returncode == 0,
            "authenticated" if res.returncode == 0 else res.stderr.strip(),
        )

    hermes_home_env = os.environ.get("HERMES_HOME")
    hermes_home = Path(hermes_home_env).expanduser() if hermes_home_env else Path.home() / ".hermes"
    profile_dir = hermes_home / "profiles" / "issue-runner"
    _report(
        "hermes -p issue-runner profile",
        profile_dir.exists(),
        str(profile_dir) if profile_dir.exists() else f"missing ({profile_dir})",
    )

    cfg_path = default_config_path()
    if cfg_path.exists():
        try:
            reg = load_repos_registry(cfg_path)
            _report(
                "repos.yaml",
                True,
                f"{cfg_path} ({len(reg.repos)} repos, max_workers={reg.max_workers})",
            )
            for entry in reg.repos:
                try:
                    rcfg = load_repo_config(entry.path, allow_local_fallback=True)
                    _report(
                        f"repo {rcfg.repo}", True, f"{entry.path} (engine={rcfg.worker.engine})"
                    )
                except ConfigError as exc:
                    _report(f"repo {entry.path}", False, str(exc))
        except ConfigError as exc:
            _report("repos.yaml", False, str(exc))
    else:
        _report("repos.yaml", False, f"not found at {cfg_path}")

    return 0 if ok_all else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hermes-runner",
        description="Zero-token local GitHub issue orchestrator for 1:1 coding sessions.",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    sub.add_parser("poll", help="Single poll pass across registered repositories").set_defaults(
        func=_cmd_poll
    )

    p_run = sub.add_parser("run-issue", help="Run a single GitHub issue in an isolated worktree")
    p_run.add_argument("repo_path")
    p_run.add_argument("issue_number", type=int)
    p_run.add_argument("--allow-local-config", action="store_true")
    p_run.set_defaults(func=_cmd_run_issue)

    p_plan = sub.add_parser("plan", help="0-token multi-window 5h forecast")
    p_plan.add_argument("repo", nargs="?")
    p_plan.add_argument(
        "--propose", action="store_true", help="Save pending plan & send to WhatsApp"
    )
    p_plan.set_defaults(func=_cmd_plan)

    p_app = sub.add_parser("approve", help="Approve pending execution plan for a repo")
    p_app.add_argument("repo")
    p_app.set_defaults(func=_cmd_approve)

    p_dec = sub.add_parser("decide", help="Relay human decision to an awaiting_human session")
    p_dec.add_argument("repo_path")
    p_dec.add_argument("issue_number", type=int)
    p_dec.add_argument("choice")
    p_dec.add_argument("--allow-local-config", action="store_true")
    p_dec.set_defaults(func=_cmd_decide)

    p_watch = sub.add_parser("watch", help="Live ANSI checkpoint dashboard")
    p_watch.add_argument("repo", nargs="?")
    p_watch.add_argument("--interval", type=float, default=2.0)
    p_watch.add_argument("--once", action="store_true")
    p_watch.set_defaults(func=_cmd_watch)

    p_status = sub.add_parser("status", help="One-shot snapshot of runs and quota")
    p_status.add_argument("repo", nargs="?")
    p_status.set_defaults(func=_cmd_status)

    p_push = sub.add_parser(
        "push", help="0-token worktree commit, secret-guarded push, and PR creation"
    )
    p_push.add_argument("repo")
    p_push.add_argument("issue_number", type=int)
    p_push.add_argument("--allow-local-config", action="store_true")
    p_push.set_defaults(func=_cmd_push)

    p_cmd = sub.add_parser("command", help="0-token pre-LLM WhatsApp/Discord command handler")
    p_cmd.add_argument(
        "--reply",
        action="store_true",
        help="Send the 0-token confirmation reply via configured Notifier",
    )
    p_cmd.add_argument("--allow-local-config", action="store_true")
    p_cmd.add_argument("text", nargs="+")
    p_cmd.set_defaults(func=_cmd_command)

    sub.add_parser("doctor", help="Check CLI tools, auth, profile, and YAML configs").set_defaults(
        func=_cmd_doctor
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
