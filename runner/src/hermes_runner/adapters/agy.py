"""Antigravity (`agy`) RunnerAdapter (P4)."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path

from hermes_runner.adapters.base import (
    AdapterRunConfig,
    RunResult,
    looks_rate_limited,
    parse_usage_json,
    usage_counts,
    which_binary,
)
from hermes_runner.adapters.process import run_worker


class AgyAdapter:
    name = "agy"

    def __init__(
        self, *, runner: Callable[..., subprocess.CompletedProcess[str]] | None = None
    ) -> None:
        self._runner = runner

    def _run(self, prompt: str, cfg: AdapterRunConfig, session_id: str | None = None) -> RunResult:
        cmd = [
            "agy",
            "--dangerously-skip-permissions",
            "--disable-slash-commands",
            "--output-format",
            "json",
        ]
        if cfg.model and cfg.model != "auto":
            cmd.extend(["--model", cfg.model])
        if cfg.reasoning:
            cmd.extend(["--effort", cfg.reasoning])
        if session_id:
            cmd.extend(["--resume", session_id])
        # `agy -p` requires the prompt as its flag argument (never before other flags).
        cmd.extend(["-p", prompt])
        stopped = ""
        try:
            if self._runner is None:
                res, stopped = run_worker(cmd, cfg)
            else:
                res = self._runner(
                    cmd,
                    cwd=cfg.worktree,
                    shell=False,
                    capture_output=True,
                    text=True,
                    timeout=cfg.run_budget_seconds,
                    check=False,
                )
        except subprocess.TimeoutExpired:
            return RunResult(ok=False, exit_code=124, timed_out=True, error="agy timed out")
        except OSError as exc:
            return RunResult(ok=False, exit_code=127, error=str(exc))

        out = res.stdout.strip()
        sid = session_id
        uncached, total, reqs = None, 0, 1
        model = ""
        try:
            data = json.loads(out) if out else {}
            if isinstance(data, dict):
                sid = (
                    str(data.get("conversation_id") or data.get("session_id") or sid or "") or None
                )
                out = str(data.get("response") or data.get("result") or data.get("text") or out)
                usage = data.get("usage")
                model = str(data.get("model") or "")
                if isinstance(usage, dict):
                    uncached, total, reqs = usage_counts({**usage, "turns": data.get("num_turns")})
                elif data.get("num_turns"):
                    reqs = int(data["num_turns"])
        except (json.JSONDecodeError, TypeError, ValueError):
            pass
        if total == 0 and cfg.usage_file.is_file():
            uncached, total, reqs = self.parse_usage(cfg.usage_file)
        rl = not stopped and res.returncode != 0 and looks_rate_limited(f"{res.stderr}\n{out}")
        return RunResult(
            ok=(res.returncode == 0 and not rl),
            exit_code=res.returncode,
            session_id=sid,
            output=out,
            uncached_tokens=uncached,
            total_tokens=total,
            requests=reqs,
            rate_limited=rl,
            timed_out=bool(stopped and res.returncode == 124),
            error=stopped or (res.stderr.strip() if res.returncode != 0 else ""),
            model=model,
        )

    def run_once(self, cfg: AdapterRunConfig) -> RunResult:
        return self._run(cfg.query_file.read_text(encoding="utf-8"), cfg)

    def resume(self, session_id: str, prompt: str, cfg: AdapterRunConfig) -> RunResult:
        return self._run(prompt, cfg, session_id=session_id)

    def parse_usage(self, usage_file: Path) -> tuple[int, int, int]:
        return parse_usage_json(usage_file)

    def check_installed(self) -> tuple[bool, str]:
        return which_binary("agy")
