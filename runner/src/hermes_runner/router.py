"""Deterministic 0-token 3-tier complexity router and free-first 80%-cap chain walker (B3, W2)."""

from __future__ import annotations

import re
from dataclasses import dataclass

from hermes_runner.config import ModelSpec, RepoConfig
from hermes_runner.github import Issue
from hermes_runner.state import StateStore

_CHECKBOX_RE = re.compile(r"(?m)^\s*-\s*\[[ xX]\]\s+")
_RISK_SECTION_RE = re.compile(r"(?is)^##\s*risk\s*tier\s*$\s*([a-z-]+)", re.MULTILINE)
_HEAVY_KEYWORDS = frozenset(
    {"auth", "oauth", "security", "migration", "concurrency", "locking", "schema"}
)
_FAST_LABELS = frozenset({"docs", "chore", "typo", "config", "fast"})
_HEAVY_LABELS = frozenset({"high-risk", "heavy", "security", "migration"})


def count_acceptance_criteria(body: str) -> int:
    return len(_CHECKBOX_RE.findall(body))


def resolve_risk_tier(issue: Issue) -> str:
    """Resolve `high-risk` vs `standard-risk` from labels or `## Risk tier` body section."""
    lower_labels = {lbl.lower() for lbl in issue.labels}
    if "high-risk" in lower_labels:
        return "high-risk"
    if "standard-risk" in lower_labels:
        return "standard-risk"
    match = _RISK_SECTION_RE.search(issue.body)
    if match and match.group(1).strip().lower().startswith("high"):
        return "high-risk"
    return "standard-risk"


def classify_issue(
    issue: Issue,
    *,
    overrides: dict[int, str] | None = None,
) -> tuple[str, str]:
    """Deterministically classify issue into (tier, risk_tier) at 0 tokens (B3)."""
    risk_tier = resolve_risk_tier(issue)
    if overrides and issue.number in overrides:
        chosen = overrides[issue.number].lower()
        if chosen in ("fast", "standard", "heavy"):
            return chosen, risk_tier

    lower_labels = {lbl.lower() for lbl in issue.labels}
    ac_count = count_acceptance_criteria(issue.body)
    words = set(re.findall(r"[a-z]+", f"{issue.title} {issue.body}".lower()))

    explicit_standard = "standard-risk" in lower_labels
    if risk_tier == "high-risk" or lower_labels & _HEAVY_LABELS or ac_count >= 6:
        return "heavy", risk_tier
    if not explicit_standard and (words & _HEAVY_KEYWORDS):
        return "heavy", risk_tier
    if (lower_labels & _FAST_LABELS) or (0 < ac_count <= 2 and len(issue.body) < 600):
        return "fast", risk_tier
    if ac_count == 0 and len(issue.body) < 300:
        return "fast", risk_tier
    return "standard", risk_tier


@dataclass(frozen=True)
class RouteDecision:
    tier: str
    risk_tier: str
    provider: str
    model: str
    reasoning: str
    is_free: bool
    engine: str | None = None
    escalated_from: str | None = None


