"""SQLite WAL state ledger and fcntl.flock concurrency locking (O1, S1, S2, X5, B2)."""

from __future__ import annotations

import fcntl
import json
import logging
import sqlite3
import statistics
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

STAGES: tuple[str, ...] = (
    "claim_and_baseline",
    "worktree",
    "hermes_implement",
    "local_gates",
    "fresh_review",
    "publish_pr",
    "finalize",
)
logger = logging.getLogger(__name__)


class LockError(Exception):
    """Raised when a per-repo lockfile is already held by another process."""


@contextmanager
def repo_lock(lock_path: Path, *, non_blocking: bool = True) -> Iterator[None]:
    """Acquire an exclusive fcntl.flock lock on lock_path (X5)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as fh:
        flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if non_blocking else 0)
        try:
            fcntl.flock(fh.fileno(), flags)
        except BlockingIOError as exc:
            raise LockError(f"Lock busy: {lock_path}") from exc
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo TEXT NOT NULL,
    issue_number INTEGER NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running',
    tier TEXT NOT NULL DEFAULT 'standard',
    risk_tier TEXT NOT NULL DEFAULT 'standard-risk',
    provider TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    session_id TEXT,
    pid INTEGER,
    attempt_count INTEGER NOT NULL DEFAULT 1,
    worktree_path TEXT,
    branch TEXT,
    pr_url TEXT,
    progress_comment_id INTEGER,
    decision_question TEXT,
    decision_options_json TEXT,
    error TEXT NOT NULL DEFAULT '',
    session_uncached INTEGER,
    session_total INTEGER,
    session_requests INTEGER,
    session_cache_read INTEGER,
    session_cache_write INTEGER,
    session_output INTEGER,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_runs_repo_issue ON runs(repo, issue_number);
CREATE INDEX IF NOT EXISTS idx_runs_status ON runs(status);

CREATE TABLE IF NOT EXISTS checkpoints (
    run_id INTEGER NOT NULL,
    stage TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    detail TEXT NOT NULL DEFAULT '',
    started_at REAL,
    finished_at REAL,
    PRIMARY KEY (run_id, stage),
    FOREIGN KEY (run_id) REFERENCES runs(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS usage_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    repo TEXT NOT NULL,
    issue_number INTEGER NOT NULL,
    risk_tier TEXT NOT NULL DEFAULT 'standard-risk',
    uncached_tokens INTEGER NOT NULL,
    total_tokens INTEGER NOT NULL,
    requests INTEGER NOT NULL DEFAULT 1,
    is_free INTEGER NOT NULL DEFAULT 0,
    ts REAL NOT NULL,
    stage TEXT NOT NULL DEFAULT 'hermes_implement',
    uncached_known INTEGER NOT NULL DEFAULT 1,
    cache_read_tokens INTEGER,
    cache_write_tokens INTEGER,
    output_tokens INTEGER
);

CREATE INDEX IF NOT EXISTS idx_usage_provider_ts ON usage_ledger(provider, ts);
CREATE INDEX IF NOT EXISTS idx_usage_repo_risk ON usage_ledger(repo, risk_tier);
CREATE INDEX IF NOT EXISTS idx_usage_repo_issue ON usage_ledger(repo, issue_number);

CREATE TABLE IF NOT EXISTS main_health_cache (
    repo TEXT NOT NULL,
    sha TEXT NOT NULL,
    healthy INTEGER NOT NULL,
    output TEXT NOT NULL DEFAULT '',
    checked_at REAL NOT NULL,
    PRIMARY KEY (repo, sha)
);

CREATE TABLE IF NOT EXISTS plans (
    repo TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'pending',
    plan_json TEXT NOT NULL DEFAULT '{}',
    overrides_json TEXT NOT NULL DEFAULT '{}',
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS cooldowns (
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    until_ts REAL NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (provider, model)
);

CREATE TABLE IF NOT EXISTS calibrated_caps (
    provider TEXT PRIMARY KEY,
    calibrated_uncached_cap INTEGER NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS stall_alerts (
    repo TEXT NOT NULL,
    key TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (repo, key)
);
"""


