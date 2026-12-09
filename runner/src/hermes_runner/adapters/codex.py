"""OpenAI Codex CLI (`codex`) RunnerAdapter (P4)."""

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


def codex_output(stdout: str) -> tuple[str, dict]:
    """Extract the final agent message and reported token usage from Codex JSONL."""
    message = ""
    report: dict = {}
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        item = event.get("item")
        if (
            event.get("type") == "item.completed"
            and isinstance(item, dict)
            and item.get("type") == "agent_message"
            and isinstance(item.get("text"), str)
        ):
            message = item["text"]
        if event.get("type") == "turn.completed" and isinstance(event.get("usage"), dict):
            report = event["usage"]
    return message or stdout.strip(), report


class CodexAdapter:
    name = "codex"

    def __init__(
        self, *, runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run
    ) -> None:
        self._runner = runner

    def _run(self, prompt: str, cfg: AdapterRunConfig) -> RunResult:
        cmd = ["codex", "exec", "--json", "--cd", str(cfg.worktree), "--full-auto"]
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
        output, report = codex_output(res.stdout)
        return RunResult(
            ok=(res.returncode == 0 and not rl),
            exit_code=res.returncode,
            output=output,
            rate_limited=rl,
            error=res.stderr.strip() if res.returncode != 0 else "",
            **usage_fields({**report, **read_usage_report(cfg.usage_file)}),
        )

    def run_once(self, cfg: AdapterRunConfig) -> RunResult:
        return self._run(cfg.query_file.read_text(encoding="utf-8"), cfg)

    def resume(self, session_id: str, prompt: str, cfg: AdapterRunConfig) -> RunResult:
        return self._run(prompt, cfg)

    def parse_usage(self, usage_file: Path) -> tuple[int, int, int]:
        return parse_usage_json(usage_file)

    def check_installed(self) -> tuple[bool, str]:
        return which_binary("codex")