class Router:
    """Walks a tier's ordered free-first chain respecting 80% 5h caps, RPD, and 429 cooldowns."""

    def __init__(self, config: RepoConfig, state: StateStore) -> None:
        self.config = config
        self.state = state

    def provider_effective_limit(self, provider: str) -> int | None:
        """Return 80% (1 - safety_reserve_pct) of configured or 429-calibrated 5h cap."""
        pconf = self.config.quota.providers.get(provider)
        calibrated = self.state.get_calibrated_cap(provider)
        if pconf is None and calibrated is None:
            return None
        base_cap = pconf.max_uncached_tokens_per_window if pconf else calibrated
        assert base_cap is not None
        if calibrated is not None:
            base_cap = min(base_cap, calibrated)
        reserve = max(0, min(95, self.config.quota.safety_reserve_pct))
        return int(base_cap * (100 - reserve) / 100)

    def _is_rpd_exhausted(self, provider: str, *, now: float | None = None) -> bool:
        pconf = self.config.quota.providers.get(provider)
        if not pconf or pconf.max_free_requests_per_day is None:
            return False
        reserve = max(0, min(95, self.config.quota.safety_reserve_pct))
        rpd_limit = int(pconf.max_free_requests_per_day * (100 - reserve) / 100)
        return self.state.daily_free_requests(provider, now=now) >= rpd_limit

    def _spec_eligible(
        self,
        spec: ModelSpec,
        estimated_tokens: int,
        *,
        skip_free: bool = False,
        exclude: set[tuple[str, str]] | None = None,
        now: float | None = None,
    ) -> bool:
        if exclude and (spec.provider, spec.model) in exclude:
            return False
        if skip_free and spec.is_free:
            return False
        if self.state.is_cooled_down(spec.provider, spec.model, now=now):
            return False
        if spec.is_free and self._is_rpd_exhausted(spec.provider, now=now):
            return False

        limit = self.provider_effective_limit(spec.provider)
        if limit is not None:
            used = self.state.window_uncached_tokens(
                spec.provider,
                window_hours=self.config.quota.window_hours,
                now=now,
            )
            if used > 0 and used + estimated_tokens > limit:
                return False
            if used >= limit:
                return False
        return True

    def select_model(
        self,
        tier: str,
        estimated_tokens: int,
        *,
        risk_tier: str = "standard-risk",
        skip_free: bool = False,
        exclude: set[tuple[str, str]] | None = None,
        now: float | None = None,
    ) -> RouteDecision | None:
        """Pick the first eligible provider/model in tier's chain under 80% cap (B3, W2)."""
        tier_cfg = self.config.models.tiers.get(tier)
        if tier_cfg is None:
            return None
        for spec in tier_cfg.chain:
            if self._spec_eligible(
                spec,
                estimated_tokens,
                skip_free=skip_free,
                exclude=exclude,
                now=now,
            ):
                return RouteDecision(
                    tier=tier,
                    risk_tier=risk_tier,
                    provider=spec.provider,
                    model=spec.model,
                    reasoning=spec.reasoning,
                    is_free=spec.is_free,
                    engine=spec.engine or ("agy" if spec.provider == "agy" else None),
                )
        return None

    def next_escalation(
        self,
        current: RouteDecision,
        estimated_tokens: int,
        *,
        now: float | None = None,
    ) -> RouteDecision | None:
        """Escalate once from `:free` (or failed primary) to next paid provider in chain (B3)."""
        exclude = {(current.provider, current.model)}
        target_tier = current.tier
        # Try same tier first skipping free models
        nxt = self.select_model(
            target_tier,
            estimated_tokens,
            risk_tier=current.risk_tier,
            skip_free=True,
            exclude=exclude,
            now=now,
        )
        if nxt is not None:
            return RouteDecision(
                tier=nxt.tier,
                risk_tier=nxt.risk_tier,
                provider=nxt.provider,
                model=nxt.model,
                reasoning=nxt.reasoning,
                is_free=nxt.is_free,
                engine=nxt.engine,
                escalated_from=f"{current.provider}/{current.model}",
            )
        std = self.config.models.tiers.get("standard")
        if current.tier == "fast" and std and std.escalate_from_fast:
            nxt = self.select_model(
                "standard",
                estimated_tokens,
                risk_tier=current.risk_tier,
                skip_free=True,
                exclude=exclude,
                now=now,
            )
            if nxt is not None:
                return RouteDecision(
                    tier=nxt.tier,
                    risk_tier=nxt.risk_tier,
                    provider=nxt.provider,
                    model=nxt.model,
                    reasoning=nxt.reasoning,
                    is_free=nxt.is_free,
                    engine=nxt.engine,
                    escalated_from=f"{current.provider}/{current.model}",
                )
        return None
