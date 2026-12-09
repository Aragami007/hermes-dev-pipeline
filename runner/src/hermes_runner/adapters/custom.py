"""User-configured custom CLI RunnerAdapter (P4, X3)."""

from __future__ import annotations

import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

from hermes_runner.adapters.base import (
    AdapterRunConfig,
    RunResult,
    looks_rate_limited,
    parse_usage_json,
    read_usage_report,
    usage_fields,
    which_binary,
)


class CustomAdapter:
    name = "custom"

    def __init__(
        self,
        command_template: list[str],
        *,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    ) -> None:
        if not command_template:
            raise ValueError("custom_command must be a non-empty list of arguments")
        self.command_template = list(command_template)
        self._runner = runner

    def _expand(self, cfg: AdapterRunConfig, query_file: Path, session_id: str = "") -> list[str]:
        mapping = {
            "worktree": str(cfg.worktree),
            "query_file": str(query_file),
            "max_turns": str(cfg.max_turns),
            "provider": cfg.provider,
            "model": cfg.model,
            "session_id": session_id,
            "usage_file": str(cfg.usage_file),
            "remaining_tokens": "" if cfg.remaining_tokens is None else str(cfg.remaining_tokens),
        }
        return [arg.format(**mapping) for arg in self.command_template]

    def _exec(self, cmd: list[str], cfg: AdapterRunConfig) -> RunResult:
        try:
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
            return RunResult(
                ok=False,
                exit_code=124,
                timed_out=True,
                error="custom timed out",
                **usage_fields(read_usage_report(cfg.usage_file)),
            )
        except OSError as exc:
            return RunResult(ok=False, exit_code=127, error=str(exc))

        rl = looks_rate_limited(f"{res.stdout}\n{res.stderr}")
        return RunResult(
            ok=(res.returncode == 0 and not rl),
            exit_code=res.returncode,
            output=res.stdout.strip(),
            rate_limited=rl,
            error=res.stderr.strip() if res.returncode != 0 else "",
            **usage_fields(read_usage_report(cfg.usage_file)),
        )

    def run_once(self, cfg: AdapterRunConfig) -> RunResult:
        return self._exec(self._expand(cfg, cfg.query_file), cfg)

    def resume(self, session_id: str, prompt: str, cfg: AdapterRunConfig) -> RunResult:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".md", prefix="custom-resume-", delete=False, encoding="utf-8"
        ) as tf:
            tf.write(prompt)
            prompt_path = Path(tf.name)
        try:
            return self._exec(self._expand(cfg, prompt_path, session_id=session_id), cfg)
        finally:
            prompt_path.unlink(missing_ok=True)

    def parse_usage(self, usage_file: Path) -> tuple[int, int, int]:
        return parse_usage_json(usage_file)

    def check_installed(self) -> tuple[bool, str]:
        return which_binary(self.command_template[0])
