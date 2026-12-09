"""0-token post-merge STATE.md deterministic sync (T6, Z5)."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path

_RECENT_MERGED_RE = re.compile(r"(?ms)^## (?:Recent Merged PRs|Last Merged)\n.*?(?=^## |\Z)")
_TOP_LEVEL_MODULES_RE = re.compile(r"(?ms)^## Top-Level Modules\n.*?(?=^## |\Z)")
_IGNORED_DIRS = frozenset(
    {
        "__pycache__",
        "node_modules",
        "dist",
        "build",
        "venv",
        "htmlcov",
    }
)
_MAX_RECENT_PRS = 10


def _render_top_level_modules(repo_path: Path) -> str:
    dirs = sorted(
        entry.name
        for entry in repo_path.iterdir()
        if entry.is_dir()
        and not entry.name.startswith(".")
        and entry.name not in _IGNORED_DIRS
        and not entry.name.endswith(".egg-info")
    )
    if not dirs:
        return "## Top-Level Modules\n\n- _No top-level modules yet._\n"
    lines = [f"- `{name}/`" for name in dirs]
    return "## Top-Level Modules\n\n" + "\n".join(lines) + "\n"


def _merge_recent_pr_entries(existing_section: str | None, new_entry: str) -> str:
    entries: list[str] = [new_entry]
    if existing_section:
        for raw_line in existing_section.splitlines()[1:]:
            line = raw_line.strip()
            if not line.startswith("- "):
                continue
            if "_None yet._" in line:
                continue
            if line not in entries:
                entries.append(line)
    entries = entries[:_MAX_RECENT_PRS]
    return "## Recent Merged PRs\n\n" + "\n".join(entries) + "\n"


def sync_state_md(
    repo_path: Path,
    *,
    pr_number: int | None,
    issue_number: int,
    title: str,
    merged_at: str | None = None,
) -> bool:
    """Update STATE.md's `## Recent Merged PRs` and `## Top-Level Modules` at 0 tokens (Z5)."""
    state_path = repo_path / "STATE.md"
    if not state_path.exists():
        return False

    stamp = merged_at or datetime.now(tz=UTC).strftime("%Y-%m-%d")
    pr_part = f"PR #{pr_number} · " if pr_number is not None else ""
    new_entry = f"- {stamp}: {pr_part}Closes #{issue_number} — {title.strip()}"

    text = state_path.read_text(encoding="utf-8")

    # 1. Refresh top-level module tree section (Z5)
    modules_block = _render_top_level_modules(repo_path)
    if _TOP_LEVEL_MODULES_RE.search(text):
        text = _TOP_LEVEL_MODULES_RE.sub(modules_block + "\n", text, count=1)
    elif (recent_match := _RECENT_MERGED_RE.search(text)) is not None:
        pos = recent_match.start()
        prefix = text[:pos].rstrip()
        text = f"{prefix}\n\n{modules_block}\n{text[pos:]}"
    else:
        text = f"{text.rstrip()}\n\n{modules_block}"

    # 2. Update ## Recent Merged PRs (replacing legacy ## Last Merged and - _None yet._)
    recent_match = _RECENT_MERGED_RE.search(text)
    recent_block = _merge_recent_pr_entries(
        recent_match.group(0) if recent_match else None, new_entry
    )
    if recent_match:
        updated = _RECENT_MERGED_RE.sub(recent_block + "\n", text, count=1).rstrip() + "\n"
    else:
        updated = text.rstrip() + "\n\n" + recent_block

    state_path.write_text(updated, encoding="utf-8")
    return True
