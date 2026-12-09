"""Agent-agnostic RunnerAdapter protocol and shared dataclasses (P4)."""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Protocol, TypedDict, runtime_checkable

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
    remaining_tokens: int | None = None


@dataclass(frozen=True)
class RunResult:
    ok: bool
    exit_code: int
    session_id: str | None = None
    output: str = ""
    uncached_tokens: int | None = None
    total_tokens: int = 0
    requests: int | None = None
    rate_limited: bool = False
    timed_out: bool = False
    turns_exhausted: bool = False
    error: str = ""
    provider: str = ""
    model: str = ""
    # Token counts cover the whole session, not this call (Hermes `--resume`): the executor
    # books the increase over the session's previous report.
    cumulative_usage: bool = False
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    output_tokens: int | None = None
    token_usage_known: bool = False
    provider_usage: UsageFields | None = None

    @property
    def has_token_usage(self) -> bool:
        return self.token_usage_known or self.total_tokens > 0

    def with_provider_usage(self) -> RunResult:
        """Reconcile per-invocation usage with the provider response totals."""
        observed = self.provider_usage
        if observed is not None and observed["total_tokens"] >= self.total_tokens:
            return replace(self, **observed, provider_usage=None)
        return self


@runtime_checkable
class RunnerAdapter(Protocol):
    """Minimal portable seam for executing 1:1 issue worker sessions (P4)."""

    name: str

    def run_once(self, cfg: AdapterRunConfig) -> RunResult: ...

    def resume(self, session_id: str, prompt: str, cfg: AdapterRunConfig) -> RunResult: ...

    def parse_usage(self, usage_file: Path) -> tuple[int, int, int]: ...

    def check_installed(self) -> tuple[bool, str]: ...


def _to_count(value: object) -> int | None:
    if not isinstance(value, (int, str)) or isinstance(value, bool):
        return None
    try:
        result = int(value)
    except ValueError:
        return None
    return result if result >= 0 else None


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
    """Keep the adapter protocol's legacy three-value usage interface."""
    usage = usage_fields(data, cache_exclusive=cache_exclusive)
    requests = usage["requests"]
    return usage["uncached_tokens"], usage["total_tokens"], requests if requests is not None else 1


class UsageFields(TypedDict):
    uncached_tokens: int | None
    total_tokens: int
    requests: int | None
    cache_read_tokens: int | None
    cache_write_tokens: int | None
    output_tokens: int | None
    token_usage_known: bool


def usage_fields(data: dict, *, cache_exclusive: bool = False) -> UsageFields:
    """Normalize gross/net input reports and preserve missing counters."""
    tokens = data.get("tokens") if isinstance(data.get("tokens"), dict) else {}

    def count(*values: object) -> int | None:
        return next((value for value in map(_to_count, values) if value is not None), None)

    inp = count(data.get("input_tokens"), tokens.get("input"))
    out = count(data.get("output_tokens"), tokens.get("output"))
    cache_read = count(
        data.get("cache_read_tokens"),
        data.get("cached_input_tokens"),
        data.get("cached_tokens"),
        data.get("cache_read_input_tokens"),
        tokens.get("cache_read"),
    )
    cache_write = count(
        data.get("cache_write_tokens"),
        data.get("cache_creation_input_tokens"),
        tokens.get("cache_write"),
    )
    cached = (cache_read or 0) + (cache_write or 0)
    total = count(data.get("total_tokens"), tokens.get("total"))
    uncached = count(data.get("uncached_tokens"), data.get("uncached_input_tokens"))
    if inp is not None and uncached is None:
        if cached and total is not None:
            if out is not None:
                gross_total = inp + out
                if total == gross_total:
                    cache_exclusive = False
                elif total == gross_total + cached:
                    cache_exclusive = True
            else:
                # Legacy reports sometimes omit output. Respect the adapter's known input format.
                cache_exclusive = cache_exclusive or total >= inp + cached
        uncached = inp if cache_exclusive or inp < cached else inp - cached
    requests = count(
        data.get("api_calls"), data.get("requests"), data.get("turns"), tokens.get("calls")
    )
    return UsageFields(
        uncached_tokens=uncached,
        total_tokens=total if total is not None else (uncached or 0) + cached + (out or 0),
        requests=requests,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
        output_tokens=out,
        token_usage_known=total is not None or (uncached is not None and out is not None),
    )


def which_binary(binary: str) -> tuple[bool, str]:
    found = shutil.which(binary)
    return (True, found) if found else (False, f"'{binary}' not found on PATH")
