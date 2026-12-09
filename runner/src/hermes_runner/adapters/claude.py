"""Claude Code (`claude`) RunnerAdapter (P4)."""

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
    read_usage_report,
    usage_fields,
    which_binary,
)


class ClaudeAdapter:
    name = "claude"

    def __init__(
        self, *, runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run
    ) -> None:
        self._runner = runner

    def _run(self, prompt: str, cfg: AdapterRunConfig, session_id: str | None = None) -> RunResult:
        cmd = [
            "claude",
            "-p",
            "--output-format",
            "json",
            "--max-turns",
            str(cfg.max_turns),
        ]
        if session_id:
            cmd.extend(["--resume", session_id])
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
            return RunResult(ok=False, exit_code=124, timed_out=True, error="claude timed out")
        except OSError as exc:
            return RunResult(ok=False, exit_code=127, error=str(exc))

        out = res.stdout.strip()
        sid = session_id
        report = read_usage_report(cfg.usage_file)
        try:
            data = json.loads(out) if out else {}
            if isinstance(data, dict):
                sid = str(data.get("session_id") or sid or "") or None
                out = str(data.get("result") or out)
                if isinstance(data.get("usage"), dict):
                    report = {**data["usage"], "turns": data.get("num_turns"), **report}
        except json.JSONDecodeError:
            pass
        rl = looks_rate_limited(f"{out}\n{res.stderr}")
        return RunResult(
            ok=(res.returncode == 0 and not rl),
            exit_code=res.returncode,
            session_id=sid,
            output=out,
            rate_limited=rl,
            error=res.stderr.strip() if res.returncode != 0 else "",
            **usage_fields(report, cache_exclusive=True),
        )

    def run_once(self, cfg: AdapterRunConfig) -> RunResult:
        return self._run(cfg.query_file.read_text(encoding="utf-8"), cfg)

    def resume(self, session_id: str, prompt: str, cfg: AdapterRunConfig) -> RunResult:
        return self._run(prompt, cfg, session_id=session_id)

    def parse_usage(self, usage_file: Path) -> tuple[int, int, int]:
        return parse_usage_json(usage_file)

    def check_installed(self) -> tuple[bool, str]:
        return which_binary("claude")
