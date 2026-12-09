"""Read Hermes session usage and interrupt turns in the gateway that owns them."""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from hermes_runner.adapters.base import UsageFields, usage_fields
from hermes_runner.usage_plugin import DATABASE

_INTERRUPT = """\
import asyncio
import sys
from hermes_cli.gateway_client import connect_gateway

async def stop(session_id):
    async with connect_gateway() as client:
        session = await client.rpc("session.resume", session_id=session_id)
        await client.rpc(
            "session.interrupt", session_id=session_id,
            execution_generation=session["execution_generation"],
        )

asyncio.run(stop(sys.argv[1]))
"""


def _root() -> Path:
    return Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes").expanduser().resolve()


def _profile_home(profile: str) -> Path:
    home = _root()
    return home if profile in ("", "default") else home / "profiles" / profile


def _read_one(
    profile: str, sql: str, params: tuple[Any, ...], *, database: str = "state.db"
) -> dict[str, Any] | None:
    db = _profile_home(profile) / database
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=0.25)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(sql, params).fetchone()
        return dict(row) if row is not None else None


def provider_usage_marker(profile: str) -> int:
    try:
        row = _read_one(
            profile,
            "SELECT COALESCE(MAX(id), 0) AS id FROM provider_usage",
            (),
            database=DATABASE,
        )
    except sqlite3.Error:
        return 0
    return int(row["id"]) if row else 0


def provider_usage_since(
    profile: str,
    marker: int,
    session_id: str | None,
    previous_session_id: str | None = None,
) -> UsageFields | None:
    if session_id is None and previous_session_id is None:
        return None
    try:
        row = _read_one(
            profile,
            """
            SELECT SUM(uncached_tokens) AS uncached_tokens, SUM(output_tokens) AS output_tokens,
                   SUM(cache_read_tokens) AS cache_read_tokens,
                   SUM(cache_write_tokens) AS cache_write_tokens, COUNT(*) AS api_calls
              FROM provider_usage
             WHERE id > ? AND (
                session_id IN (?, ?) OR
                turn_id IN (
                    SELECT turn_id FROM provider_usage
                     WHERE id > ? AND session_id IN (?, ?) AND turn_id != ''
                )
             )
            """,
            (marker, session_id, previous_session_id, marker, session_id, previous_session_id),
            database=DATABASE,
        )
    except sqlite3.Error:
        return None
    return usage_fields(row) if row and row["api_calls"] else None


def session_usage(profile: str, session_id: str | None) -> dict[str, Any]:
    if not session_id:
        return {}
    try:
        row = _read_one(profile, "SELECT * FROM sessions WHERE id = ?", (session_id,))
    except sqlite3.Error:
        return {}
    if row is None:
        return {}
    return {
        "uncached_tokens": row.get("input_tokens"),
        "output_tokens": row.get("output_tokens"),
        "cache_read_tokens": row.get("cache_read_tokens"),
        "cache_write_tokens": row.get("cache_write_tokens"),
        "api_calls": row.get("api_call_count"),
    }


def active_worktree_session(profile: str, worktree: Path) -> str | None:
    try:
        row = _read_one(
            profile,
            """SELECT sessions.id FROM session_turn_leases
               JOIN sessions ON sessions.id = session_turn_leases.conversation_id
               WHERE sessions.cwd = ? AND session_turn_leases.expires_at > ?""",
            (str(worktree.resolve()), time.time()),
        )
    except sqlite3.Error:
        return None
    return str(row["id"]) if row else None


def _has_lease(profile: str, session_id: str) -> bool | None:
    try:
        row = _read_one(
            profile,
            "SELECT expires_at FROM session_turn_leases WHERE conversation_id = ?",
            (session_id,),
        )
    except sqlite3.Error:
        return None
    return row is not None and row["expires_at"] > time.time()


def interrupt_session(profile: str, session_id: str) -> bool:
    """Return whether the session has no active turn lease."""
    if _has_lease(profile, session_id) is False:
        return True
    binary = shutil.which("hermes")
    if binary is None:
        return False
    candidates = (
        Path(binary).resolve().with_name("python"),
        _root() / "hermes-agent" / "venv" / "bin" / "python",
    )
    python = next((path for path in candidates if path.is_file()), None)
    if python is None:
        return False
    try:
        subprocess.run(
            [str(python), "-I", "-c", _INTERRUPT, session_id],
            env={**os.environ, "HERMES_HOME": str(_profile_home(profile))},
            shell=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if _has_lease(profile, session_id) is False:
            return True
        time.sleep(0.1)
    return False
