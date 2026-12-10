"""0-token local auto-fix and verification gates with tail-80 truncation (T7, Z4, X3)."""

from __future__ import annotations

import shlex
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from hermes_runner.config import GatesConfig


def truncate_tail(text: str, *, lines: int = 80) -> str:
    """Keep failing pytest IDs and a bounded gate-output excerpt."""
    if lines <= 0:
        return ""
    tail = "\n".join(text.splitlines()[-lines:])
    if len(tail) <= 6_000:
        return tail
    failures = [
        line.split(maxsplit=2)[1][:160]
        for line in tail.splitlines()
        if line.startswith(("FAILED ", "ERROR ")) and len(line.split()) >= 2
    ][:10]
    heading = f"Failing tests: {', '.join(failures)}\n" if failures else ""
    prefix = f"{heading}[Output clipped]\n"
    return prefix + tail[-(6_000 - len(prefix)) :]


@dataclass(frozen=True)
class GateResult:
    passed: bool
    failed_gate: str | None = None
    output_tail: str = ""
    auto_fix_ran: bool = False
    details: dict[str, tuple[int, str]] = field(default_factory=dict)

    def summary_line(self) -> str:
        if self.passed:
            ran = ", ".join(self.details.keys()) or "none"
            return f"PASS ({ran})"
        return f"FAIL ({self.failed_gate})"


def _run_cmd(
    worktree: Path,
    command: str,
    runner: Callable[..., subprocess.CompletedProcess[str]],
    timeout: int = 300,
) -> tuple[int, str]:
    argv = shlex.split(command)
    if not argv:
        return 0, ""
    try:
        res = runner(
            argv,
            cwd=worktree,
            shell=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        combined = "\n".join(p for p in (res.stdout.strip(), res.stderr.strip()) if p)
        return res.returncode, combined
    except subprocess.TimeoutExpired:
        return 124, f"Gate command timed out after {timeout}s: {command}"
    except OSError as exc:
        return 127, f"Failed to run gate command '{command}': {exc}"


def run_gates(
    worktree: Path,
    gates: GatesConfig,
    *,
    tail_lines: int = 80,
    run_auto_fix: bool = True,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> GateResult:
    """Run deterministic 0-token auto_fix commands, then test/lint/format_check gates (Z4, X3)."""
    auto_fix_ran = False
    if run_auto_fix and gates.auto_fix:
        for fix_cmd in gates.auto_fix:
            if fix_cmd.strip():
                _run_cmd(worktree, fix_cmd, runner, gates.timeout_seconds)
                auto_fix_ran = True

    checks: list[tuple[str, str]] = [
        ("test", gates.test),
        ("lint", gates.lint),
        ("format_check", gates.format_check),
    ]
    details: dict[str, tuple[int, str]] = {}

    for name, cmd in checks:
        if not cmd.strip():
            continue
        rc, out = _run_cmd(worktree, cmd, runner, gates.timeout_seconds)
        details[name] = (rc, out)
        if rc != 0:
            return GateResult(
                passed=False,
                failed_gate=name,
                output_tail=truncate_tail(out, lines=tail_lines),
                auto_fix_ran=auto_fix_ran,
                details=details,
            )

    return GateResult(
        passed=True,
        failed_gate=None,
        output_tail="",
        auto_fix_ran=auto_fix_ran,
        details=details,
    )
