"""Hermes Agent adapter using isolated `-p issue-runner` profile and live stream-json (T1, O1)."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from hermes_runner.adapters.base import (
    AdapterRunConfig,
    RunResult,
    looks_rate_limited,
    parse_usage_json,
    read_usage_report,
    usage_counts,
    which_binary,
)
from hermes_runner.adapters.process import run_worker

# Same failing command output this many times in a row = the model is patching in circles.
# Run 15 repeated one failure 9x over 27 turns (~550k tokens) before hitting max_turns.
STALL_REPEATS = 3
_FAILED_LINE_RE = re.compile(r"(?m)^(?:FAILED|ERROR) \S+")
_VOLATILE_RE = re.compile(r"0x[0-9a-f]+|\d+")


def failure_signature(tool_output: str) -> str | None:
    """Stable signature of a failing terminal result (None if it succeeded or is unparseable)."""
    try:
        payload = json.loads(tool_output)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("exit_code") in (0, None):
        return None
    text = str(payload.get("output") or "")
    failed = sorted(set(_FAILED_LINE_RE.findall(text)))
    basis = "\n".join(failed) if failed else text[-400:]
    return _VOLATILE_RE.sub("#", basis)


def session_api_calls(profile: str, session_id: str | None) -> int | None:
    """Hermes' live API-call count for a session, read from its own state.db; None if unreadable."""
    if not session_id:
        return None
    home = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes").expanduser()
    db = (
        home / "state.db"
        if profile in ("", "default")
        else home / "profiles" / profile / "state.db"
    )
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1)
        try:
            row = conn.execute(
                "SELECT api_call_count FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return int(row[0]) if row and row[0] is not None else None


class HermesAdapter:
    """Default RunnerAdapter targeting `hermes -p issue-runner chat`."""

    name = "hermes"

    def __init__(self, *, popen_factory: Callable[..., Any] = subprocess.Popen) -> None:
        self._popen = popen_factory

    def _build_base_cmd(self, cfg: AdapterRunConfig, *, include_route: bool = True) -> list[str]:
        # Note: `--usage-file` is a top-level hermes flag (must precede `chat`).
        # gateway_chat accepts the server-side budget via profile config.
        # run_worker separately enforces the caller's subprocess deadline.
        cmd = [
            "hermes",
            "-p",
            cfg.profile,
            "--usage-file",
            str(cfg.usage_file),
            "chat",
            "--in",
            str(cfg.worktree),
            "--yolo",
            "--format",
            "stream-json",
        ]
        if include_route:
            cmd.extend(["--max-turns", str(cfg.max_turns)])
            if cfg.provider:
                cmd.extend(["--provider", cfg.provider])
            if cfg.model and cfg.model != "auto":
                cmd.extend(["--model", cfg.model])
            if cfg.reasoning:
                cmd.extend(["--reasoning", cfg.reasoning])
        return cmd

    def _execute(
        self,
        cmd: list[str],
        cfg: AdapterRunConfig,
        *,
        session_id: str | None = None,
        turn_cap: int | None = None,
    ) -> RunResult:
        output_chunks: list[str] = []
        result_error = ""
        reported_exit: int | None = None
        stream_tokens: dict[str, Any] = {}
        last_failure: str | None = None
        repeats = 0
        stall = ""
        tool_uses = 0

        def on_stdout(raw_line: str) -> None:
            nonlocal session_id, stream_tokens, result_error, reported_exit
            nonlocal last_failure, repeats, stall, tool_uses
            line = raw_line.strip()
            if not line:
                return
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                output_chunks.append(line)
                return
            if not isinstance(event, dict):
                return
            session_id = event.get("session_id") or session_id
            if isinstance(event.get("tokens"), dict):
                stream_tokens = event["tokens"]
            kind = event.get("type")
            if kind == "tool_result" and event.get("name") == "terminal":
                sig = failure_signature(str(event.get("output") or ""))
                if sig is None:
                    last_failure, repeats = None, 0
                elif sig == last_failure:
                    repeats += 1
                    if repeats >= STALL_REPEATS and not stall:
                        stall = f"Worker stalled: same failing output {repeats}x in a row"
                else:
                    last_failure, repeats = sig, 1
            if kind == "tool_use":
                tool_uses += 1
            if kind in ("tool_use", "turn", "progress") and cfg.on_event:
                turn = event.get("turn")
                tool = event.get("detail") or event.get("name") or event.get("tool") or kind
                prefix = f"turn {turn}/{cfg.max_turns}" if turn is not None else kind
                cfg.on_event(f"{prefix} · {tool}")
            if kind == "result":
                result_error = str(event.get("error") or "")
                if isinstance(event.get("exit_code"), int):
                    reported_exit = event["exit_code"]
            text = event.get("text") or event.get("content") or event.get("result")
            if isinstance(text, str) and kind in ("result", "assistant", "message", "final"):
                output_chunks.append(text)

        scope_error = cfg.scope_error

        # Hermes' stream has no per-call event, so its live session row counts the calls. Without
        # it, tool_use events stand in: a turn running tools in parallel counts more than once.
        start_calls = session_api_calls(cfg.profile, session_id) if turn_cap else None

        def capped() -> bool:
            if not turn_cap:
                return False
            now = session_api_calls(cfg.profile, session_id) if start_calls is not None else None
            used = now - start_calls if now is not None and start_calls is not None else tool_uses
            return used > turn_cap

        def stop_reason() -> str | None:
            if capped():
                return f"Turn budget exhausted ({turn_cap}/{turn_cap})"
            return stall or (scope_error() if scope_error else None)

        try:
            completed, stopped = run_worker(
                cmd, replace(cfg, scope_error=stop_reason), on_stdout=on_stdout, popen=self._popen
            )
        except OSError as exc:
            return RunResult(ok=False, exit_code=127, error=str(exc))

        rc = completed.returncode or reported_exit or 0
        output = "\n".join(output_chunks).strip()
        for line in completed.stderr.splitlines():
            if line.startswith(("Session:", "session_id:")):
                session_id = line.partition(":")[2].strip() or session_id
        stderr = "\n".join(
            ln
            for ln in completed.stderr.splitlines()
            if ln.strip() and not ln.strip().startswith(("Session:", "session_id:"))
        )
        report = read_usage_report(cfg.usage_file)
        uncached, total, reqs = usage_counts({**report, "tokens": stream_tokens})
        rate_limited = (
            not stopped and rc != 0 and looks_rate_limited(f"{result_error}\n{stderr}\n{output}")
        )
        # Hermes' result event omits turn_exit_reason, so a max_iterations stop looks like a bare
        # exit 1; the usage file's API-call count is the only signal (run 17: 35/35).
        exhausted = ""
        if rc and cfg.max_turns and reqs >= cfg.max_turns:
            exhausted = f"Turn budget exhausted ({reqs}/{cfg.max_turns})"
            if output:
                exhausted += f". Worker summary: {output[-500:]}"
        error = stopped or result_error or exhausted or stderr or f"hermes exited with code {rc}"
        return RunResult(
            ok=(rc == 0),
            exit_code=rc,
            session_id=session_id,
            output=output,
            uncached_tokens=uncached,
            total_tokens=total,
            requests=reqs,
            rate_limited=rate_limited,
            timed_out=bool(stopped and rc == 124),
            turns_exhausted=bool(exhausted) or capped(),
            error=error if rc else "",
            provider=str(report.get("provider") or ""),
            model=str(report.get("model") or ""),
        )

    def run_once(self, cfg: AdapterRunConfig) -> RunResult:
        cmd = self._build_base_cmd(cfg)
        cmd.extend(["--oneshot", "--query-file", str(cfg.query_file)])
        if cfg.toolsets:
            cmd.extend(["-t", ",".join(cfg.toolsets)])
        if cfg.skills:
            cmd.extend(["-s", ",".join(cfg.skills)])
        return self._execute(cmd, cfg)

    def resume(self, session_id: str, prompt: str, cfg: AdapterRunConfig) -> RunResult:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".md", prefix="hermes-resume-", delete=False, encoding="utf-8"
        ) as tf:
            tf.write(prompt)
            prompt_path = Path(tf.name)
        try:
            # Omit creation route flags on resume so gateway_chat reuses the frozen route.
            cmd = self._build_base_cmd(cfg, include_route=False)
            cmd.extend(["--resume", session_id, "--query-file", str(prompt_path)])
            # Hermes freezes --max-turns at launch and refuses another value on resume, so the
            # repair's own cap is enforced here. Its usage report is the session's running total.
            res = self._execute(cmd, cfg, session_id=session_id, turn_cap=cfg.max_turns)
            return replace(res, cumulative_usage=True)
        finally:
            prompt_path.unlink(missing_ok=True)

    def parse_usage(self, usage_file: Path) -> tuple[int, int, int]:
        return parse_usage_json(usage_file)

    def check_installed(self) -> tuple[bool, str]:
        return which_binary("hermes")
