"""Tests for 0-token auto-fix and local verification gates (T7, Z4, X3)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from hermes_runner.config import GatesConfig
from hermes_runner.gates import run_gates, truncate_tail


def test_truncate_tail_keeps_last_n_lines() -> None:
    text = "\n".join(f"line-{i}" for i in range(150))
    tail = truncate_tail(text, lines=80)
    assert "line-149" in tail
    assert "line-70" in tail
    assert "line-69" not in tail


def test_truncate_tail_caps_long_lines_and_keeps_failure_names() -> None:
    output = "FAILED tests/test_thing.py::test_rule - why\n" + ("x" * 8_000) + "\nlast detail"
    excerpt = truncate_tail(output)
    assert len(excerpt) == 6_000
    assert excerpt.startswith("Failing tests: tests/test_thing.py::test_rule\n")
    assert excerpt.endswith("last detail")


def test_run_gates_runs_auto_fix_before_checks_using_shell_false(tmp_path: Path) -> None:
    calls: list[tuple[list[str], bool]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((cmd, kwargs.get("shell", False)))
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="ok\n", stderr="")

    cfg = GatesConfig(
        auto_fix=["uv run ruff format runner/", "uv run ruff check --fix runner/"],
        test="uv run pytest",
        lint="uv run ruff check runner/",
        format_check="uv run ruff format --check runner/",
    )
    res = run_gates(tmp_path, cfg, runner=fake_run)
    assert res.passed is True
    assert res.auto_fix_ran is True
    assert [c[0] for c in calls] == [
        ["uv", "run", "ruff", "format", "runner/"],
        ["uv", "run", "ruff", "check", "--fix", "runner/"],
        ["uv", "run", "pytest"],
        ["uv", "run", "ruff", "check", "runner/"],
        ["uv", "run", "ruff", "format", "--check", "runner/"],
    ]
    assert all(shell is False for _, shell in calls)


def test_run_gates_truncates_failure_output_to_tail_80_lines(tmp_path: Path) -> None:
    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "pytest" in cmd:
            big = "\n".join(f"pytest-line-{i}" for i in range(120))
            return subprocess.CompletedProcess(args=cmd, returncode=1, stdout=big, stderr="")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="ok", stderr="")

    cfg = GatesConfig(test="uv run pytest", lint="uv run ruff check .")
    res = run_gates(tmp_path, cfg, tail_lines=80, runner=fake_run)
    assert res.passed is False
    assert res.failed_gate == "test"
    lines = res.output_tail.splitlines()
    assert len(lines) == 80
    assert lines[-1] == "pytest-line-119"
    assert "pytest-line-10" not in lines


def test_run_gates_applies_configured_timeout(tmp_path: Path) -> None:
    timeouts: list[int] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        timeouts.append(kwargs["timeout"])
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    res = run_gates(
        tmp_path, GatesConfig(test="uv run pytest", timeout_seconds=900), runner=fake_run
    )
    assert timeouts == [900]
    assert not res.passed
    assert "timed out after 900s" in res.output_tail
