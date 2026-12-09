"""Pure-Python ANSI live checkpoint dashboard (`hermes-runner watch` & `status`, O2)."""

from __future__ import annotations

import sys
import time

from hermes_runner.config import RepoConfig
from hermes_runner.state import StateStore

_RESET = "\033[0m"
_BOLD = "\033[1m"
_DIM = "\033[2m"
_GREEN = "\033[32m"
_YELLOW = "\033[33m"
_RED = "\033[31m"
_CYAN = "\033[36m"


def _fmt_elapsed(seconds: float) -> str:
    secs = max(0, int(seconds))
    mins, rem = divmod(secs, 60)
    if mins >= 60:
        hrs, mins = divmod(mins, 60)
        return f"{hrs}h{mins:02d}m"
    return f"{mins}m{rem:02d}s" if mins else f"{rem}s"


def _bar(pct: int, width: int = 20) -> str:
    clamped = max(0, min(100, pct))
    filled = int(round(clamped * width / 100))
    return "█" * filled + "░" * (width - filled)


def render_dashboard(
    state: StateStore,
    *,
    config: RepoConfig | None = None,
    repo: str | None = None,
    now: float | None = None,
    color: bool = True,
    limit: int = 8,
) -> str:
    """Render 0-dependency ANSI terminal progress bar, quota headroom, and checkpoint tree (O2)."""
    ref = now if now is not None else time.time()
    c_bold = _BOLD if color else ""
    c_dim = _DIM if color else ""
    c_green = _GREEN if color else ""
    c_yellow = _YELLOW if color else ""
    c_red = _RED if color else ""
    c_cyan = _CYAN if color else ""
    c_reset = _RESET if color else ""

    runs = state.list_runs(repo=repo, limit=limit)
    done_count = sum(1 for r in runs if r["status"] in ("pr_opened", "merged"))
    total_count = len(runs)
    pct = int(round(done_count * 100 / total_count)) if total_count else 0

    header_repo = repo or (config.repo if config else "all repos")
    lines = [
        f"{c_bold}hermes-runner{c_reset} · {header_repo}",
        f"Progress: [{_bar(pct)}] {done_count}/{total_count} issues · {pct}%",
    ]

    if config and config.quota.providers:
        lines.append("")
        lines.append(f"{c_bold}5h Quota Headroom (80% dispatch cap):{c_reset}")
        for pname, pconf in config.quota.providers.items():
            used = state.window_uncached_tokens(
                pname, window_hours=config.quota.window_hours, now=ref
            )
            cap = pconf.max_uncached_tokens_per_window
            p_pct = min(100, int(round(used * 100 / cap))) if cap > 0 else 0
            lines.append(
                f"  {pname:<14} [{_bar(p_pct, 14)}] {p_pct:3d}% ({used // 1000}k/{cap // 1000}k)"
            )

    if not runs:
        lines.append("")
        lines.append(f"{c_dim}No runs recorded yet.{c_reset}")
        return "\n".join(lines)

    status_glyph = {
        "done": (c_green, "✓"),
        "active": (c_cyan, "●"),
        "pending": (c_dim, "○"),
        "failed": (c_red, "✗"),
        "skipped": (c_yellow, "⊘"),
    }

    for run in runs:
        lines.append("")
        r_status = str(run["status"])
        model_tag = f"{run['provider']}/{run['model']}" if run.get("provider") else "unassigned"
        lines.append(
            f"{c_bold}#{run['issue_number']} {run['title']}{c_reset} "
            f"[{r_status} · {run['tier']} · {model_tag}]"
        )
        for cp in state.get_checkpoints(int(run["id"])):
            st = str(cp["status"])
            col, glyph = status_glyph.get(st, ("", "○"))
            detail = str(cp.get("detail") or "").strip()
            elapsed = ""
            if st == "active" and cp.get("started_at"):
                elapsed = f" ({_fmt_elapsed(ref - float(cp['started_at']))})"
            elif st in ("done", "failed") and cp.get("started_at") and cp.get("finished_at"):
                elapsed = f" ({_fmt_elapsed(float(cp['finished_at']) - float(cp['started_at']))})"
            suffix = f" · {detail}" if detail else ""
            lines.append(f"  {col}{glyph}{c_reset} {cp['stage']}{elapsed}{suffix}")

    return "\n".join(lines)


def watch_loop(
    state: StateStore,
    *,
    config: RepoConfig | None = None,
    repo: str | None = None,
    interval: float = 2.0,
    once: bool = False,
) -> None:
    """Clear and refresh the ANSI dashboard until Ctrl-C (or single shot if once=True)."""
    is_tty = sys.stdout.isatty()
    try:
        while True:
            frame = render_dashboard(state, config=config, repo=repo, color=is_tty)
            if is_tty and not once:
                sys.stdout.write("\033[2J\033[H")
            sys.stdout.write(frame + "\n")
            sys.stdout.flush()
            if once:
                return
            time.sleep(interval)
    except KeyboardInterrupt:
        return
