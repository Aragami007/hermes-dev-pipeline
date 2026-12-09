"""Tests for pluggable RunnerAdapter protocol and built-in adapters (P4, T1, O1, X3)."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from hermes_runner.adapters import get_adapter
from hermes_runner.adapters import process as worker_process
from hermes_runner.adapters.agy import AgyAdapter
from hermes_runner.adapters.base import AdapterRunConfig, RunnerAdapter
from hermes_runner.adapters.claude import ClaudeAdapter
from hermes_runner.adapters.codex import CodexAdapter
from hermes_runner.adapters.custom import CustomAdapter
from hermes_runner.adapters.hermes import HermesAdapter


def _cfg(tmp_path: Path, on_event: Any = None) -> AdapterRunConfig:
    q = tmp_path / "query.md"
    q.write_text("Implement issue #1\n", encoding="utf-8")
    return AdapterRunConfig(
        worktree=tmp_path,
        query_file=q,
        provider="openrouter",
        model="qwen/qwen3-coder:free",
        reasoning="medium",
        max_turns=25,
        run_budget_seconds=900,
        usage_file=tmp_path / "usage.json",
        profile="issue-runner",
        toolsets=["terminal", "file", "search"],
        skills=["tdd", "ponytail"],
        on_event=on_event,
    )


def test_hermes_adapter_builds_isolated_profile_cmd_streams_events_and_parses_usage(
    tmp_path: Path,
) -> None:
    events: list[str] = []
    cfg = _cfg(tmp_path, on_event=events.append)
    cfg.usage_file.write_text(
        json.dumps({"uncached_tokens": 12000, "total_tokens": 15000, "requests": 4}),
        encoding="utf-8",
    )

    stream_lines = [
        json.dumps({"type": "session", "session_id": "sess-42"}) + "\n",
        json.dumps({"type": "tool_use", "turn": 3, "tool": "terminal", "detail": "pytest"}) + "\n",
        json.dumps({"type": "result", "text": "---PR_SUMMARY---\nSummary: ok\n---PR_SUMMARY---"})
        + "\n",
    ]
    recorded_cmd: list[str] = []
    recorded_shell: bool = True

    class FakePopen:
        def __init__(self, cmd: list[str], **kwargs: Any) -> None:
            nonlocal recorded_cmd, recorded_shell
            recorded_cmd = cmd
            recorded_shell = kwargs.get("shell", False)
            self.stdout = iter(stream_lines)
            self.stderr = iter([])
            self.returncode = 0

        def wait(self, timeout: int | None = None) -> int:
            return self.returncode

        def kill(self) -> None:
            pass

    adapter = HermesAdapter(popen_factory=FakePopen)
    assert isinstance(adapter, RunnerAdapter)
    res = adapter.run_once(cfg)

    assert recorded_shell is False
    assert recorded_cmd[:3] == ["hermes", "-p", "issue-runner"]
    assert recorded_cmd.index("--usage-file") < recorded_cmd.index("chat")
    assert "--run-budget" not in recorded_cmd
    assert "--oneshot" in recorded_cmd
    assert "--yolo" in recorded_cmd
    assert "--format" in recorded_cmd and "stream-json" in recorded_cmd
    assert "-t" in recorded_cmd and "terminal,file,search" in recorded_cmd
    assert "-s" in recorded_cmd and "tdd,ponytail" in recorded_cmd
    assert "--usage-file" in recorded_cmd

    assert res.ok is True
    assert res.session_id == "sess-42"
    assert res.uncached_tokens == 12000
    assert res.total_tokens == 15000
    assert res.requests == 4
    assert "---PR_SUMMARY---" in res.output
    assert any("turn 3/25" in e for e in events)


def test_hermes_adapter_resume_uses_resume_flag_and_detects_429(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    recorded: list[str] = []

    class FakePopen429:
        def __init__(self, cmd: list[str], **kwargs: Any) -> None:
            nonlocal recorded
            recorded = cmd
            self.stdout = iter([])
            self.stderr = iter(["HTTP 429 Too Many Requests: rate limit exceeded\n"])
            self.returncode = 1

        def wait(self, timeout: int | None = None) -> int:
            return 1

        def kill(self) -> None:
            pass

    adapter = HermesAdapter(popen_factory=FakePopen429)
    res = adapter.resume("sess-42", "Fix test failure", cfg)
    assert "--resume" in recorded and "sess-42" in recorded
    assert res.ok is False
    assert res.rate_limited is True


def test_portable_adapters_and_factory(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    seen_cmds: list[tuple[list[str], bool]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_cmds.append((cmd, kwargs.get("shell", False)))
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout=json.dumps({"session_id": "s1", "result": "done"}),
            stderr="",
        )

    for adapter in (
        AgyAdapter(runner=fake_run),
        CodexAdapter(runner=fake_run),
        ClaudeAdapter(runner=fake_run),
        CustomAdapter(["my-agent", "--in", "{worktree}", "--q", "{query_file}"], runner=fake_run),
    ):
        res = adapter.run_once(cfg)
        assert res.ok is True

    assert len(seen_cmds) == 4
    assert all(shell is False for _, shell in seen_cmds)
    assert seen_cmds[0][0][0] == "agy"
    assert seen_cmds[1][0][0] == "codex"
    assert seen_cmds[2][0][0] == "claude"
    assert seen_cmds[3][0][0] == "my-agent"

    assert isinstance(get_adapter("hermes"), HermesAdapter)
    assert isinstance(get_adapter("agy"), AgyAdapter)
    assert isinstance(get_adapter("codex"), CodexAdapter)
    assert isinstance(get_adapter("claude"), ClaudeAdapter)
    assert isinstance(get_adapter("custom", custom_command=["echo", "{query_file}"]), CustomAdapter)
    with pytest.raises(ValueError):
        get_adapter("unknown-engine")


def test_parse_usage_json_handles_null_fields_and_nested_tokens(tmp_path: Path) -> None:
    from hermes_runner.adapters.base import parse_usage_json

    null_usage = tmp_path / "null_usage.json"
    null_usage.write_text(
        json.dumps({"input_tokens": None, "output_tokens": None, "cached_tokens": None}),
        encoding="utf-8",
    )
    assert parse_usage_json(null_usage) == (0, 0, 1)

    nested_usage = tmp_path / "nested.json"
    nested_usage.write_text(
        json.dumps({"tokens": {"input": 9000, "output": 100, "total": 9100, "cache_read": 3000}}),
        encoding="utf-8",
    )
    assert parse_usage_json(nested_usage) == (6000, 9100, 1)

    # Real Hermes `--usage-file` (run 7): `input_tokens` already EXCLUDES cache reads
    # (agent/turn_usage.py: input_tokens = prompt_tokens - cache_read).
    hermes = tmp_path / "hermes.json"
    hermes.write_text(
        json.dumps(
            {
                "input_tokens": 81750,
                "output_tokens": 11383,
                "cache_read_tokens": 2364800,
                "total_tokens": 2457933,
                "api_calls": 35,
            }
        ),
        encoding="utf-8",
    )
    assert parse_usage_json(hermes) == (81750, 2457933, 35)


def test_hermes_usage_report_is_cache_exclusive() -> None:
    from hermes_runner.adapters.base import usage_counts

    # Flat Hermes report keys: never subtract cache from an already-exclusive input count.
    report = {"input_tokens": 9000, "cache_read_tokens": 3000, "total_tokens": 12100}
    assert usage_counts(report, cache_exclusive=True)[0] == 9000


def test_looks_model_unavailable_matches_retired_and_unrouted_models() -> None:
    from hermes_runner.adapters.base import looks_model_unavailable

    assert looks_model_unavailable('HTTP 400: The requested model "gpt-5.4" has been deprecated')
    assert looks_model_unavailable("HTTP 400: The requested model is not supported.")
    assert looks_model_unavailable("No endpoints found for qwen/qwen3-coder:free.")
    assert looks_model_unavailable("Unknown provider 'copilot'.")
    assert not looks_model_unavailable("AssertionError: tests failed")


def test_hermes_deadline_covers_blocked_pipes(tmp_path: Path) -> None:
    cfg = replace(_cfg(tmp_path), run_budget_seconds=1)
    script = "import sys, time; sys.stderr.write('x' * 100_000); time.sleep(2)"
    started = time.monotonic()
    result = HermesAdapter()._execute([sys.executable, "-c", script], cfg)
    assert result.timed_out
    assert time.monotonic() - started < 2


def test_scope_guard_stops_an_active_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "oversized"
    monkeypatch.setattr(worker_process, "_SCOPE_CHECK_INTERVAL", 0.02)
    cfg = replace(_cfg(tmp_path), scope_error=lambda: "scope exceeded" if marker.exists() else None)
    result = HermesAdapter()._execute(
        [
            sys.executable,
            "-c",
            "from pathlib import Path; import time; Path('oversized').touch(); time.sleep(2)",
        ],
        cfg,
    )
    assert result.exit_code == 125
    assert result.error == "scope exceeded"


def _tool_result(output: str, exit_code: int) -> str:
    body = json.dumps({"output": output, "exit_code": exit_code, "error": None})
    return json.dumps({"type": "tool_result", "name": "terminal", "output": body})


def test_hermes_stops_a_worker_stuck_on_the_same_failing_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker_process, "_SCOPE_CHECK_INTERVAL", 0.02)
    # Run 15: identical failures (only counts/timings differ) while the model kept patching.
    lines = [
        _tool_result(f"F..F\nFAILED tests/t.py::test_a - assert {n} == 200\n2 failed in 0.{n}s", 1)
        for n in (1999, 1800, 1999)
    ]
    script = (
        "import sys, time\n"
        + "".join(f"print({line!r}, flush=True)\n" for line in lines)
        + "time.sleep(5)\n"
    )
    started = time.monotonic()
    result = HermesAdapter()._execute([sys.executable, "-c", script], _cfg(tmp_path))
    assert time.monotonic() - started < 3
    assert not result.ok and "stalled" in result.error


def test_hermes_stall_guard_resets_when_the_failure_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker_process, "_SCOPE_CHECK_INTERVAL", 0.02)
    lines = [
        _tool_result("FAILED tests/t.py::test_a - boom", 1),
        _tool_result("FAILED tests/t.py::test_a - boom", 1),
        _tool_result("FAILED tests/t.py::test_b - other", 1),  # progress: new failure
        _tool_result("1 passed", 0),
        _tool_result("FAILED tests/t.py::test_b - other", 1),
    ]
    script = "".join(f"print({line!r})\n" for line in lines)
    result = HermesAdapter()._execute([sys.executable, "-c", script], _cfg(tmp_path))
    assert "stalled" not in result.error


def test_hermes_names_an_exhausted_turn_budget_and_keeps_the_summary(tmp_path: Path) -> None:
    # Run 17: 35/35 API calls, exit 1, no error field -> reported as "hermes exited with code 1".
    cfg = _cfg(tmp_path)
    cfg.usage_file.write_text(json.dumps({"api_calls": 25}), encoding="utf-8")
    summary = "Fixed 3 of 5 defects; normalization bypass still open."
    result_line = json.dumps({"type": "result", "exit_code": 1, "text": summary})
    script = f"import sys\nprint({result_line!r})\nsys.exit(1)\n"
    result = HermesAdapter()._execute([sys.executable, "-c", script], cfg)
    assert not result.ok
    assert "Turn budget exhausted (25/25)" in result.error
    assert summary in result.error


def test_hermes_gross_input_report_subtracts_cache_reads() -> None:
    from hermes_runner.adapters.base import usage_counts

    # Live `hermes chat` 2026-12-09: `total = input + output`, so `input_tokens` INCLUDES the
    # 3968 cache reads (Hermes' own session row books 8863 net). Run 21 booked 4.5M "uncached"
    # Codex tokens this way against a true 85k.
    report = {
        "input_tokens": 12831,
        "cache_read_tokens": 3968,
        "cache_write_tokens": 0,
        "output_tokens": 5,
        "total_tokens": 12836,
        "api_calls": 1,
    }
    assert usage_counts(report) == (8863, 12836, 1)
    assert usage_counts(report, cache_exclusive=True)[0] == 8863
    nested = {"tokens": {"input": 12831, "output": 5, "total": 12836, "cache_read": 3968}}
    assert usage_counts(nested, cache_exclusive=True)[0] == 8863


def test_hermes_resume_result_is_flagged_session_cumulative(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    cfg.usage_file.write_text(
        json.dumps({"input_tokens": 100, "output_tokens": 1, "total_tokens": 101, "api_calls": 1}),
        encoding="utf-8",
    )

    class FakePopen:
        def __init__(self, cmd: list[str], **kwargs: Any) -> None:
            self.stdout = iter([json.dumps({"type": "result", "text": "ok"}) + "\n"])
            self.stderr = iter([])
            self.returncode = 0

        def wait(self, timeout: int | None = None) -> int:
            return 0

        def kill(self) -> None:
            pass

    adapter = HermesAdapter(popen_factory=FakePopen)
    assert adapter.resume("sess-1", "fix it", cfg).cumulative_usage is True
    assert adapter.run_once(cfg).cumulative_usage is False


def test_hermes_resume_enforces_the_repair_turn_cap_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Hermes freezes --max-turns at launch and refuses another value on --resume (run 22), and its
    # stream has no per-call event (run 25: an 8-turn gate repair ran 25 calls). Hermes' live
    # session row counts the calls exactly.
    import sqlite3

    monkeypatch.setattr(worker_process, "_SCOPE_CHECK_INTERVAL", 0.02)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hh"))
    db = tmp_path / "hh" / "profiles" / "issue-runner" / "state.db"
    db.parent.mkdir(parents=True)
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, api_call_count INTEGER)")
        conn.execute("INSERT INTO sessions VALUES ('sess-1', 25)")
    script = (
        "import sqlite3, time\n"
        f"conn = sqlite3.connect({str(db)!r})\n"
        "for _ in range(30):\n"
        "    conn.execute('UPDATE sessions SET api_call_count = api_call_count + 1')\n"
        "    conn.commit()\n"
        "    time.sleep(0.05)\n"
        "time.sleep(5)\n"
    )
    cfg = replace(_cfg(tmp_path), max_turns=8)
    started = time.monotonic()
    result = HermesAdapter()._execute(
        [sys.executable, "-c", script], cfg, session_id="sess-1", turn_cap=8
    )
    assert time.monotonic() - started < 4
    assert not result.ok and result.turns_exhausted
    assert result.error.startswith("Turn budget exhausted (8/8)")
    with sqlite3.connect(db) as conn:
        calls = conn.execute("SELECT api_call_count FROM sessions").fetchone()[0]
    assert 25 + 8 < calls < 25 + 15

    # No readable session row: fall back to tool_use events, which can only stop early.
    lines = [json.dumps({"type": "tool_use", "name": "terminal"}) for _ in range(12)]
    tool_script = "import time\n" + "".join(f"print({ln!r}, flush=True)\n" for ln in lines)
    tool_script += "time.sleep(5)\n"
    result = HermesAdapter()._execute(
        [sys.executable, "-c", tool_script], cfg, session_id="missing", turn_cap=8
    )
    assert result.turns_exhausted

    seen: dict[str, Any] = {}

    def fake_execute(self: HermesAdapter, cmd: list[str], cfg: Any, **kw: Any) -> Any:
        seen.update(kw, cmd=cmd)
        from hermes_runner.adapters.base import RunResult

        return RunResult(ok=True, exit_code=0)

    monkeypatch.setattr(HermesAdapter, "_execute", fake_execute)
    HermesAdapter().resume("sess-1", "fix", cfg)
    assert seen["turn_cap"] == 8 and "--max-turns" not in seen["cmd"]
