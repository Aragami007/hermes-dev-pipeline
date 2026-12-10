"""Configuration loaders with trusted-branch enforcement (X2, P1)."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


class ConfigError(Exception):
    """Base configuration error."""


class UntrustedConfigError(ConfigError):
    """Raised when trusted origin/<default_branch> config cannot be loaded."""


def default_config_path() -> Path:
    """Return XDG path for global repos.yaml (P1)."""
    override = os.environ.get("HERMES_RUNNER_CONFIG")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "hermes-runner" / "repos.yaml"


def default_state_dir() -> Path:
    """Return XDG directory for SQLite ledger and lockfiles (P1)."""
    override = os.environ.get("HERMES_RUNNER_STATE_DIR")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "state"
    return base / "hermes-runner"


@dataclass(frozen=True)
class RegisteredRepo:
    path: Path
    approval_mode: str = "whatsapp-plan"
    enabled: bool = True
    name: str | None = None


@dataclass(frozen=True)
class ReposRegistry:
    max_workers: int = 2
    repos: list[RegisteredRepo] = field(default_factory=list)


@dataclass(frozen=True)
class SecurityConfig:
    require_trusted_author: bool = True
    allowed_authors: list[str] = field(default_factory=list)
    blocked_secret_globs: list[str] = field(
        default_factory=lambda: [".env", ".env.*", "*.pem", "*.key", "id_rsa*"]
    )


@dataclass(frozen=True)
class NotificationsConfig:
    enabled: bool = False
    provider: str = "hermes-send"
    target: str = "whatsapp"
    events: list[str] = field(
        default_factory=lambda: ["stage", "decision", "pr_opened", "needs_human"]
    )
    github_progress_comment: bool = True
    webhook_url: str = ""


@dataclass(frozen=True)
class ProviderQuotaConfig:
    max_uncached_tokens_per_window: int = 2_000_000
    max_free_requests_per_day: int | None = None


@dataclass(frozen=True)
class QuotaConfig:
    window_hours: int = 5
    safety_reserve_pct: int = 20
    approval_mode: str = "whatsapp-plan"
    providers: dict[str, ProviderQuotaConfig] = field(default_factory=dict)
    max_total_tokens_per_issue: int | None = None

    def __post_init__(self) -> None:
        limit = self.max_total_tokens_per_issue
        if limit is not None and (type(limit) is not int or limit <= 0):
            raise ConfigError("quota.max_total_tokens_per_issue must be a positive integer or null")


@dataclass(frozen=True)
class GatesConfig:
    auto_fix: list[str] = field(default_factory=list)
    test: str = ""
    lint: str = ""
    format_check: str = ""
    timeout_seconds: int = 300


@dataclass(frozen=True)
class WorkerConfig:
    engine: str = "hermes"
    profile: str = "issue-runner"
    toolsets: list[str] = field(default_factory=lambda: ["terminal", "file", "search"])
    skills: list[str] = field(default_factory=lambda: ["tdd", "ponytail"])
    test_fix_max_turns: int = 8
    review_fix_max_turns: int = 10
    log_tail_lines: int = 80
    custom_command: list[str] = field(default_factory=list)
    test_fix_max_attempts: int = 2
    fresh_gate_repairs: bool = False
    runner_owns_checks: bool = False


@dataclass(frozen=True)
class ModelSpec:
    provider: str
    model: str
    reasoning: str = "medium"
    engine: str | None = None

    @property
    def is_free(self) -> bool:
        return self.model.endswith(":free") or self.model == "openrouter/free"


@dataclass(frozen=True)
class TierConfig:
    max_turns: int = 25
    run_budget_seconds: int = 900
    review_effort: str = "high"
    chain: list[ModelSpec] = field(default_factory=list)
    escalate_from_fast: bool = False
    allow_downgrade: bool = True


@dataclass(frozen=True)
class ReviewEngineSpec:
    engine: str = "agy"
    effort: str = "high"
    provider: str | None = None
    model: str | None = None
    reasoning: str | None = None


@dataclass(frozen=True)
class ReviewConfig:
    timeout_seconds: int = 300
    disable_slash_commands: bool = True
    max_diff_files_standard: int = 25
    max_diff_lines_standard: int = 1500
    chain: list[ReviewEngineSpec] = field(
        default_factory=lambda: [
            ReviewEngineSpec(engine="agy", effort="high"),
            ReviewEngineSpec(engine="hermes", provider="openai-codex"),
        ]
    )


@dataclass(frozen=True)
class ModelsConfig:
    tiers: dict[str, TierConfig] = field(default_factory=dict)
    review: ReviewConfig = field(default_factory=ReviewConfig)


@dataclass(frozen=True)
class RepoConfig:
    repo: str
    default_branch: str = "main"
    max_workers: int = 1
    # human-review: PR opens ready for review; human-draft: opens as a draft. A human merges.
    merge_policy: str = "human-review"
    security: SecurityConfig = field(default_factory=SecurityConfig)
    notifications: NotificationsConfig = field(default_factory=NotificationsConfig)
    quota: QuotaConfig = field(default_factory=QuotaConfig)
    gates: GatesConfig = field(default_factory=GatesConfig)
    worker: WorkerConfig = field(default_factory=WorkerConfig)
    models: ModelsConfig = field(default_factory=ModelsConfig)


def _default_tiers() -> dict[str, TierConfig]:
    return {
        "fast": TierConfig(
            max_turns=15,
            run_budget_seconds=600,
            review_effort="low",
            chain=[
                ModelSpec("openrouter", "qwen/qwen3-coder:free", "low"),
                ModelSpec("openrouter", "mistralai/devstral-small:free", "low"),
                ModelSpec("openrouter", "openrouter/free", "low"),
                ModelSpec("copilot", "auto", "low"),
            ],
        ),
        "standard": TierConfig(
            max_turns=25,
            run_budget_seconds=900,
            review_effort="medium",
            escalate_from_fast=True,
            chain=[
                ModelSpec("openrouter", "qwen/qwen3-coder:free", "medium"),
                ModelSpec("openrouter", "deepseek/deepseek-r1:free", "medium"),
                ModelSpec("openrouter", "openrouter/free", "medium"),
                ModelSpec("copilot", "auto", "medium"),
                ModelSpec("openai-codex", "gpt-6.1-sol", "medium"),
                ModelSpec("agy", "auto", "medium"),
            ],
        ),
        "heavy": TierConfig(
            max_turns=35,
            run_budget_seconds=1200,
            review_effort="high",
            allow_downgrade=False,
            chain=[
                ModelSpec("openai-codex", "gpt-6.1-sol", "high"),
                ModelSpec("agy", "auto", "high"),
                ModelSpec("anthropic", "auto", "high"),
            ],
        ),
    }


def load_repos_registry(path: Path | None = None) -> ReposRegistry:
    """Load global ~/.config/hermes-runner/repos.yaml."""
    cfg_path = path or default_config_path()
    if not cfg_path.exists():
        return ReposRegistry()
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ConfigError(f"Invalid repos registry YAML in {cfg_path}")
    max_workers = int(raw.get("max_workers", 2))
    repos: list[RegisteredRepo] = []
    for item in raw.get("repos", []) or []:
        if isinstance(item, str):
            repos.append(RegisteredRepo(path=Path(item).expanduser()))
        elif isinstance(item, dict) and "path" in item:
            raw_name = item.get("name") or item.get("repo")
            repos.append(
                RegisteredRepo(
                    path=Path(str(item["path"])).expanduser(),
                    approval_mode=str(item.get("approval_mode", "whatsapp-plan")),
                    enabled=bool(item.get("enabled", True)),
                    name=str(raw_name) if raw_name else None,
                )
            )
    return ReposRegistry(max_workers=max_workers, repos=repos)


def _git_show(repo_path: Path, ref_and_path: str) -> str | None:
    try:
        res = subprocess.run(
            ["git", "show", ref_and_path],
            cwd=repo_path,
            shell=False,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if res.returncode != 0:
        return None
    return res.stdout


def _detect_default_branch(repo_path: Path) -> str:
    try:
        res = subprocess.run(
            ["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
            cwd=repo_path,
            shell=False,
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            ref = res.stdout.strip()
            return ref.removeprefix("origin/")
    except OSError:
        pass
    local_cfg = repo_path / ".hermes" / "repo.yaml"
    if local_cfg.exists():
        try:
            raw = yaml.safe_load(local_cfg.read_text(encoding="utf-8")) or {}
            if isinstance(raw, dict) and raw.get("default_branch"):
                return str(raw["default_branch"])
        except yaml.YAMLError:
            pass
    return "main"


def _parse_repo_config(data: dict[str, Any]) -> RepoConfig:
    sec_raw = data.get("security") or {}
    security = SecurityConfig(
        require_trusted_author=bool(sec_raw.get("require_trusted_author", True)),
        allowed_authors=[str(a) for a in (sec_raw.get("allowed_authors") or [])],
        blocked_secret_globs=[
            str(g)
            for g in (
                sec_raw.get("blocked_secret_globs")
                or [".env", ".env.*", "*.pem", "*.key", "id_rsa*"]
            )
        ],
    )

    notif_raw = data.get("notifications") or {}
    notifications = NotificationsConfig(
        enabled=bool(notif_raw.get("enabled", False)),
        provider=str(notif_raw.get("provider", "hermes-send")),
        target=str(notif_raw.get("target", "whatsapp")),
        events=[
            str(e)
            for e in (notif_raw.get("events") or ["stage", "decision", "pr_opened", "needs_human"])
        ],
        github_progress_comment=bool(notif_raw.get("github_progress_comment", True)),
        webhook_url=str(notif_raw.get("webhook_url", "")),
    )

    quota_raw = data.get("quota") or {}
    providers: dict[str, ProviderQuotaConfig] = {}
    for pname, pval in (quota_raw.get("providers") or {}).items():
        if isinstance(pval, dict):
            providers[str(pname)] = ProviderQuotaConfig(
                max_uncached_tokens_per_window=int(
                    pval.get("max_uncached_tokens_per_window", 2_000_000)
                ),
                max_free_requests_per_day=(
                    int(pval["max_free_requests_per_day"])
                    if pval.get("max_free_requests_per_day") is not None
                    else None
                ),
            )
    quota = QuotaConfig(
        window_hours=int(quota_raw.get("window_hours", 5)),
        safety_reserve_pct=int(quota_raw.get("safety_reserve_pct", 20)),
        approval_mode=str(quota_raw.get("approval_mode", "whatsapp-plan")),
        max_total_tokens_per_issue=quota_raw.get("max_total_tokens_per_issue"),
        providers=providers,
    )

    gates_raw = data.get("gates") or {}
    gates = GatesConfig(
        auto_fix=[str(c) for c in (gates_raw.get("auto_fix") or [])],
        test=str(gates_raw.get("test", "")),
        lint=str(gates_raw.get("lint", "")),
        format_check=str(gates_raw.get("format_check", "")),
        timeout_seconds=int(gates_raw.get("timeout_seconds", 300)),
    )

    worker_raw = data.get("worker") or {}
    worker = WorkerConfig(
        engine=str(worker_raw.get("engine", "hermes")),
        profile=str(worker_raw.get("profile", "issue-runner")),
        toolsets=[str(t) for t in (worker_raw.get("toolsets") or ["terminal", "file", "search"])],
        skills=[str(s) for s in (worker_raw.get("skills") or ["tdd", "ponytail"])],
        test_fix_max_turns=int(worker_raw.get("test_fix_max_turns", 8)),
        test_fix_max_attempts=int(worker_raw.get("test_fix_max_attempts", 2)),
        fresh_gate_repairs=bool(worker_raw.get("fresh_gate_repairs", False)),
        runner_owns_checks=bool(worker_raw.get("runner_owns_checks", False)),
        review_fix_max_turns=int(worker_raw.get("review_fix_max_turns", 10)),
        log_tail_lines=int(worker_raw.get("log_tail_lines", 80)),
        custom_command=[str(c) for c in (worker_raw.get("custom_command") or [])],
    )

    models_raw = data.get("models") or {}
    tiers = _default_tiers()
    for tname, tval in (models_raw.get("tiers") or {}).items():
        if not isinstance(tval, dict):
            continue
        chain = [
            ModelSpec(
                provider=str(m["provider"]),
                model=str(m.get("model", "auto")),
                reasoning=str(m.get("reasoning", "medium")),
                engine=str(m["engine"]) if m.get("engine") else None,
            )
            for m in (tval.get("chain") or [])
            if isinstance(m, dict) and "provider" in m
        ]
        default_tier = tiers.get(str(tname), TierConfig())
        tiers[str(tname)] = TierConfig(
            max_turns=int(tval.get("max_turns", default_tier.max_turns)),
            run_budget_seconds=int(tval.get("run_budget_seconds", default_tier.run_budget_seconds)),
            review_effort=str(tval.get("review_effort", default_tier.review_effort)),
            chain=chain or default_tier.chain,
            escalate_from_fast=bool(
                tval.get("escalate_from_fast", default_tier.escalate_from_fast)
            ),
            allow_downgrade=bool(tval.get("allow_downgrade", default_tier.allow_downgrade)),
        )

    rev_raw = models_raw.get("review") or {}
    rev_chain_raw = rev_raw.get("chain")
    rev_chain = (
        [
            ReviewEngineSpec(
                engine=str(r.get("engine", "agy")),
                effort=str(r.get("effort", "high")),
                provider=str(r["provider"]) if r.get("provider") else None,
                model=str(r["model"]) if r.get("model") else None,
                reasoning=str(r["reasoning"]) if r.get("reasoning") else None,
            )
            for r in rev_chain_raw
            if isinstance(r, dict)
        ]
        if rev_chain_raw
        else ReviewConfig().chain
    )
    review = ReviewConfig(
        timeout_seconds=int(rev_raw.get("timeout_seconds", 300)),
        disable_slash_commands=bool(rev_raw.get("disable_slash_commands", True)),
        max_diff_files_standard=int(rev_raw.get("max_diff_files_standard", 25)),
        max_diff_lines_standard=int(rev_raw.get("max_diff_lines_standard", 1500)),
        chain=rev_chain,
    )

    return RepoConfig(
        repo=str(data.get("repo", "")),
        default_branch=str(data.get("default_branch", "main")),
        max_workers=int(data.get("max_workers", 1)),
        merge_policy=str(data.get("merge_policy", "human-review")),
        security=security,
        notifications=notifications,
        quota=quota,
        gates=gates,
        worker=worker,
        models=ModelsConfig(tiers=tiers, review=review),
    )


def load_repo_config(
    repo_path: Path,
    *,
    trusted_ref: str | None = None,
    allow_local_fallback: bool = False,
) -> RepoConfig:
    """Load .hermes/repo.yaml exclusively from trusted origin/<default_branch> (X2).

    Prevents a worker or PR from tampering with gates.* or security.* inside a worktree.
    """
    branch = _detect_default_branch(repo_path)
    ref = trusted_ref or f"origin/{branch}"
    raw_text = _git_show(repo_path, f"{ref}:.hermes/repo.yaml")
    if raw_text is None:
        if not allow_local_fallback:
            raise UntrustedConfigError(
                f"Cannot load trusted .hermes/repo.yaml from git ref '{ref}' in {repo_path}"
            )
        local_path = repo_path / ".hermes" / "repo.yaml"
        if not local_path.exists():
            raise ConfigError(f"Missing .hermes/repo.yaml in {repo_path}")
        raw_text = local_path.read_text(encoding="utf-8")

    data = yaml.safe_load(raw_text) or {}
    if not isinstance(data, dict):
        raise ConfigError(f"Invalid .hermes/repo.yaml in {repo_path}")
    return _parse_repo_config(data)
