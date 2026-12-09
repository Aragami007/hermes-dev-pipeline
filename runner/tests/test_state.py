"""Tests for SQLite WAL state ledger and fcntl.flock locking (O1, S1, S2, X5, B2)."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest

from hermes_runner.state import STAGES, LockError, StateStore, repo_lock


def test_repo_lock_prevents_concurrent_access(tmp_path: Path) -> None:
    lock_file = tmp_path / "repo.lock"
    with repo_lock(lock_file), pytest.raises(LockError), repo_lock(lock_file, non_blocking=True):
        pass
    # Lock released cleanly
    with repo_lock(lock_file, non_blocking=True):
        pass


def test_usage_schema_upgrade_preserves_existing_issue_totals(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    state = StateStore(db_path)
    state.record_usage(
        provider="openrouter",
        model="example:free",
        repo="acme/demo",
        issue_number=12,
        risk_tier="standard-risk",
        uncached_tokens=2,
        total_tokens=11,
        requests=1,
        is_free=True,
    )
    state.close()
    with sqlite3.connect(db_path) as conn:
        conn.execute("ALTER TABLE usage_ledger DROP COLUMN cache_read_tokens")
        conn.execute("ALTER TABLE usage_ledger DROP COLUMN cache_write_tokens")
        conn.execute("ALTER TABLE usage_ledger DROP COLUMN output_tokens")
        conn.execute("ALTER TABLE runs DROP COLUMN session_requests")
        conn.execute("ALTER TABLE runs DROP COLUMN session_cache_read")
        conn.execute("ALTER TABLE runs DROP COLUMN session_cache_write")
        conn.execute("ALTER TABLE runs DROP COLUMN session_output")

    upgraded = StateStore(db_path)
    assert upgraded.issue_total_tokens("acme/demo", 12) == 11
    assert upgraded.daily_free_requests("openrouter") == 1
    row = upgraded._conn.execute(
        "SELECT cache_read_tokens, cache_write_tokens, output_tokens FROM usage_ledger"
    ).fetchone()
    assert tuple(row) == (None, None, None)
    upgraded.close()


def test_run_and_seven_checkpoints_lifecycle(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
    run_id = store.create_run(
        repo="acme/demo",
        issue_number=12,
        title="Add feature",
        tier="standard",
        risk_tier="standard-risk",
        pid=12345,
    )
    run = store.get_run(run_id)
    assert run is not None
    assert run["status"] == "running"
    assert run["pid"] == 12345

    cps = store.get_checkpoints(run_id)
    assert [c["stage"] for c in cps] == list(STAGES)
    assert all(c["status"] == "pending" for c in cps)

    store.update_checkpoint(run_id, "hermes_implement", "active", "turn 4/25 · pytest")
    store.update_checkpoint(run_id, "hermes_implement", "done", "completed")
    cps_after = {c["stage"]: c for c in store.get_checkpoints(run_id)}
    assert cps_after["hermes_implement"]["status"] == "done"
    assert cps_after["hermes_implement"]["detail"] == "completed"
    assert cps_after["hermes_implement"]["started_at"] is not None
    assert cps_after["hermes_implement"]["finished_at"] is not None
    store.close()


def test_usage_ledger_rolling_5h_window_and_daily_rpd_and_median(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
    now = 1_700_000_000.0
    # 6 hours ago (outside 5h window, same UTC day)
    store.record_usage(
        provider="openrouter",
        model="qwen/qwen3-coder:free",
        repo="acme/demo",
        issue_number=1,
        risk_tier="standard-risk",
        uncached_tokens=100_000,
        total_tokens=120_000,
        requests=10,
        is_free=True,
        ts=now - 6 * 3600,
    )
    # 1 hour ago (inside 5h window)
    store.record_usage(
        provider="openrouter",
        model="qwen/qwen3-coder:free",
        repo="acme/demo",
        issue_number=2,
        risk_tier="standard-risk",
        uncached_tokens=200_000,
        total_tokens=250_000,
        requests=25,
        is_free=True,
        ts=now - 3600,
    )
    store.record_usage(
        provider="openrouter",
        model="qwen/qwen3-coder:free",
        repo="acme/demo",
        issue_number=3,
        risk_tier="standard-risk",
        uncached_tokens=300_000,
        total_tokens=350_000,
        requests=15,
        is_free=True,
        ts=now - 600,
    )

    # :free rows never count toward the token cap; they are paced by daily RPD (W2).
    assert store.window_uncached_tokens("openrouter", window_hours=5, now=now) == 0
    assert store.daily_free_requests("openrouter", now=now) == 50
    assert store.median_uncached_tokens("acme/demo", "standard-risk") == 200_000

    # A :free 429 is handled by per-model cooldowns, so free usage never calibrates the cap.
    assert store.record_429_calibration("openrouter", window_hours=5, now=now) == 0
    store.record_usage(
        provider="openrouter",
        model="paid/model",
        repo="acme/demo",
        issue_number=4,
        risk_tier="high-risk",
        uncached_tokens=500_000,
        total_tokens=500_000,
        ts=now - 600,
    )
    # Auto-calibrate on 429 from paid usage: 500_000 * 0.90 = 450_000
    calibrated = store.record_429_calibration("openrouter", window_hours=5, margin=0.10, now=now)
    assert calibrated == 450_000
    assert store.get_calibrated_cap("openrouter") == 450_000
    store.close()


def test_codex_budget_includes_shared_chat_usage_and_records_unknown_input(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    chat_db = tmp_path / "hermes.db"
    conn = sqlite3.connect(chat_db)
    with conn:
        conn.execute(
            "CREATE TABLE session_model_usage "
            "(billing_provider TEXT, input_tokens INTEGER, first_seen REAL, last_seen REAL)"
        )
        conn.executemany(
            "INSERT INTO session_model_usage VALUES (?, ?, ?, ?)",
            [
                ("openai-codex", 100, now - 3600, now - 100),
                ("openai-codex", 200, now - 6 * 3600, now - 100),
                ("copilot", 300, now - 3600, now - 100),
            ],
        )
    conn.close()
    ledger = tmp_path / "state.db"
    store = StateStore(ledger, shared_codex_db=chat_db)
    for uncached in (50, None):
        store.record_usage(
            provider="openai-codex",
            model="coding-model",
            repo="acme/demo",
            issue_number=1,
            risk_tier="standard-risk",
            uncached_tokens=uncached,
            total_tokens=100,
            stage="fresh_review",
            ts=now,
        )
    assert store.window_uncached_tokens("openai-codex", now=now) == 150
    assert store.window_uncached_tokens("copilot", now=now) == 0
    store.close()
    conn = sqlite3.connect(ledger)
    try:
        assert conn.execute(
            "SELECT stage, uncached_known FROM usage_ledger ORDER BY id"
        ).fetchall() == [("fresh_review", 1), ("fresh_review", 0)]
    finally:
        conn.close()


def test_main_health_cache_plans_and_cooldowns(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
    assert store.get_main_health("acme/demo", "abc123") is None
    store.set_main_health("acme/demo", "abc123", True, "ok")
    assert store.get_main_health("acme/demo", "abc123") == (True, "ok")

    store.save_plan("acme/demo", {"windows": []}, status="pending")
    plan = store.get_plan("acme/demo")
    assert plan is not None
    assert plan["status"] == "pending"

    store.set_plan_override("acme/demo", 7, "heavy")
    store.set_plan_status("acme/demo", "approved")
    plan2 = store.get_plan("acme/demo")
    assert plan2 is not None
    assert plan2["status"] == "approved"
    assert plan2["overrides"] == {7: "heavy"}

    now = time.time()
    store.set_cooldown("openrouter", "qwen/qwen3-coder:free", 300, "429", now=now)
    assert store.is_cooled_down("openrouter", "qwen/qwen3-coder:free", now=now + 60) is True
    assert store.is_cooled_down("openrouter", "qwen/qwen3-coder:free", now=now + 400) is False
    store.close()


def test_stall_alert_is_sent_once_until_its_issue_is_claimed(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
    assert store.claim_stall_alert("acme/demo", "issue-7:provider")
    assert not store.claim_stall_alert("acme/demo", "issue-7:provider")
    assert store.claim_stall_alert("acme/demo", "main:abc123")
    store.clear_stall_alerts("acme/demo", 7)
    assert store.claim_stall_alert("acme/demo", "issue-7:provider")
    assert not store.claim_stall_alert("acme/demo", "main:abc123")
    store.close()
