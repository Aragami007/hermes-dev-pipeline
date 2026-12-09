"""Hermes provider usage and issue-worktree file routing."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from contextlib import closing
from functools import wraps
from pathlib import Path

DATABASE = "runner-provider-usage.db"
logger = logging.getLogger(__name__)
_FILE_TOOLS = {"read_file", "write_file", "patch", "search_files"}
_PATCH_PATH = re.compile(r"^(\*\*\* (?:Add|Update|Delete|Move) File: )([^\r\n]+)", re.MULTILINE)
_READ_LINE_NUMBER = re.compile(r"^(\d+)\|", re.MULTILINE)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS provider_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    uncached_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cache_read_tokens INTEGER NOT NULL,
    cache_write_tokens INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS provider_usage_session ON provider_usage(session_id, id);
CREATE INDEX IF NOT EXISTS provider_usage_turn ON provider_usage(turn_id, id);
"""


def _issue_worktree(cwd: str) -> Path | None:
    if not cwd:
        return None
    worktree = Path(cwd).resolve()
    if worktree.parent.name != ".worktrees" or not re.fullmatch(r"issue-[0-9]+", worktree.name):
        return None
    return worktree


def _route_file_args(cwd: str, tool_name: str, args: dict) -> dict | None:
    """Resolve file-tool paths aimed at the main checkout to the active issue worktree."""
    if tool_name not in _FILE_TOOLS or not (worktree := _issue_worktree(cwd)):
        return None
    repo = worktree.parent.parent

    def route(path: str) -> str:
        target = (worktree / Path(path).expanduser()).resolve()
        if not target.is_relative_to(repo):
            return path
        relative = target.relative_to(repo)
        if relative.parts and relative.parts[0] in {".worktrees", ".git"}:
            return path
        return str(worktree / relative)

    updated = args.copy()
    if isinstance(path := args.get("path"), str):
        updated["path"] = route(path)
    if tool_name == "patch" and isinstance(patch := args.get("patch"), str):
        updated["patch"] = _PATCH_PATH.sub(lambda match: match[1] + route(match[2].strip()), patch)
    return {"args": updated} if updated != args else None


def _compact_file_result(cwd: str, tool_name: str, result: str) -> str | None:
    """Keep source text literal and retain diffs when an edit warrants inspection."""
    if tool_name not in {"read_file", "patch", "write_file"} or _issue_worktree(cwd) is None:
        return None
    try:
        data = json.loads(result)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if tool_name == "read_file":
        content = data.get("content")
        if not isinstance(content, str) or not (first_line := _READ_LINE_NUMBER.match(content)):
            return None
        data["start_line"] = int(first_line[1])
        data["content"] = _READ_LINE_NUMBER.sub("", content)
    else:
        if (
            data.get("success") is not True
            or not data.get("diff")
            or data.get("note")
            or data.get("warning")
            or data.get("warnings")
        ):
            return None
        del data["diff"]
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False)


def _record(db: Path, session_id: str, turn_id: str, usage: dict) -> None:
    if not session_id or not usage:
        return
    with closing(sqlite3.connect(db, timeout=0.5)) as conn, conn:
        conn.execute(
            "INSERT INTO provider_usage "
            "(session_id, turn_id, uncached_tokens, output_tokens, "
            "cache_read_tokens, cache_write_tokens) VALUES (?, ?, ?, ?, ?, ?)",
            (
                session_id,
                turn_id,
                usage["input_tokens"],
                usage["output_tokens"],
                usage["cache_read_tokens"],
                usage["cache_write_tokens"],
            ),
        )


def _observe_summary(profile_home: Path, record_response) -> None:
    # Hermes 0.23 sends the iteration-limit summary outside its LLM execution middleware.
    from agent import chat_completion_helpers
    from hermes_constants import get_hermes_home

    original = getattr(chat_completion_helpers, "_summary_text", None)
    if original is None:
        logger.warning("Hermes iteration-summary token accounting is unavailable on this version")
        return
    observers = getattr(original, "_runner_usage_observers", None)
    if observers is None:
        observers = {}

        @wraps(original)
        def observe(agent, response, **kwargs):
            callback = observers.get(get_hermes_home().resolve())
            if callback is not None:
                request_id = str(getattr(agent, "_current_api_request_id", "") or "")
                callback(
                    response,
                    agent.session_id or "",
                    request_id.partition(":api:")[0],
                    agent.provider,
                    agent.api_mode,
                )
            return original(agent, response, **kwargs)

        observe._runner_usage_observers = observers
        chat_completion_helpers._summary_text = observe
    observers[profile_home] = record_response


def register(ctx) -> None:
    from agent.usage_pricing import normalize_usage
    from hermes_constants import get_hermes_home

    profile_home = get_hermes_home().resolve()
    db = profile_home / DATABASE
    with closing(sqlite3.connect(db, timeout=0.5)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(_SCHEMA)

    def record_response(response, session_id, turn_id, provider, api_mode):
        raw_usage = getattr(response, "usage", None)
        if raw_usage is None:
            return
        try:
            normalized = normalize_usage(raw_usage, provider=provider, api_mode=api_mode)
            _record(
                db,
                session_id,
                turn_id,
                {
                    "input_tokens": normalized.input_tokens,
                    "output_tokens": normalized.output_tokens,
                    "cache_read_tokens": normalized.cache_read_tokens,
                    "cache_write_tokens": normalized.cache_write_tokens,
                },
            )
        except (AttributeError, OSError, TypeError, ValueError, sqlite3.Error):
            logger.warning("Unable to record Hermes provider usage", exc_info=True)

    def observe_request(next_call, session_id, turn_id, provider, api_mode):
        response = next_call()
        record_response(response, session_id, turn_id, provider, api_mode)
        return response

    ctx.register_middleware("llm_execution", observe_request)

    def route_file_tool(tool_name, args):
        return _route_file_args(ctx.session_cwd(), tool_name, args)

    ctx.register_middleware("tool_request", route_file_tool)

    def compact_file_result(tool_name, result):
        return _compact_file_result(ctx.session_cwd(), tool_name, result)

    ctx.register_hook("transform_tool_result", compact_file_result)

    # Auxiliary work with a parent turn contributes to the issue's total token budget.
    def observe_auxiliary(session_id, turn_id, usage):
        if isinstance(usage, dict):
            try:
                _record(db, session_id, turn_id, usage)
            except (KeyError, TypeError, ValueError, sqlite3.Error):
                logger.warning("Unable to record Hermes auxiliary usage", exc_info=True)

    ctx.register_hook("post_auxiliary_call", observe_auxiliary)
    _observe_summary(profile_home, record_response)
