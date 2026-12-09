"""Agent-agnostic RunnerAdapter protocol and shared dataclasses (P4)."""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, runtime_checkable

_RATE_LIMIT_RE = re.compile(
    r"(?i)(?:\b429\b|rate[- ]?limit|too many requests|quota exceeded|temporarily unavailable)"
)
# Retired / unrouted model IDs: a dead route costs 0 tokens but used to sink the whole run.
_MODEL_UNAVAILABLE_RE = re.compile(
    r"(?i)(?:has been deprecated|is no longer available|requested model is not supported"
    r"|no endpoints found|unknown provider|model[^\n]{0,40}does not exist|invalid model)"
)


def looks_rate_limited(text: str) -> bool:
    return bool(_RATE_LIMIT_RE.search(text))


def looks_model_unavailable(text: str) -> bool:
    return bool(_MODEL_UNAVAILABLE_RE.search(text))


@dataclass(frozen=True)
class AdapterRunConfig:
    worktree: Path
    query_file: Path
    provider: str
    model: str
    reasoning: str
    max_turns: int
    run_budget_seconds: int
    usage_file: Path
    profile: str = "issue-runner"
    toolsets: list[str] = field(default_factory=lambda: ["terminal", "file", "search"])
    skills: list[str] = field(default_factory=lambda: ["tdd", "ponytail"])
    on_event: Callable[[str], None] | None = None
    scope_error: Callable[[], str | None] | None = None


@dataclass(frozen=True)
class RunResult:
    ok: bool
    exit_code: int
    session_id: str | None = None
    output: str = ""
    uncached_tokens: int | None = None
    total_tokens: int = 0
    requests: int = 1
    rate_limited: bool = False
    timed_out: bool = False
    turns_exhausted: bool = False
    error: str = ""
    provider: str = ""
    model: str = ""
    # Token counts cover the whole session, not this call (Hermes `--resume`): the executor
    # books the increase over the session's previous report.
    cumulative_usage: bool = False


@runtime_checkable
class RunnerAdapter(Protocol):
    """Minimal portable seam for executing 1:1 issue worker sessions (P4)."""

    name: str

    def run_once(self, cfg: AdapterRunConfig) -> RunResult: ...

    def resume(self, session_id: str, prompt: str, cfg: AdapterRunConfig) -> RunResult: ...

    def parse_usage(self, usage_file: Path) -> tuple[int, int, int]: ...

    def check_installed(self) -> tuple[bool, str]: ...


def _to_int(val: object) -> int:
    if val is None or isinstance(val, bool):
        return 0
    try:
        return int(val)
    except (TypeError, ValueError, OverflowError):
        return 0


def read_usage_report(usage_file: Path) -> dict:
    try:
        data = json.loads(usage_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def parse_usage_json(usage_file: Path) -> tuple[int, int, int]:
    """Parse (uncached_tokens, total_tokens, requests) from a JSON usage file."""
    uncached, total, requests = usage_counts(read_usage_report(usage_file))
    return uncached or 0, total, requests


def usage_counts(data: dict, *, cache_exclusive: bool = False) -> tuple[int | None, int, int]:
    """Return (uncached_input, total, requests).

    Hermes has reported `input_tokens` both net of cache reads (run 7: total = input + cache +
    output) and gross (2026-12-09 `chat`: total = input + output). A known total settles which:
    if it already counts the cache on top of the input, the input is net. Without a total,
    `cache_exclusive` decides; an input smaller than the cache can only be net.
    """
    tokens = data.get("tokens") if isinstance(data.get("tokens"), dict) else {}
    input_value = data.get("input_tokens")
    if input_value is None:
        input_value = tokens.get("input")
    inp = _to_int(input_value)
    out = _to_int(data.get("output_tokens") or tokens.get("output"))
    cached = _to_int(
        data.get("cached_tokens") or data.get("cache_read_tokens") or tokens.get("cache_read")
    )
    cache_write = _to_int(data.get("cache_write_tokens") or tokens.get("cache_write"))
    reported_total = _to_int(data.get("total_tokens") or tokens.get("total"))
    if reported_total and cached + cache_write:
        cache_exclusive = reported_total >= inp + cached + cache_write
    uncached = next(
        (
            _to_int(data[key])
            for key in ("uncached_tokens", "uncached_input_tokens")
            if data.get(key) is not None
        ),
        (inp if cache_exclusive or inp < cached + cache_write else inp - cached - cache_write)
        if input_value is not None
        else None,
    )
    total = reported_total or (inp + out) or uncached
    requests = next(
        (
            _to_int(value)
            for value in (
                data.get("api_calls"),
                data.get("requests"),
                data.get("turns"),
                tokens.get("calls"),
            )
            if value is not None
        ),
        1,
    )
    return max(0, uncached) if uncached is not None else None, max(0, total or 0), max(0, requests)


def which_binary(binary: str) -> tuple[bool, str]:
    found = shutil.which(binary)
    return (True, found) if found else (False, f"'{binary}' not found on PATH")
