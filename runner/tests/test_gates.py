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


def test_run_gates_reports_every_failing_gate_together(tmp_path: Path) -> None:
    # Run 33 (#27): the test failure hid a lint failure, so one repair could not fix both.
    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "pytest" in cmd:
            return subprocess.CompletedProcess(cmd, 1, "FAILED tests/t.py::test_a", "")
        if "--check" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "ok", "")
        return subprocess.CompletedProcess(cmd, 1, "E501 Line too long (131 > 100)", "")

    cfg = GatesConfig(
        test="uv run pytest", lint="uv run ruff check .", format_check="ruff format --check ."
    )
    res = run_gates(tmp_path, cfg, run_auto_fix=False, runner=fake_run)
    assert res.passed is False
    assert res.failed_gate == "test, lint"
    assert "[test failed]\nFAILED tests/t.py::test_a" in res.output_tail
    assert "[lint failed]\nE501 Line too long" in res.output_tail
    assert set(res.details) == {"test", "lint", "format_check"}


def test_truncate_tail_keeps_assertion_lines_above_the_tail() -> None:
    output = "\n".join(
        [
            ">       assert len(mapping) == 26",
            "E       AssertionError: assert 24 == 26",
            "tests/test_p02b_mapping.py:196: AssertionError",
            *(f"noise-{i}" for i in range(100)),
            "FAILED tests/test_p02b_mapping.py::test_cli - AssertionError",
        ]
    )
    excerpt = truncate_tail(output, lines=50)
    assert excerpt.startswith("Key failure lines:\nE       AssertionError: assert 24 == 26\n")
    assert "tests/test_p02b_mapping.py:196: AssertionError" in excerpt
    assert excerpt.endswith("FAILED tests/test_p02b_mapping.py::test_cli - AssertionError")
    assert excerpt.count("FAILED tests/test_p02b_mapping.py") == 1
