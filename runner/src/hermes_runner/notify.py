"""0-token multi-platform notifications via `hermes send` or stdlib webhook (D1, Z2, X3)."""

from __future__ import annotations

import atexit
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from queue import Queue
from threading import Thread

from hermes_runner.config import NotificationsConfig
from hermes_runner.github import scrub_secrets


class Notifier:
    """Dispatches 0-token stage, decision, PR, and failure alerts (D1)."""

    def __init__(
        self,
        config: NotificationsConfig,
        *,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        background: bool = False,
    ) -> None:
        self.config = config
        self._runner = runner
        # Background mode: stage alerts never block the pipeline on `hermes send` startup.
        self._background = background
        self._queue: Queue[tuple[str, str]] | None = None

    def _start_worker(self) -> Queue[tuple[str, str]]:
        if self._queue is None:
            self._queue = Queue()
            queue = self._queue

            def drain() -> None:
                while True:
                    event, msg = queue.get()
                    try:
                        self._deliver(event, msg)
                    finally:
                        queue.task_done()

            Thread(target=drain, name="hermes-notifier", daemon=True).start()
            atexit.register(self.flush)
        return self._queue

    def flush(self, timeout: float = 60.0) -> None:
        """Wait (bounded) for queued alerts so the last ones survive process exit."""
        deadline = time.monotonic() + timeout
        while self._queue is not None and self._queue.unfinished_tasks:
            if time.monotonic() >= deadline:
                return
            time.sleep(0.05)

    def send(self, event: str, message: str) -> bool:
        if not self.config.enabled:
            return False
        if self.config.provider == "none":
            return False
        if (
            event not in ("plan", "command")
            and self.config.events
            and event not in self.config.events
        ):
            return False

        safe_msg = scrub_secrets(message)
        if self._background:
            self._start_worker().put((event, safe_msg))
            return True
        return self._deliver(event, safe_msg)

    def _deliver(self, event: str, safe_msg: str) -> bool:
        # One retry covers transient gateway/Discord hiccups; a final failure is reported
        # on stderr (the service journal) so a lost update is never silent.
        if self._deliver_once(event, safe_msg) or self._deliver_once(event, safe_msg):
            return True
        print(
            f"[notify-failed] {event} via {self.config.provider}:{self.config.target}",
            file=sys.stderr,
        )
        return False

    def _deliver_once(self, event: str, safe_msg: str) -> bool:
        if self.config.provider == "hermes-send":
            try:
                res = self._runner(
                    ["hermes", "send", "--to", self.config.target, safe_msg],
                    shell=False,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                return res.returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                return False

        if self.config.provider == "webhook" and self.config.webhook_url:
            payload = json.dumps({"event": event, "text": safe_msg}).encode("utf-8")
            req = urllib.request.Request(
                self.config.webhook_url,
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    return 200 <= int(resp.status) < 300
            except (urllib.error.URLError, TimeoutError, OSError):
                return False

        return False
