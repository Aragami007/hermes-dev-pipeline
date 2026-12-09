"""Self-calibrating estimator, 5h combined-pool bin-packer, and 429 handling (B1-B4)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from hermes_runner.config import RepoConfig
from hermes_runner.gatekeeper import parse_blocked_by
from hermes_runner.github import Issue
from hermes_runner.router import classify_issue, count_acceptance_criteria
from hermes_runner.state import StateStore

COLD_START_ESTIMATES: dict[str, int] = {
    "standard-risk": 350_000,
    "high-risk": 650_000,
}

REVIEW_TOKEN_RESERVATIONS: dict[str, int] = {
    "fast": 6_000,
    "standard": 25_000,
    "heavy": 50_000,
}


def estimate_issue_tokens(
    issue: Issue,
    risk_tier: str,
    state: StateStore,
    repo: str,
) -> int:
    """Estimate uncached tokens from rolling median + acceptance-criteria S/M/L factor (B1)."""
    median = state.median_uncached_tokens(repo, risk_tier)
    base = median if median is not None else COLD_START_ESTIMATES.get(risk_tier, 350_000)

    ac = count_acceptance_criteria(issue.body)
    if ac <= 2:
        multiplier = 0.75
    elif ac <= 5:
        multiplier = 1.0
    else:
        multiplier = 1.35
    return int(base * multiplier)


@dataclass(frozen=True)
class PlannedItem:
    issue_number: int
    title: str
    tier: str
    risk_tier: str
    provider: str
    model: str
    estimated_tokens: int
    blocked_by: list[int] = field(default_factory=list)


@dataclass
class WindowPlan:
    window_index: int
    items: list[PlannedItem] = field(default_factory=list)
    provider_tokens: dict[str, int] = field(default_factory=dict)
    provider_utilization_pct: dict[str, int] = field(default_factory=dict)


@dataclass
class ExecutionPlan:
    repo: str
    window_hours: int
    safety_reserve_pct: int
    windows: list[WindowPlan] = field(default_factory=list)
    unscheduled: list[int] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _provider_limits(config: RepoConfig, state: StateStore) -> dict[str, int]:
    reserve = max(0, min(95, config.quota.safety_reserve_pct))
    limits: dict[str, int] = {}
    for pname, pconf in config.quota.providers.items():
        cap = pconf.max_uncached_tokens_per_window
        calibrated = state.get_calibrated_cap(pname)
        if calibrated is not None:
            cap = min(cap, calibrated)
        limits[pname] = max(1, int(cap * (100 - reserve) / 100))
    return limits


def _topological_sort(issues: list[Issue]) -> list[Issue]:
    by_num = {i.number: i for i in issues}
    deps = {i.number: [b for b in parse_blocked_by(i.body) if b in by_num] for i in issues}
    visited: set[int] = set()
    ordered: list[Issue] = []

    def visit(num: int, stack: set[int]) -> None:
        if num in visited or num in stack:
            return
        stack.add(num)
        for dep in deps.get(num, []):
            visit(dep, stack)
        stack.remove(num)
        visited.add(num)
        ordered.append(by_num[num])

    for issue in issues:
        visit(issue.number, set())
    return ordered


def plan_backlog(
    issues: list[Issue],
    config: RepoConfig,
    state: StateStore,
    *,
    overrides: dict[int, str] | None = None,
    now: float | None = None,
    max_windows: int = 8,
) -> ExecutionPlan:
    """0-token combined-pool multi-window bin-packer across all authenticated providers (B3, B4)."""
    limits = _provider_limits(config, state)
    reserve = max(0, min(95, config.quota.safety_reserve_pct))

    # Window 1 starts with live rolling 5h consumption; later windows start at 0.
    window_usage: list[dict[str, int]] = [
        {
            p: state.window_uncached_tokens(p, window_hours=config.quota.window_hours, now=now)
            for p in limits
        }
    ]
    window_items: list[list[PlannedItem]] = [[]]
    daily_free_used: dict[str, int] = {
        p: state.daily_free_requests(p, now=now)
        for p, pc in config.quota.providers.items()
        if pc.max_free_requests_per_day is not None
    }

    assigned_window: dict[int, int] = {}
    unscheduled: list[int] = []

    for issue in _topological_sort(issues):
        tier, risk_tier = classify_issue(issue, overrides=overrides)
        est = estimate_issue_tokens(issue, risk_tier, state, config.repo)
        tier_cfg = config.models.tiers.get(tier)
        if not tier_cfg or not tier_cfg.chain:
            unscheduled.append(issue.number)
            continue

        blockers = parse_blocked_by(issue.body)
        min_win = 0
        for b in blockers:
            if b in assigned_window:
                min_win = max(min_win, assigned_window[b] + 1)

        placed = False
        review_reserve = REVIEW_TOKEN_RESERVATIONS.get(tier, 25_000)

        for w_idx in range(min_win, max_windows):
            while len(window_usage) <= w_idx:
                window_usage.append(dict.fromkeys(limits, 0))
                window_items.append([])

            usage = window_usage[w_idx]
            for spec in tier_cfg.chain:
                if w_idx == 0 and state.is_cooled_down(spec.provider, spec.model, now=now):
                    continue
                pconf = config.quota.providers.get(spec.provider)
                if spec.is_free and pconf and pconf.max_free_requests_per_day is not None:
                    rpd_limit = int(pconf.max_free_requests_per_day * (100 - reserve) / 100)
                    if daily_free_used.get(spec.provider, 0) + 15 > rpd_limit:
                        continue

                limit = limits.get(spec.provider)
                cur = usage.get(spec.provider, 0)
                # :free specs are bounded by RPD above, never by the paid token cap (W2).
                if not spec.is_free:
                    if limit is not None and cur > 0 and cur + est > limit:
                        continue
                    if limit is not None and cur >= limit:
                        continue
                    usage[spec.provider] = cur + est
                if "agy" in limits:
                    usage["agy"] = usage.get("agy", 0) + review_reserve
                if spec.is_free and spec.provider in daily_free_used:
                    daily_free_used[spec.provider] += 15

                window_items[w_idx].append(
                    PlannedItem(
                        issue_number=issue.number,
                        title=issue.title,
                        tier=tier,
                        risk_tier=risk_tier,
                        provider=spec.provider,
                        model=spec.model,
                        estimated_tokens=est,
                        blocked_by=blockers,
                    )
                )
                assigned_window[issue.number] = w_idx
                placed = True
                break
            if placed:
                break

        if not placed:
            unscheduled.append(issue.number)

    windows: list[WindowPlan] = []
    for idx, items in enumerate(window_items):
        if not items and idx > 0:
            continue
        usage = window_usage[idx]
        util_pct: dict[str, int] = {}
        for p, used in usage.items():
            full_cap = (
                config.quota.providers[p].max_uncached_tokens_per_window
                if p in config.quota.providers
                else 0
            )
            util_pct[p] = min(100, int(round(used * 100 / full_cap))) if full_cap > 0 else 0
        windows.append(
            WindowPlan(
                window_index=idx + 1,
                items=items,
                provider_tokens=dict(usage),
                provider_utilization_pct=util_pct,
            )
        )

    return ExecutionPlan(
        repo=config.repo,
        window_hours=config.quota.window_hours,
        safety_reserve_pct=config.quota.safety_reserve_pct,
        windows=windows,
        unscheduled=unscheduled,
    )


def handle_429(
    provider: str,
    model: str,
    state: StateStore,
    *,
    cooldown_seconds: int = 900,
    window_hours: int = 5,
    now: float | None = None,
) -> int:
    """Record per-model cooldown and auto-calibrate provider 5h ceiling on 429 (B2, W2)."""
    state.set_cooldown(provider, model, cooldown_seconds, reason="429 rate-limit", now=now)
    return state.record_429_calibration(provider, window_hours=window_hours, margin=0.10, now=now)