_RUN_UPDATABLE_COLS = frozenset(
    {
        "title",
        "status",
        "tier",
        "risk_tier",
        "provider",
        "model",
        "session_id",
        "session_uncached",
        "session_total",
        "session_requests",
        "session_cache_read",
        "session_cache_write",
        "session_output",
        "pid",
        "attempt_count",
        "worktree_path",
        "branch",
        "pr_url",
        "progress_comment_id",
        "decision_question",
        "decision_options_json",
        "error",
    }
)


class StateStore:
    """SQLite WAL persistence for checkpoints, runs, usage, health cache, plans, and cooldowns."""

    def __init__(self, db_path: Path, *, shared_codex_db: Path | None = None) -> None:
        self.db_path = db_path
        self.shared_codex_db = shared_codex_db
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path), timeout=5.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(_SCHEMA)
        self._conn.execute("BEGIN IMMEDIATE")
        with self._conn:
            columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(usage_ledger)")}
            for name, definition in (
                ("stage", "TEXT NOT NULL DEFAULT 'hermes_implement'"),
                ("uncached_known", "INTEGER NOT NULL DEFAULT 1"),
                ("cache_read_tokens", "INTEGER"),
                ("cache_write_tokens", "INTEGER"),
                ("output_tokens", "INTEGER"),
            ):
                if name not in columns:
                    self._conn.execute(f"ALTER TABLE usage_ledger ADD COLUMN {name} {definition}")
            run_columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(runs)")}
            # The worker session's last reported running totals (Hermes `--resume` reports them).
            for name in (
                "session_uncached",
                "session_total",
                "session_requests",
                "session_cache_read",
                "session_cache_write",
                "session_output",
            ):
                if name not in run_columns:
                    self._conn.execute(f"ALTER TABLE runs ADD COLUMN {name} INTEGER")

    def close(self) -> None:
        self._conn.close()

    def create_run(
        self,
        *,
        repo: str,
        issue_number: int,
        title: str = "",
        tier: str = "standard",
        risk_tier: str = "standard-risk",
        provider: str = "",
        model: str = "",
        pid: int | None = None,
        attempt_count: int = 1,
        branch: str | None = None,
        worktree_path: str | None = None,
    ) -> int:
        now = time.time()
        cur = self._conn.execute(
            """
            INSERT INTO runs (
                repo, issue_number, title, status, tier, risk_tier,
                provider, model, pid, attempt_count, branch, worktree_path,
                created_at, updated_at
            ) VALUES (?, ?, ?, 'running', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                repo,
                issue_number,
                title,
                tier,
                risk_tier,
                provider,
                model,
                pid,
                attempt_count,
                branch,
                worktree_path,
                now,
                now,
            ),
        )
        run_id = int(cur.lastrowid)
        self._conn.executemany(
            "INSERT INTO checkpoints (run_id, stage, status, detail) VALUES (?, ?, 'pending', '')",
            [(run_id, stage) for stage in STAGES],
        )
        self._conn.commit()
        return run_id

    def get_run(self, run_id: int) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return dict(row) if row else None

    def get_latest_run(self, repo: str, issue_number: int) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM runs WHERE repo = ? AND issue_number = ? ORDER BY id DESC LIMIT 1",
            (repo, issue_number),
        ).fetchone()
        return dict(row) if row else None

    def list_runs(
        self,
        *,
        repo: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if repo is not None:
            clauses.append("repo = ?")
            params.append(repo)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._conn.execute(
            f"SELECT * FROM runs {where} ORDER BY id DESC LIMIT ?",
            [*params, limit],
        ).fetchall()
        return [dict(r) for r in rows]

    def active_run_count(self, repo: str | None = None) -> int:
        if repo is None:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM runs WHERE status = 'running'"
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM runs WHERE status = 'running' AND repo = ?",
                (repo,),
            ).fetchone()
        return int(row[0]) if row else 0

    def update_run(self, run_id: int, **fields: Any) -> None:
        bad = set(fields) - _RUN_UPDATABLE_COLS
        if bad:
            raise ValueError(f"Invalid run column(s): {sorted(bad)}")
        if not fields:
            return
        fields["updated_at"] = time.time()
        sets = ", ".join(f"{k} = ?" for k in fields)
        self._conn.execute(
            f"UPDATE runs SET {sets} WHERE id = ?",
            [*fields.values(), run_id],
        )
        self._conn.commit()

    def update_checkpoint(
        self,
        run_id: int,
        stage: str,
        status: str,
        detail: str = "",
    ) -> None:
        now = time.time()
        row = self._conn.execute(
            "SELECT started_at FROM checkpoints WHERE run_id = ? AND stage = ?",
            (run_id, stage),
        ).fetchone()
        started_at = row["started_at"] if row else None
        if started_at is None and status in ("active", "done", "failed", "skipped"):
            started_at = now
        finished_at = now if status in ("done", "failed", "skipped") else None
        self._conn.execute(
            """
            INSERT INTO checkpoints (run_id, stage, status, detail, started_at, finished_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(run_id, stage) DO UPDATE SET
                status = excluded.status,
                detail = excluded.detail,
                started_at = COALESCE(checkpoints.started_at, excluded.started_at),
                finished_at = COALESCE(excluded.finished_at, checkpoints.finished_at)
            """,
            (run_id, stage, status, detail, started_at, finished_at),
        )
        self._conn.commit()

    def get_checkpoints(self, run_id: int) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM checkpoints WHERE run_id = ?",
            (run_id,),
        ).fetchall()
        by_stage = {r["stage"]: dict(r) for r in rows}
        return [
            by_stage.get(
                stage,
                {
                    "run_id": run_id,
                    "stage": stage,
                    "status": "pending",
                    "detail": "",
                    "started_at": None,
                    "finished_at": None,
                },
            )
            for stage in STAGES
        ]

    def record_usage(
        self,
        *,
        provider: str,
        model: str,
        repo: str,
        issue_number: int,
        risk_tier: str,
        uncached_tokens: int | None,
        total_tokens: int,
        requests: int = 1,
        is_free: bool = False,
        ts: float | None = None,
        stage: str = "hermes_implement",
        cache_read_tokens: int | None = None,
        cache_write_tokens: int | None = None,
        output_tokens: int | None = None,
        run_id: int | None = None,
        session_totals: dict[str, int | None] | None = None,
    ) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO usage_ledger (
                    provider, model, repo, issue_number, risk_tier,
                    uncached_tokens, total_tokens, requests, is_free, ts, stage, uncached_known,
                    cache_read_tokens, cache_write_tokens, output_tokens
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    provider,
                    model,
                    repo,
                    issue_number,
                    risk_tier,
                    int(uncached_tokens or 0),
                    int(total_tokens),
                    int(requests),
                    int(is_free),
                    ts if ts is not None else time.time(),
                    stage,
                    int(uncached_tokens is not None),
                    cache_read_tokens,
                    cache_write_tokens,
                    output_tokens,
                ),
            )
            if run_id is not None and session_totals is not None:
                self._conn.execute(
                    """
                    UPDATE runs SET session_uncached = ?, session_total = ?, session_requests = ?,
                                    session_cache_read = ?, session_cache_write = ?,
                                    session_output = ?
                    WHERE id = ?
                    """,
                    (
                        session_totals["session_uncached"],
                        session_totals["session_total"],
                        session_totals["session_requests"],
                        session_totals["session_cache_read"],
                        session_totals["session_cache_write"],
                        session_totals["session_output"],
                        run_id,
                    ),
                )

    def issue_total_tokens(self, repo: str, issue_number: int) -> int:
        row = self._conn.execute(
            "SELECT COALESCE(SUM(total_tokens), 0) FROM usage_ledger "
            "WHERE repo = ? AND issue_number = ?",
            (repo, issue_number),
        ).fetchone()
        return int(row[0])

    def window_uncached_tokens(
        self,
        provider: str,
        *,
        window_hours: int = 5,
        now: float | None = None,
    ) -> int:
        ref = now if now is not None else time.time()
        cutoff = ref - window_hours * 3600
        # :free calls cost no tokens; they are paced by daily_free_requests (W2), not this cap.
        row = self._conn.execute(
            "SELECT COALESCE(SUM(uncached_tokens), 0) FROM usage_ledger "
            "WHERE provider = ? AND ts >= ? AND is_free = 0",
            (provider, cutoff),
        ).fetchone()
        used = int(row[0]) if row else 0
        if provider == "openai-codex" and self.shared_codex_db is not None:
            used += self._shared_codex_tokens(cutoff, ref)
        return used

    def _shared_codex_tokens(self, cutoff: float, now: float) -> int:
        """Count default-profile usage inside the window without counting a lifetime aggregate."""
        assert self.shared_codex_db is not None
        try:
            conn = sqlite3.connect(self.shared_codex_db.as_uri() + "?mode=ro", uri=True, timeout=1)
            try:
                row = conn.execute(
                    "SELECT COALESCE(SUM(input_tokens), 0) FROM session_model_usage "
                    "WHERE billing_provider = 'openai-codex' "
                    "AND first_seen >= ? AND last_seen <= ?",
                    (cutoff, now),
                ).fetchone()
                return int(row[0]) if row else 0
            finally:
                conn.close()
        except sqlite3.Error as exc:
            logger.warning("Could not read shared Codex usage from Hermes: %s", exc)
            return 0

    def daily_free_requests(self, provider: str, *, now: float | None = None) -> int:
        ref = now if now is not None else time.time()
        dt = datetime.fromtimestamp(ref, tz=UTC)
        day_start = datetime(dt.year, dt.month, dt.day, tzinfo=UTC).timestamp()
        row = self._conn.execute(
            "SELECT COALESCE(SUM(requests), 0) FROM usage_ledger "
            "WHERE provider = ? AND is_free = 1 AND ts >= ?",
            (provider, day_start),
        ).fetchone()
        return int(row[0]) if row else 0

    def median_uncached_tokens(self, repo: str, risk_tier: str) -> int | None:
        rows = self._conn.execute(
            """
            SELECT SUM(uncached_tokens) AS issue_tokens
            FROM usage_ledger
            WHERE repo = ? AND risk_tier = ?
            GROUP BY issue_number
            """,
            (repo, risk_tier),
        ).fetchall()
        values = [int(r["issue_tokens"]) for r in rows if r["issue_tokens"] > 0]
        if not values:
            return None
        return int(statistics.median(values))

    def get_main_health(self, repo: str, sha: str) -> tuple[bool, str] | None:
        row = self._conn.execute(
            "SELECT healthy, output FROM main_health_cache WHERE repo = ? AND sha = ?",
            (repo, sha),
        ).fetchone()
        if not row:
            return None
        return bool(row["healthy"]), str(row["output"])

    def set_main_health(self, repo: str, sha: str, healthy: bool, output: str = "") -> None:
        self._conn.execute(
            """
            INSERT INTO main_health_cache (repo, sha, healthy, output, checked_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(repo, sha) DO UPDATE SET
                healthy = excluded.healthy,
                output = excluded.output,
                checked_at = excluded.checked_at
            """,
            (repo, sha, 1 if healthy else 0, output, time.time()),
        )
        self._conn.commit()

    def save_plan(
        self,
        repo: str,
        plan_dict: dict[str, Any],
        *,
        status: str = "pending",
        overrides: dict[int, str] | None = None,
    ) -> None:
        existing = self.get_plan(repo)
        merged_overrides = dict(existing["overrides"]) if existing else {}
        if overrides:
            merged_overrides.update(overrides)
        self._conn.execute(
            """
            INSERT INTO plans (repo, status, plan_json, overrides_json, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(repo) DO UPDATE SET
                status = excluded.status,
                plan_json = excluded.plan_json,
                overrides_json = excluded.overrides_json,
                updated_at = excluded.updated_at
            """,
            (
                repo,
                status,
                json.dumps(plan_dict),
                json.dumps({str(k): v for k, v in merged_overrides.items()}),
                time.time(),
            ),
        )
        self._conn.commit()

    def get_plan(self, repo: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM plans WHERE repo = ?", (repo,)).fetchone()
        if not row:
            return None
        overrides_raw = json.loads(row["overrides_json"] or "{}")
        return {
            "repo": row["repo"],
            "status": row["status"],
            "plan": json.loads(row["plan_json"] or "{}"),
            "overrides": {int(k): str(v) for k, v in overrides_raw.items()},
            "updated_at": row["updated_at"],
        }

    def set_plan_status(self, repo: str, status: str) -> None:
        existing = self.get_plan(repo)
        if existing is None:
            self.save_plan(repo, {}, status=status)
            return
        self._conn.execute(
            "UPDATE plans SET status = ?, updated_at = ? WHERE repo = ?",
            (status, time.time(), repo),
        )
        self._conn.commit()

    def set_plan_override(self, repo: str, issue_number: int, tier: str) -> None:
        existing = self.get_plan(repo)
        overrides = dict(existing["overrides"]) if existing else {}
        overrides[int(issue_number)] = tier
        if existing is None:
            self.save_plan(repo, {}, status="pending", overrides=overrides)
            return
        self._conn.execute(
            "UPDATE plans SET overrides_json = ?, updated_at = ? WHERE repo = ?",
            (json.dumps({str(k): v for k, v in overrides.items()}), time.time(), repo),
        )
        self._conn.commit()

    def claim_stall_alert(self, repo: str, key: str) -> bool:
        """Record a stall alert; False when this one was already sent."""
        cur = self._conn.execute(
            "INSERT OR IGNORE INTO stall_alerts (repo, key, created_at) VALUES (?, ?, ?)",
            (repo, key, time.time()),
        )
        self._conn.commit()
        return cur.rowcount == 1

    def clear_stall_alerts(self, repo: str, issue_number: int) -> None:
        """Re-arm an issue's stall alerts once it is claimed."""
        self._conn.execute(
            "DELETE FROM stall_alerts WHERE repo = ? AND key LIKE ?",
            (repo, f"issue-{issue_number}:%"),
        )
        self._conn.commit()

    def set_cooldown(
        self,
        provider: str,
        model: str,
        duration_seconds: int,
        reason: str = "",
        *,
        now: float | None = None,
    ) -> None:
        ref = now if now is not None else time.time()
        until_ts = ref + duration_seconds
        self._conn.execute(
            """
            INSERT INTO cooldowns (provider, model, until_ts, reason)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(provider, model) DO UPDATE SET
                until_ts = excluded.until_ts,
                reason = excluded.reason
            """,
            (provider, model, until_ts, reason),
        )
        self._conn.commit()

    def is_cooled_down(self, provider: str, model: str, *, now: float | None = None) -> bool:
        ref = now if now is not None else time.time()
        row = self._conn.execute(
            "SELECT until_ts FROM cooldowns WHERE provider = ? AND model = ?",
            (provider, model),
        ).fetchone()
        return bool(row and row["until_ts"] > ref)

    def active_cooldowns(self, *, now: float | None = None) -> list[dict[str, Any]]:
        ref = now if now is not None else time.time()
        rows = self._conn.execute(
            "SELECT * FROM cooldowns WHERE until_ts > ? ORDER BY until_ts ASC",
            (ref,),
        ).fetchall()
        return [dict(r) for r in rows]

    def record_429_calibration(
        self,
        provider: str,
        *,
        window_hours: int = 5,
        margin: float = 0.10,
        now: float | None = None,
    ) -> int:
        used = self.window_uncached_tokens(provider, window_hours=window_hours, now=now)
        calibrated = max(1, int(used * (1.0 - margin))) if used > 0 else 0
        if calibrated > 0:
            self._conn.execute(
                """
                INSERT INTO calibrated_caps (provider, calibrated_uncached_cap, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(provider) DO UPDATE SET
                    calibrated_uncached_cap = MIN(
                        calibrated_caps.calibrated_uncached_cap,
                        excluded.calibrated_uncached_cap
                    ),
                    updated_at = excluded.updated_at
                """,
                (provider, calibrated, now if now is not None else time.time()),
            )
            self._conn.commit()
        return calibrated

    def get_calibrated_cap(self, provider: str) -> int | None:
        row = self._conn.execute(
            "SELECT calibrated_uncached_cap FROM calibrated_caps WHERE provider = ?",
            (provider,),
        ).fetchone()
        return int(row["calibrated_uncached_cap"]) if row else None
