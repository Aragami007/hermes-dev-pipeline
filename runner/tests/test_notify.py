"""Tests for the non-blocking, ordered stage notifier."""

from __future__ import annotations

import subprocess
import time
from typing import Any

from hermes_runner.config import NotificationsConfig
from hermes_runner.notify import Notifier


def test_background_notifier_never_blocks_the_pipeline_and_keeps_order() -> None:
    delivered: list[str] = []

    def slow_send(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        time.sleep(0.2)  # a real `hermes send` pays ~1-2s of process startup
        delivered.append(cmd[-1])
        return subprocess.CompletedProcess(cmd, 0, "", "")

    cfg = NotificationsConfig(enabled=True, provider="hermes-send", target="discord", events=[])
    notifier = Notifier(cfg, runner=slow_send, background=True)

    started = time.monotonic()
    for i in range(3):
        assert notifier.send("stage", f"msg {i}")
    assert time.monotonic() - started < 0.1

    notifier.flush(timeout=5)
    assert delivered == ["msg 0", "msg 1", "msg 2"]
