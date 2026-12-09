"""Read worker output while enforcing a deadline and checking worktree scope."""

from __future__ import annotations

import os
import signal
import subprocess
import time
from collections.abc import Callable
from contextlib import suppress
from queue import Empty, Queue
from threading import Thread
from typing import IO, Any

from hermes_runner.adapters.base import AdapterRunConfig

_SCOPE_CHECK_INTERVAL = 5


def run_worker(
    cmd: list[str],
    cfg: AdapterRunConfig,
    *,
    on_stdout: Callable[[str], None] | None = None,
    on_stderr: Callable[[str], None] | None = None,
    popen: Callable[..., Any] = subprocess.Popen,
) -> tuple[subprocess.CompletedProcess[str], str]:
    """Return captured output and an interruption reason, if the runner stopped the process."""
    deadline = time.monotonic() + cfg.run_budget_seconds
    proc = popen(
        cmd,
        cwd=cfg.worktree,
        shell=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        start_new_session=True,
    )
    chunks: dict[str, list[str]] = {"stdout": [], "stderr": []}
    events: Queue[tuple[str, str | None]] = Queue()

    def drain(name: str, pipe: IO[str]) -> None:
        try:
            for line in pipe:
                events.put((name, line))
        finally:
            if hasattr(pipe, "close"):
                pipe.close()
            events.put((name, None))

    readers = [
        Thread(target=drain, args=(name, pipe), daemon=True)
        for name, pipe in (("stdout", proc.stdout), ("stderr", proc.stderr))
        if pipe is not None
    ]
    for reader in readers:
        reader.start()

    def record(name: str, line: str) -> None:
        if name == "stdout" and on_stdout is not None:
            on_stdout(line)
        else:
            chunks[name].append(line)
            if name == "stderr" and on_stderr is not None:
                on_stderr(line)

    reason = ""
    next_scope_check = time.monotonic() + _SCOPE_CHECK_INTERVAL
    try:
        open_streams = len(readers)
        while open_streams:
            now = time.monotonic()
            if now >= deadline:
                raise subprocess.TimeoutExpired(cmd, cfg.run_budget_seconds)
            if cfg.scope_error and now >= next_scope_check:
                reason = cfg.scope_error() or ""
                if reason:
                    break
                next_scope_check = now + _SCOPE_CHECK_INTERVAL
            wake = min(deadline, next_scope_check) if cfg.scope_error else deadline
            try:
                name, line = events.get(timeout=max(0, wake - time.monotonic()))
            except Empty:
                continue
            if line is None:
                open_streams -= 1
            else:
                record(name, line)
        if not reason:
            rc = proc.wait(timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        reason = f"Worker exceeded its {cfg.run_budget_seconds}s deadline"
    finally:
        if reason or proc.returncode is None:
            # Workers can launch tools that inherit their pipes. Stop the whole process group.
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()

    if reason:
        rc = 124 if reason.startswith("Worker exceeded") else 125
        # Preserve diagnostics and any session id that arrived around the deadline.
        for reader in readers:
            reader.join(timeout=0.1)
        while not events.empty():
            name, line = events.get_nowait()
            if line is not None:
                record(name, line)
    return subprocess.CompletedProcess(
        cmd, rc, "".join(chunks["stdout"]), "".join(chunks["stderr"])
    ), reason
