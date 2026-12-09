"""0-token deterministic message, GitHub comment, and PR body templates (Z2, M2, D2, O3)."""

from __future__ import annotations

import re
from typing import Any

from hermes_runner.budget import ExecutionPlan
from hermes_runner.github import PROGRESS_MARKER

_PR_SUMMARY_RE = re.compile(
    r"---PR_SUMMARY---\s*\n(.*?)\n---(?:END_)?PR_SUMMARY---",
    re.DOTALL,
)
_DECISION_RE = re.compile(
    r"---DECISION_NEEDED---\s*\n(.*?)\n---(?:END_)?DECISION_NEEDED---",
    re.DOTALL,
)
_OPTION_RE = re.compile(r"^\s*(\d+)\s*[.):]\s*(.+?)\s*$")


def extract_pr_summary(output: str) -> str | None:
    """Extract fenced ---PR_SUMMARY--- block from worker output (M2)."""
    m = _PR_SUMMARY_RE.search(output)
    return m.group(1).strip() if m else None


def extract_decision_needed(output: str) -> tuple[str, list[str]] | None:
    """Extract (question, options) from fenced ---DECISION_NEEDED--- block (D2)."""
    m = _DECISION_RE.search(output)
    if not m:
        return None
    block = m.group(1).strip()
    question_lines: list[str] = []
    options: list[str] = []
    for raw_line in block.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        opt = _OPTION_RE.match(line)
        if opt:
            options.append(opt.group(2).strip())
        elif line.lower().startswith("question:"):
            question_lines.append(line.split(":", 1)[1].strip())
        elif line.lower().rstrip(":") == "options":
            continue
        elif not options:
            question_lines.append(line)
    question = " ".join(q for q in question_lines if q) or "Human decision needed"
    return question, options


_STAGE_LABELS: dict[str, tuple[str, str]] = {
    "claim_and_baseline": ("1/7", "Claimed & baseline"),
    "worktree": ("2/7", "Worktree ready"),
    "hermes_implement": ("3/7", "Implementation"),
    "local_gates": ("4/7", "Test & lint gates"),
    "fresh_review": ("5/7", "Fresh review"),
    "publish_pr": ("6/7", "Open PR"),
    "finalize": ("7/7", "Finalized"),
}
_STATUS_ICONS: dict[str, str] = {
    "done": "✅",
    "active": "🔄",
    "failed": "❌",
    "skipped": "⏭️",
    "pending": "○",
}
_ABS_WORKTREE_RE = re.compile(r"/[^\s]+/\.worktrees/([A-Za-z0-9._-]+)")


def _short_repo(repo: str) -> str:
    return repo.rsplit("/", 1)[-1] if "/" in repo else repo


def _truncate(text: str, limit: int) -> str:
    clean = " ".join(text.split())
    if len(clean) <= limit:
        return clean
    cut = clean[: max(1, limit - 1)].rsplit(" ", 1)[0].rstrip()
    return (cut or clean[: max(1, limit - 1)].rstrip()) + "…"


def _clean_detail(detail: str, limit: int = 300) -> str:
    """Condense multi-line CLI dumps / full paths into 1 clean mobile-friendly line."""
    raw = detail.strip()
    if not raw:
        return ""
    raw = _ABS_WORKTREE_RE.sub(r"\1", raw)
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if len(lines) > 1:
        # Prefer the actual error line over argparse usage banners or tracebacks
        err_lines = [
            ln
            for ln in lines
            if re.search(r"\b(error|failed|exception|denied|timeout|429)\b", ln, re.I)
            and not ln.lower().startswith("usage:")
        ]
        chosen = err_lines[-1] if err_lines else lines[-1]
    else:
        chosen = lines[0]
    return _truncate(chosen, limit)


_PROVIDER_LABELS: dict[str, tuple[str, str]] = {
    "openrouter": ("OpenRouter", "FREE"),
    "copilot": ("GitHub Copilot Pro", "SUB"),
    "openai-codex": ("OpenAI Codex", "PAID"),
    "agy": ("Antigravity", "PAID"),
    "anthropic": ("Claude (Anthropic)", "PAID"),
}


def format_provider_badge(provider: str, model: str, *, is_free: bool | None = None) -> str:
    """Render an unmistakable `[FREE|SUB|PAID · Provider] model` badge for mobile approvals."""
    name, default_cost = _PROVIDER_LABELS.get(provider.lower(), (provider, "PAID"))
    if is_free is True or model.endswith(":free"):
        cost = "FREE"
    elif is_free is False and default_cost == "FREE":
        cost = "PAID"
    else:
        cost = default_cost
    return f"**[{cost} · {name}]** `{model}`"


