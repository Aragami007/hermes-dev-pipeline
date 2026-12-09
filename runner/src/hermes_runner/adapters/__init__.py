"""Pluggable RunnerAdapter registry (P4)."""

from __future__ import annotations

from hermes_runner.adapters.agy import AgyAdapter
from hermes_runner.adapters.base import AdapterRunConfig, RunnerAdapter, RunResult
from hermes_runner.adapters.claude import ClaudeAdapter
from hermes_runner.adapters.codex import CodexAdapter
from hermes_runner.adapters.custom import CustomAdapter
from hermes_runner.adapters.hermes import HermesAdapter

__all__ = [
    "AdapterRunConfig",
    "AgyAdapter",
    "ClaudeAdapter",
    "CodexAdapter",
    "CustomAdapter",
    "HermesAdapter",
    "RunResult",
    "RunnerAdapter",
    "get_adapter",
]


def get_adapter(engine: str, *, custom_command: list[str] | None = None) -> RunnerAdapter:
    """Return a RunnerAdapter implementation for worker.engine."""
    key = engine.strip().lower()
    if key == "hermes":
        return HermesAdapter()
    if key == "agy":
        return AgyAdapter()
    if key == "codex":
        return CodexAdapter()
    if key == "claude":
        return ClaudeAdapter()
    if key == "custom":
        return CustomAdapter(custom_command or [])
    raise ValueError(f"Unsupported worker engine: {engine!r}")
