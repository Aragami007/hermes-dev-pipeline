"""Tests for 0-token pre-LLM WhatsApp command parser and dispatcher (W1, Z3)."""

from __future__ import annotations

from pathlib import Path

from hermes_runner.commands import ParsedCommand, dispatch_command, parse_command
from hermes_runner.state import StateStore


def test_parse_command_matches_all_supported_verbs_and_ignores_normal_chat() -> None:
    assert parse_command("approve acme/demo") == ParsedCommand(action="approve", repo="acme/demo")
    assert parse_command("approve") == ParsedCommand(action="approve")
    assert parse_command("replan acme/demo #14 heavy") == ParsedCommand(
        action="replan", repo="acme/demo", issue_number=14, tier="heavy"
    )
    assert parse_command("replan #7 fast") == ParsedCommand(
        action="replan", issue_number=7, tier="fast"
    )
    assert parse_command("#14 1") == ParsedCommand(action="decide", issue_number=14, choice="1")
    assert parse_command("#14 use sqlite") == ParsedCommand(
        action="decide", issue_number=14, choice="use sqlite"
    )
    assert parse_command("pause acme/demo") == ParsedCommand(action="pause", repo="acme/demo")
    assert parse_command("push acme/demo #26") == ParsedCommand(
        action="push", repo="acme/demo", issue_number=26
    )
    assert parse_command("push #26") == ParsedCommand(action="push", issue_number=26)
    assert parse_command("status") == ParsedCommand(action="status")
    assert parse_command("hey how is the weather today?") is None
    assert parse_command("please approve this later") is None


def test_dispatch_command_updates_state_and_invokes_decide_hook(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
    store.save_plan("acme/demo", {"windows": []}, status="pending")

    decided: list[tuple[str | None, int, str]] = []

    def on_decide(repo: str | None, issue_num: int, choice: str) -> str:
        decided.append((repo, issue_num, choice))
        return f"Resumed #{issue_num} with choice {choice}"

    r1 = dispatch_command(parse_command("approve acme/demo"), store, default_repo="acme/demo")  # type: ignore[arg-type]
    assert "approved" in r1.lower()
    assert store.get_plan("acme/demo")["status"] == "approved"  # type: ignore[index]

    r2 = dispatch_command(
        parse_command("replan acme/demo #9 heavy"), store, default_repo="acme/demo"
    )  # type: ignore[arg-type]
    assert "#9" in r2 and "heavy" in r2
    assert store.get_plan("acme/demo")["overrides"] == {9: "heavy"}  # type: ignore[index]

    r3 = dispatch_command(parse_command("pause acme/demo"), store, default_repo="acme/demo")  # type: ignore[arg-type]
    assert "paused" in r3.lower()
    assert store.get_plan("acme/demo")["status"] == "paused"  # type: ignore[index]

    r4 = dispatch_command(
        parse_command("#14 2"),  # type: ignore[arg-type]
        store,
        default_repo="acme/demo",
        on_decide=on_decide,
    )
    assert decided == [("acme/demo", 14, "2")]
    assert "Resumed #14" in r4

    r5 = dispatch_command(parse_command("status"), store, default_repo="acme/demo")  # type: ignore[arg-type]
    assert "acme/demo" in r5
    store.close()