def format_whatsapp_plan(repo: str, plan: ExecutionPlan) -> str:
    """Format 0-token multi-window 5h combined-pool schedule for mobile approval (B4, Z2)."""
    cap_pct = 100 - plan.safety_reserve_pct
    lines = [
        f"📋 **Plan · {_short_repo(repo)}** ({plan.window_hours}h windows · {cap_pct}% cap)",
    ]
    for win in plan.windows:
        util = " · ".join(
            f"{p} {pct}%" for p, pct in sorted(win.provider_utilization_pct.items()) if pct > 0
        )
        header = f"\n**Window {win.window_index}**" + (f" (`{util}`)" if util else "")
        lines.append(header)
        for item in win.items:
            est_k = max(1, item.estimated_tokens // 1000)
            full_title = " ".join(item.title.split())
            badge = format_provider_badge(item.provider, item.model)
            lines.append(
                f"• `#{item.issue_number}` **{item.tier}** · {badge} (~{est_k}k)\n  {full_title}"
            )
    if plan.unscheduled:
        lines.append(f"\n⚠️ Unscheduled: {', '.join(f'`#{n}`' for n in plan.unscheduled)}")
    lines.append(f"\nReply: `approve {repo}` or `replan {repo} #N <fast|standard|heavy>`")
    return "\n".join(lines)


def format_stage_alert(
    repo: str,
    issue_number: int,
    title: str,
    stage: str,
    status: str,
    detail: str = "",
) -> str:
    icon = _STATUS_ICONS.get(status, "•")
    step, label = _STAGE_LABELS.get(stage, ("•", stage.replace("_", " ").capitalize()))
    status_suffix = "" if status == "done" else f" ({status})"
    header = f"{icon} **{_short_repo(repo)} #{issue_number}** · `[{step}]` {label}{status_suffix}"
    clean_detail = _clean_detail(detail)
    full_title = " ".join(title.split())
    if stage == "claim_and_baseline":
        if "/" in clean_detail:
            prov, mod = clean_detail.split("/", 1)
            sub = f"{format_provider_badge(prov, mod)}\n{full_title}"
        else:
            sub = f"`{clean_detail}`\n{full_title}" if clean_detail else full_title
        return f"{header}\n{sub}"
    if clean_detail:
        return f"{header}\n`{clean_detail}`"
    return header


def format_decision_prompt(
    repo: str,
    issue_number: int,
    title: str,
    question: str,
    options: list[str],
) -> str:
    full_title = " ".join(title.split())
    lines = [
        f"🟡 **{_short_repo(repo)} #{issue_number}** · Decision needed",
        f"_{full_title}_",
        f"**Q:** {question}",
    ]
    for idx, opt in enumerate(options, start=1):
        lines.append(f"**{idx}.** {opt}")
    lines.append(f"\nReply `#{issue_number} <n>` here or `/decide <n>` on GitHub.")
    return "\n".join(lines)


def format_pr_opened(repo: str, issue_number: int, title: str, pr_url: str) -> str:
    full_title = " ".join(title.split())
    head = f"🚀 **{_short_repo(repo)} #{issue_number}** · PR ready for review"
    return f"{head}\n{full_title}\n{pr_url}"


def format_needs_human(repo: str, issue_number: int, title: str, reason: str) -> str:
    full_title = " ".join(title.split())
    clean_reason = _clean_detail(reason, limit=300)
    return (
        f"🚨 **{_short_repo(repo)} #{issue_number}** · Needs human\n"
        f"{full_title}\n"
        f"> `{clean_reason}`"
    )


def format_github_progress_comment(
    issue_number: int,
    title: str,
    checkpoints: list[dict[str, Any]],
    run_meta: dict[str, Any],
) -> str:
    """Format single edited GitHub live checkpoint checklist comment (O3, Z2)."""
    icons = {
        "done": "[x]",
        "active": "[-]",
        "pending": "[ ]",
        "failed": "[!]",
        "skipped": "[~]",
    }
    tier = run_meta.get("tier", "standard")
    provider = run_meta.get("provider", "")
    model = run_meta.get("model", "")
    status = run_meta.get("status", "running")
    model_str = f"{provider}/{model}" if provider else "pending"

    lines = [
        PROGRESS_MARKER,
        f"### hermes-runner Progress — #{issue_number}: {title}",
        f"- **Status:** `{status}` · **Tier:** `{tier}` · **Model:** `{model_str}`",
        "",
    ]
    for cp in checkpoints:
        mark = icons.get(str(cp.get("status", "pending")), "[ ]")
        stage = cp.get("stage", "")
        detail = str(cp.get("detail", "")).strip()
        tail = f" — {detail}" if detail else ""
        lines.append(f"- {mark} `{stage}`{tail}")
    if run_meta.get("pr_url"):
        lines.append(f"\n**PR:** {run_meta['pr_url']}")
    if run_meta.get("error"):
        lines.append(f"\n**Error:** {run_meta['error']}")
    return "\n".join(lines)


def format_pr_body(
    issue_number: int,
    pr_summary: str | None,
    gate_summary: str,
    review_verdict: str,
    model_info: str,
) -> str:
    """Assemble final PR body at 0 tokens from worker ---PR_SUMMARY--- + metadata (M2, Z2)."""
    summary_block = (
        pr_summary.strip()
        if pr_summary and pr_summary.strip()
        else f"Automated implementation for issue #{issue_number}."
    )
    return (
        f"{summary_block}\n\n"
        "---\n"
        f"- **Gates:** {gate_summary}\n"
        f"- **Review:** {review_verdict}\n"
        f"- **Model:** `{model_info}`\n\n"
        f"Closes #{issue_number}\n"
    )
