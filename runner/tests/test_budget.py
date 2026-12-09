"""Tests for self-calibrating estimator, 5h combined-pool bin-packer, and 429 handling (B1-B4)."""

from __future__ import annotations

from pathlib import Path

from hermes_runner.budget import (
    estimate_issue_tokens,
    handle_429,
    plan_backlog,
)
from hermes_runner.config import (
    ModelsConfig,
    ModelSpec,
    ProviderQuotaConfig,
    QuotaConfig,
    RepoConfig,
    TierConfig,
)
from hermes_runner.github import Issue
from hermes_runner.state import StateStore


def _make_config() -> RepoConfig:
    return RepoConfig(
        repo="acme/demo",
        quota=QuotaConfig(
            window_hours=5,
            safety_reserve_pct=20,
            providers={
                "openrouter": ProviderQuotaConfig(500_000, max_free_requests_per_day=100),
                "copilot": ProviderQuotaConfig(500_000),
                "openai-codex": ProviderQuotaConfig(900_000),
                "agy": ProviderQuotaConfig(500_000),
            },
        ),
        models=ModelsConfig(
            tiers={
                "fast": TierConfig(
                    chain=[
                        ModelSpec("openrouter", "qwen/qwen3-coder:free", "low"),
                        ModelSpec("copilot", "auto", "low"),
                    ]
                ),
                "standard": TierConfig(
                    chain=[
                        ModelSpec("openrouter", "qwen/qwen3-coder:free", "medium"),
                        ModelSpec("copilot", "auto", "medium"),
                        ModelSpec("openai-codex", "gpt-6.1-sol", "medium"),
                    ]
                ),
                "heavy": TierConfig(
                    allow_downgrade=False,
                    chain=[ModelSpec("openai-codex", "gpt-6.1-sol", "high")],
                ),
            }
        ),
    )


def test_estimate_issue_tokens_cold_start_and_self_calibration(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
    small_issue = Issue(1, "Small", "- [ ] one", ["standard-risk"], "me")
    med_issue = Issue(2, "Med", "- [ ] a\n- [ ] b\n- [ ] c", ["standard-risk"], "me")
    high_issue = Issue(3, "High", "- [ ] a\n- [ ] b\n- [ ] c", ["high-risk"], "me")

    # Cold start: 350k standard (0.75x small, 1.0x med), 650k high-risk
    assert estimate_issue_tokens(small_issue, "standard-risk", store, "acme/demo") == 262_500
    assert estimate_issue_tokens(med_issue, "standard-risk", store, "acme/demo") == 350_000
    assert estimate_issue_tokens(high_issue, "high-risk", store, "acme/demo") == 650_000

    # After recording actual usage history, estimator uses rolling median
    for idx, tok in enumerate((180_000, 200_000, 220_000), start=10):
        store.record_usage(
            provider="openrouter",
            model="qwen/qwen3-coder:free",
            repo="acme/demo",
            issue_number=idx,
            risk_tier="standard-risk",
            uncached_tokens=tok,
            total_tokens=tok,
        )
    assert estimate_issue_tokens(med_issue, "standard-risk", store, "acme/demo") == 200_000
    store.close()


def test_plan_backlog_packs_combined_pool_and_respects_dependencies(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
    cfg = _make_config()
    # :free is bounded by RPD, not tokens: 80% of 20 = 16 requests fits one 15-request issue.
    cfg.quota.providers["openrouter"] = ProviderQuotaConfig(500_000, max_free_requests_per_day=20)
    now = 1_700_000_000.0

    # Each medium standard issue = 350k.
    # OpenRouter RPD fits 1, Copilot 80% = 400k (fits 1), Codex 80% = 720k (fits 2).
    issues = [
        Issue(1, "First slice", "- [ ] a\n- [ ] b\n- [ ] c", ["standard-risk"], "me"),
        Issue(2, "Second slice", "- [ ] a\n- [ ] b\n- [ ] c", ["standard-risk"], "me"),
        Issue(3, "Third slice", "- [ ] a\n- [ ] b\n- [ ] c", ["standard-risk"], "me"),
        Issue(4, "Fourth slice", "- [ ] a\n- [ ] b\n- [ ] c", ["standard-risk"], "me"),
        Issue(
            5,
            "Blocked slice",
            "Blocked by: #1\n- [ ] a\n- [ ] b\n- [ ] c",
            ["standard-risk"],
            "me",
        ),
        Issue(6, "Fifth overflow", "- [ ] a\n- [ ] b\n- [ ] c", ["standard-risk"], "me"),
    ]
    plan = plan_backlog(issues, cfg, store, now=now)
    assert len(plan.windows) >= 2

    # Window 1 spills across combined pool: openrouter -> copilot -> openai-codex (x2)
    w1_providers = [item.provider for item in plan.windows[0].items]
    assert "openrouter" in w1_providers
    assert "copilot" in w1_providers
    assert "openai-codex" in w1_providers

    # Dependent issue #5 is placed after #1's window
    w_by_issue = {item.issue_number: w.window_index for w in plan.windows for item in w.items}
    assert w_by_issue[5] > w_by_issue[1]
    # Review token reservation accounted for agy
    assert plan.windows[0].provider_utilization_pct.get("agy", 0) > 0
    store.close()


def test_handle_429_sets_cooldown_and_calibrates_provider_cap(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
    now = 1_700_000_000.0
    store.record_usage(
        provider="copilot",
        model="auto",
        repo="acme/demo",
        issue_number=1,
        risk_tier="standard-risk",
        uncached_tokens=1_000_000,
        total_tokens=1_000_000,
        ts=now - 300,
    )
    calibrated = handle_429("copilot", "auto", store, cooldown_seconds=900, window_hours=5, now=now)
    assert calibrated == 900_000
    assert store.is_cooled_down("copilot", "auto", now=now + 60) is True
    assert store.get_calibrated_cap("copilot") == 900_000
    store.close()


def test_plan_keeps_free_models_first_after_a_token_heavy_free_run(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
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
    issues = [
        Issue(1, "A", "- [ ] a\n- [ ] b\n- [ ] c", ["standard-risk"], "me"),
        Issue(2, "B", "- [ ] a\n- [ ] b\n- [ ] c", ["standard-risk"], "me"),
    ]
    plan = plan_backlog(issues, _make_config(), store, now=now)
    # Free models are bounded by RPD (80 of 100; 35 used + 15 per issue), not by tokens.
    assert [i.provider for i in plan.windows[0].items] == ["openrouter", "openrouter"]
    store.close()
