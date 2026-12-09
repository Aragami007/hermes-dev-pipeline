"""OpenAI Codex CLI (`codex`) RunnerAdapter (P4)."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path

from hermes_runner.adapters.base import (
    AdapterRunConfig,
    RunResult,
    looks_rate_limited,
    parse_usage_json,
    which_binary,
)


class CodexAdapter:
    name = "codex"

    def __init__(
        self, *, runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run
    ) -> None:
        self._runner = runner

    def _run(self, prompt: str, cfg: AdapterRunConfig) -> RunResult:
        cmd = ["codex", "exec", "--cd", str(cfg.worktree), "--full-auto"]
        if cfg.model and cfg.model != "auto":
            cmd.extend(["--model", cfg.model])
        try:
            res = self._runner(
                cmd,
                cwd=cfg.worktree,
                input=prompt,
                shell=False,
                capture_output=True,
                text=True,
                timeout=cfg.run_budget_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return RunResult(ok=False, exit_code=124, timed_out=True, error="codex timed out")
        except OSError as exc:
            return RunResult(ok=False, exit_code=127, error=str(exc))

        rl = looks_rate_limited(f"{res.stdout}\n{res.stderr}")
        uncached, total, reqs = self.parse_usage(cfg.usage_file)
        return RunResult(
            ok=(res.returncode == 0 and not rl),
            exit_code=res.returncode,
            output=res.stdout.strip(),
            uncached_tokens=uncached,
            total_tokens=total,
            requests=reqs,
            rate_limited=rl,
            error=res.stderr.strip() if res.returncode != 0 else "",
        )

    def run_once(self, cfg: AdapterRunConfig) -> RunResult:
        return self._run(cfg.query_file.read_text(encoding="utf-8"), cfg)

    def resume(self, session_id: str, prompt: str, cfg: AdapterRunConfig) -> RunResult:
        return self._run(prompt, cfg)

    def parse_usage(self, usage_file: Path) -> tuple[int, int, int]:
        return parse_usage_json(usage_file)

    def check_installed(self) -> tuple[bool, str]:
        return which_binary("codex")
