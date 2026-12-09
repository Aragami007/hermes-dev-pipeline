"""Tests for 3-tier complexity router and free-first 80%-cap chain walking (B3, W2)."""

from __future__ import annotations

from pathlib import Path

from hermes_runner.config import (
    ModelsConfig,
    ModelSpec,
    ProviderQuotaConfig,
    QuotaConfig,
    RepoConfig,
    TierConfig,
)
from hermes_runner.github import Issue
from hermes_runner.router import Router, classify_issue
from hermes_runner.state import StateStore


def _make_config() -> RepoConfig:
    return RepoConfig(
        repo="acme/demo",
        quota=QuotaConfig(
            window_hours=5,
            safety_reserve_pct=20,
            providers={
                "openrouter": ProviderQuotaConfig(5_000_000, max_free_requests_per_day=100),
                "copilot": ProviderQuotaConfig(1_000_000),
                "openai-codex": ProviderQuotaConfig(1_000_000),
                "agy": ProviderQuotaConfig(1_000_000),
                "anthropic": ProviderQuotaConfig(1_000_000),
            },
        ),
        models=ModelsConfig(
            tiers={
                "fast": TierConfig(
                    max_turns=15,
                    run_budget_seconds=600,
                    review_effort="low",
                    chain=[
                        ModelSpec("openrouter", "qwen/qwen3-coder:free", "low"),
                        ModelSpec("openrouter", "openrouter/free", "low"),
                        ModelSpec("copilot", "auto", "low"),
                    ],
                ),
                "standard": TierConfig(
                    max_turns=25,
                    run_budget_seconds=900,
                    review_effort="high",
                    escalate_from_fast=True,
                    chain=[
                        ModelSpec("openrouter", "qwen/qwen3-coder:free", "medium"),
                        ModelSpec("copilot", "auto", "medium"),
                        ModelSpec("openai-codex", "gpt-6.1-sol", "medium"),
                    ],
                ),
                "heavy": TierConfig(
                    max_turns=35,
                    run_budget_seconds=1200,
                    review_effort="high",
                    allow_downgrade=False,
                    chain=[
                        ModelSpec("openai-codex", "gpt-6.1-sol", "high"),
                        ModelSpec("anthropic", "auto", "high"),
                    ],
                ),
            }
        ),
    )


def test_classify_issue_fast_standard_heavy_and_overrides() -> None:
    fast_issue = Issue(1, "Fix typo in docs", "- [ ] fix typo", ["standard-risk", "docs"], "me")
    std_issue = Issue(
        2,
        "Add CSV exporter",
        (
            "## What to build\nAdd CSV export.\n"
            "## Acceptance criteria\n- [ ] export\n- [ ] header\n- [ ] tests"
        ),
        ["standard-risk"],
        "me",
    )
    heavy_issue = Issue(
        3,
        "Add OAuth login",
        "## What to build\nAuth flow",
        ["high-risk"],
        "me",
    )
    heavy_body = Issue(
        4,
        "Migrate DB",
        "## Risk tier\nhigh\n## What to build\nSchema migration",
        [],
        "me",
    )

    assert classify_issue(fast_issue) == ("fast", "standard-risk")
    assert classify_issue(std_issue) == ("standard", "standard-risk")
    assert classify_issue(heavy_issue) == ("heavy", "high-risk")
    assert classify_issue(heavy_body) == ("heavy", "high-risk")
    assert classify_issue(fast_issue, overrides={1: "heavy"}) == ("heavy", "standard-risk")


def test_router_prefers_free_first_respects_cooldowns_rpd_and_80pct_cap(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
    cfg = _make_config()
    router = Router(cfg, store)
    now = 1_700_000_000.0

    # Starts with first :free model
    d1 = router.select_model("standard", 200_000, now=now)
    assert d1 is not None
    assert d1.provider == "openrouter"
    assert d1.model == "qwen/qwen3-coder:free"
    assert d1.is_free is True

    # Cooldown on qwen -> spills to copilot
    store.set_cooldown("openrouter", "qwen/qwen3-coder:free", 600, "429", now=now)
    d2 = router.select_model("standard", 200_000, now=now)
    assert d2 is not None
    assert d2.provider == "copilot"

    # Exhaust OpenRouter daily RPD (80% of 100 = 80) -> fast spills to copilot
    store.record_usage(
        provider="openrouter",
        model="qwen/qwen3-coder:free",
        repo="acme/demo",
        issue_number=1,
        risk_tier="standard-risk",
        uncached_tokens=100_000,
        total_tokens=100_000,
        requests=80,
        is_free=True,
        ts=now - 60,
    )
    d3 = router.select_model("fast", 150_000, now=now)
    assert d3 is not None
    assert d3.provider == "copilot"

    # Exhaust copilot 80% cap (800k of 1M) -> standard spills to openai-codex
    store.record_usage(
        provider="copilot",
        model="auto",
        repo="acme/demo",
        issue_number=2,
        risk_tier="standard-risk",
        uncached_tokens=750_000,
        total_tokens=800_000,
        ts=now - 60,
    )
    d4 = router.select_model("standard", 200_000, now=now)
    assert d4 is not None
    assert d4.provider == "openai-codex"
    store.close()


def test_router_never_downgrades_heavy_and_escalates_free_to_paid(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
    cfg = _make_config()
    router = Router(cfg, store)
    now = 1_700_000_000.0

    # Escalate :free failure to next paid model
    free_decision = router.select_model("standard", 200_000, now=now)
    assert free_decision is not None and free_decision.is_free
    paid = router.next_escalation(free_decision, 200_000, now=now)
    assert paid is not None
    assert paid.is_free is False
    assert paid.provider == "copilot"

    # Exhaust all heavy providers -> returns None (never downgrades to openrouter/copilot)
    for p in ("openai-codex", "anthropic"):
        store.record_usage(
            provider=p,
            model="auto",
            repo="acme/demo",
            issue_number=9,
            risk_tier="high-risk",
            uncached_tokens=850_000,
            total_tokens=900_000,
            ts=now - 60,
        )
    assert router.select_model("heavy", 300_000, now=now) is None
    store.close()


def test_free_model_tokens_do_not_fill_the_provider_token_cap(tmp_path: Path) -> None:
    # Run 17 (#28): 35 cached :free calls logged 5.1M tokens, filled the OpenRouter 5h token
    # cap, and pushed #26 onto Copilot Free (200 req/month). :free is paced by RPD only (W2).
    store = StateStore(tmp_path / "state.db")
    router = Router(_make_config(), store)
    now = 1_700_000_000.0
    store.record_usage(
        provider="openrouter",
        model="qwen/qwen3-coder:free",
        repo="acme/demo",
        issue_number=28,
        risk_tier="high-risk",
        uncached_tokens=5_148_081,
        total_tokens=5_165_567,
        requests=35,
        is_free=True,
        ts=now - 60,
    )
    decision = router.select_model("standard", 350_000, now=now)
    assert decision is not None
    assert (decision.provider, decision.is_free) == ("openrouter", True)
    assert store.window_uncached_tokens("openrouter", now=now) == 0
    store.close()
