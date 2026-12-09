"""Tier-scaled M2M JSON code reviewer with S3 diff guards and T7 filtering (T3, T7, S3, M1, W3)."""

from __future__ import annotations

import contextlib
import json
import subprocess
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from hermes_runner.adapters.base import RunResult, read_usage_report, usage_counts
from hermes_runner.config import RepoConfig, ReviewEngineSpec
from hermes_runner.github import Issue

DIFF_EXCLUDES: tuple[str, ...] = (":!*.lock", ":!package-lock.json", ":!*.svg", ":!*.png")

_DOCS_CONFIG_EXTS = frozenset(
    {".md", ".txt", ".rst", ".yaml", ".yml", ".toml", ".json", ".ini", ".cfg"}
)
_DOCS_CONFIG_NAMES = frozenset({".gitignore", ".editorconfig", "LICENSE", "CODEOWNERS"})

REVIEW_JSON_SCHEMA: dict[str, object] = {
    "type": "object",
    "required": ["verdict", "findings"],
    "properties": {
        "verdict": {"type": "string", "enum": ["PASS", "FAIL"]},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["sev", "file", "issue", "fix"],
                "properties": {
                    "sev": {"type": "string", "enum": ["block", "nit"]},
                    "file": {"type": "string"},
                    "issue": {"type": "string"},
                    "fix": {"type": "string"},
                },
            },
        },
    },
}

_UNIFIED_RUBRIC = """\
Review the git diff against the issue Acceptance Criteria and AGENTS.md standards.
Check:
1. Spec match: every acceptance criterion met, no missing edge cases or regressions.
2. Standards & tests: public-seam tests present, no shell=True or secret leaks, minimal diff.
3. Blast radius (outside-the-diff): callers, shared state/locking, concurrency, error handling.
Return ONLY valid JSON matching the schema. Use sev="block" for defects, sev="nit" for polish.
Keep issue <= 12 words and fix <= 15 words. Set verdict="FAIL" iff at least one sev="block" exists.
"""

_BLAST_RADIUS_RUBRIC = """\
Perform a focused security, concurrency, and outside-the-diff blast-radius review.
Check: broken callers, locking/race conditions, auth/injection/secret leaks, data loss, bloat.
Return ONLY valid JSON matching the schema. Use sev="block" for concrete defects;
keep issue <= 12 words, fix <= 15 words.
"""


@dataclass(frozen=True)
class Finding:
    sev: str
    file: str
    issue: str
    fix: str


@dataclass(frozen=True)
class ReviewResult:
    verdict: str  # PASS | FAIL | ESCALATE
    findings: list[Finding] = field(default_factory=list)
    skipped_reason: str | None = None
    escalate_reason: str | None = None
    engine_used: str = ""
    raw_output: str = ""
    usage: list[RunResult] = field(default_factory=list)

    @property
    def blocking_findings(self) -> list[Finding]:
        return [f for f in self.findings if f.sev == "block"]


def is_docs_or_config_only(changed_files: list[str]) -> bool:
    """Return True iff every changed file is docs/config (skips fast-tier LLM review W3)."""
    if not changed_files:
        return False
    for path_str in changed_files:
        p = Path(path_str)
        if p.name in _DOCS_CONFIG_NAMES:
            continue
        if p.suffix.lower() in _DOCS_CONFIG_EXTS:
            continue
        return False
    return True


def check_diff_guard(
    worktree: Path,
    base_ref: str,
    risk_tier: str,
    *,
    max_files: int = 25,
    max_lines: int = 1500,
) -> tuple[bool, str, int, int, list[str]]:
    """Verify non-empty diff and scope guard before spending review tokens (S3).

    Diffs the working tree against `base_ref` (capturing both committed and uncommitted
    worker edits before `publish_pr` commits) plus untracked non-ignored files.
    """
    res = subprocess.run(
        ["git", "diff", "--numstat", base_ref],
        cwd=worktree,
        shell=False,
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        res = subprocess.run(
            ["git", "diff", "--numstat", f"{base_ref}...HEAD"],
            cwd=worktree,
            shell=False,
            capture_output=True,
            text=True,
            check=False,
        )

    files: list[str] = []
    total_lines = 0
    for line in res.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        added, deleted, path = parts[0], parts[1], parts[2]
        files.append(path)
        if added.isdigit():
            total_lines += int(added)
        if deleted.isdigit():
            total_lines += int(deleted)

    # Also account for newly created untracked files not yet staged/committed
    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard"],
        cwd=worktree,
        shell=False,
        capture_output=True,
        text=True,
        check=False,
    )
    seen = set(files)
    for raw_path in untracked.stdout.splitlines():
        rel = raw_path.strip()
        if not rel or rel in seen:
            continue
        files.append(rel)
        seen.add(rel)
        full = worktree / rel
        if not full.is_symlink() and full.is_file():
            with contextlib.suppress(OSError), full.open("rb") as stream:
                last = b""
                while chunk := stream.read(65536):
                    total_lines += chunk.count(b"\n")
                    last = chunk[-1:]
                    if risk_tier != "high-risk" and total_lines > max_lines:
                        break
                if last and last != b"\n":
                    total_lines += 1

    if not files:
        return False, "empty_diff", 0, 0, []
    if risk_tier != "high-risk" and (len(files) > max_files or total_lines > max_lines):
        return False, "oversized_diff", len(files), total_lines, files
    return True, "ok", len(files), total_lines, files


def get_filtered_diff(worktree: Path, base_ref: str, *, max_chars: int = 60_000) -> str:
    """Compute diff excluding lockfiles and generated assets with --stat fallback (T7)."""
    res = subprocess.run(
        ["git", "diff", base_ref, "--", ".", *DIFF_EXCLUDES],
        cwd=worktree,
        shell=False,
        capture_output=True,
        text=True,
        check=False,
    )
    diff = res.stdout
    # Include untracked non-ignored files (filtered against DIFF_EXCLUDES extensions)
    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard"],
        cwd=worktree,
        shell=False,
        capture_output=True,
        text=True,
        check=False,
    )
    extra_chunks: list[str] = []
    for raw_path in untracked.stdout.splitlines():
        rel = raw_path.strip()
        if not rel or rel.endswith((".lock", ".svg", ".png")) or rel == "package-lock.json":
            continue
        full = worktree / rel
        if full.is_file() and full.stat().st_size <= 50_000:
            with contextlib.suppress(OSError):
                content = full.read_text(encoding="utf-8", errors="replace")
                extra_chunks.append(f"--- /dev/null\n+++ b/{rel}\n{content}")
    if extra_chunks:
        diff = (diff.rstrip("\n") + "\n\n" + "\n\n".join(extra_chunks)).lstrip("\n")

    if len(diff) <= max_chars:
        return diff
    stat = subprocess.run(
        ["git", "diff", "--stat", base_ref, "--", ".", *DIFF_EXCLUDES],
        cwd=worktree,
        shell=False,
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    return f"{stat}\n\n[diff truncated to {max_chars} chars]\n{diff[:max_chars]}"


def format_blocking_findings(findings: list[Finding]) -> str:
    """Drop nits and emit compact M2M `file:line | issue -> fix` lines for --resume (M1)."""
    lines = [f"{f.file} | {f.issue} -> {f.fix}" for f in findings if f.sev == "block"]
    return "\n".join(lines)


def _stream_result_text(stdout: str) -> str:
    """Return the final `result` event text of a hermes stream-json run (else stdout as-is)."""
    text = stdout
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "result":
            text = str(event.get("text") or event.get("result") or "")
    return text


def _parse_review_json(raw: str) -> tuple[str, list[Finding]]:
    text = raw.strip()
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end < start:
        raise ValueError("missing review JSON")
    data = json.loads(text[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("review must be an object")
    # Unwrap outer envelope if an engine wraps JSON inside {"response": "..."} or {"result": "..."}
    if "verdict" not in data:
        inner = data.get("response") or data.get("result")
        if isinstance(inner, str):
            return _parse_review_json(inner)
        if isinstance(inner, dict):
            data = inner
    verdict = data.get("verdict")
    items = data.get("findings")
    if verdict not in ("PASS", "FAIL") or not isinstance(items, list):
        raise ValueError("review must contain a PASS/FAIL verdict and a findings list")
    findings: list[Finding] = []
    for item in items:
        if (
            not isinstance(item, dict)
            or item.get("sev") not in ("block", "nit")
            or not all(isinstance(item.get(key), str) for key in ("file", "issue", "fix"))
        ):
            raise ValueError("invalid review finding")
        findings.append(Finding(item["sev"], item["file"], item["issue"], item["fix"]))
    if any(f.sev == "block" for f in findings):
        verdict = "FAIL"
    return verdict, findings


class Reviewer:
    """Executes fresh, tier-scaled M2M JSON reviews with engine fallback (T3, P2, M1, W3)."""

    def __init__(
        self,
        config: RepoConfig,
        *,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    ) -> None:
        self.config = config
        self._runner = runner

    def _build_prompt(self, rubric: str, issue: Issue, diff: str) -> str:
        schema = json.dumps(REVIEW_JSON_SCHEMA, separators=(",", ":"))
        return (
            f"{rubric}\n"
            "The runner's tests, lint and format gates already passed on this diff: do not "
            "report test or lint failures; judge behavior by reading the code.\n"
            f"JSON schema (reply with one object, no prose, no tools):\n{schema}\n"
            f"## Issue #{issue.number}: {issue.title}\n"
            f"{issue.body}\n\n"
            f"## Filtered Git Diff\n```diff\n{diff}\n```\n"
        )

    def _invoke_engine(
        self,
        spec: ReviewEngineSpec,
        prompt: str,
        worktree: Path,
        effort: str,
        usage_file: Path,
        timeout: float,
    ) -> tuple[bool, str, RunResult | None]:
        schema_str = json.dumps(REVIEW_JSON_SCHEMA, separators=(",", ":"))
        rev_cfg = self.config.models.review
        engine = spec.engine.lower()

        stdin_prompt: str | None = prompt
        if engine == "agy":
            cmd = ["agy"]
            if rev_cfg.disable_slash_commands:
                cmd.append("--disable-slash-commands")
            cmd.extend(
                [
                    "--effort",
                    effort,
                    "--output-format",
                    "json",
                    "--json-schema",
                    schema_str,
                    "-p",
                    prompt,
                ]
            )
            stdin_prompt = None
        elif engine == "hermes":
            cmd = [
                "hermes",
                "-p",
                self.config.worker.profile,
                "--usage-file",
                str(usage_file),
                "chat",
                "--oneshot",
                "--query-file",
                "-",
                "--in",
                str(worktree),
                "--max-turns",
                "1",
                # Default stdout is a TUI transcript that echoes the brace-filled query.
                "--format",
                "stream-json",
            ]
            if spec.provider:
                cmd.extend(["--provider", spec.provider])
            if spec.model and spec.model != "auto":
                cmd.extend(["--model", spec.model])
            if spec.reasoning or effort:
                cmd.extend(["--reasoning", spec.reasoning or effort])
        elif engine == "claude":
            cmd = ["claude", "-p", "--output-format", "json", "--max-turns", "1"]
        elif engine == "codex":
            cmd = ["codex", "exec", "--cd", str(worktree)]
        else:
            return False, f"Unsupported review engine: {engine}", None

        try:
            res = self._runner(
                cmd,
                cwd=worktree,
                input=stdin_prompt,
                shell=False,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            usage = self._engine_usage(spec, usage_file, "")
            return False, str(exc), usage

        usage = self._engine_usage(spec, usage_file, res.stdout)
        if engine == "hermes":
            res = subprocess.CompletedProcess(
                res.args, res.returncode, _stream_result_text(res.stdout), res.stderr
            )
        if res.returncode != 0:
            # A model that tried a tool and hit --max-turns may still have answered in full;
            # keep it only if it is a complete, schema-valid verdict.
            try:
                _parse_review_json(res.stdout)
            except (ValueError, RecursionError):
                return False, res.stderr.strip() or res.stdout.strip(), usage
        return True, res.stdout, usage

    @staticmethod
    def _engine_usage(spec: ReviewEngineSpec, usage_file: Path, output: str) -> RunResult | None:
        report = read_usage_report(usage_file)
        if not report and spec.engine == "agy":
            try:
                envelope = json.loads(output)
            except ValueError:
                return None
            if isinstance(envelope, dict) and isinstance(envelope.get("usage"), dict):
                report = {
                    **envelope["usage"],
                    "model": envelope.get("model"),
                    "turns": envelope.get("num_turns"),
                }
        if not report:
            return None
        uncached, total, calls = usage_counts(report, cache_exclusive=spec.engine == "hermes")
        return RunResult(
            ok=True,
            exit_code=0,
            provider=str(report.get("provider") or spec.provider or spec.engine),
            model=str(report.get("model") or spec.model or ""),
            uncached_tokens=uncached,
            total_tokens=total,
            requests=calls,
        )

    def _run_single_review(
        self, rubric: str, issue: Issue, diff: str, worktree: Path, effort: str
    ) -> ReviewResult:
        prompt = self._build_prompt(rubric, issue, diff)
        failures: list[str] = []
        usage: list[RunResult] = []
        deadline = time.monotonic() + self.config.models.review.timeout_seconds
        with tempfile.TemporaryDirectory(prefix="hermes-review-") as directory:
            usage_file = Path(directory) / "usage.json"
            for spec in self.config.models.review.chain:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    failures.append("review deadline reached")
                    break
                usage_file.unlink(missing_ok=True)
                ok, out, attempt = self._invoke_engine(
                    spec, prompt, worktree, effort, usage_file, remaining
                )
                if attempt is not None:
                    usage.append(attempt)
                if not ok:
                    failures.append(f"{spec.engine} unavailable")
                    continue
                try:
                    verdict, findings = _parse_review_json(out)
                except (ValueError, RecursionError):
                    failures.append(f"{spec.engine} returned invalid review JSON")
                    continue
                return ReviewResult(
                    verdict, findings, engine_used=spec.engine, raw_output=out, usage=usage
                )
        reason = "; ".join(failures) or "no review engines configured"
        return ReviewResult("ESCALATE", escalate_reason=reason, usage=usage)

    def review(
        self,
        worktree: Path,
        base_ref: str,
        issue: Issue,
        *,
        tier: str = "standard",
        risk_tier: str = "standard-risk",
    ) -> ReviewResult:
        """Run S3 diff guard, fast docs-only skip (W3), and tier-scaled M2M JSON review (T3)."""
        rev_cfg = self.config.models.review
        ok, reason, n_files, n_lines, changed_files = check_diff_guard(
            worktree,
            base_ref,
            risk_tier,
            max_files=rev_cfg.max_diff_files_standard,
            max_lines=rev_cfg.max_diff_lines_standard,
        )
        if not ok:
            return ReviewResult(
                verdict="ESCALATE",
                escalate_reason=f"Diff guard tripped: {reason} ({n_files} files, {n_lines} lines)",
            )

        if tier == "fast" and is_docs_or_config_only(changed_files):
            return ReviewResult(verdict="PASS", skipped_reason="docs_config_only")

        diff = get_filtered_diff(worktree, base_ref)
        tier_config = self.config.models.tiers.get(tier)
        effort = tier_config.review_effort if tier_config else ("low" if tier == "fast" else "high")
        dual = tier == "heavy" or risk_tier == "high-risk"

        if not dual:
            return self._run_single_review(_UNIFIED_RUBRIC, issue, diff, worktree, effort)

        # High-risk / heavy: 2 parallel review calls (T3)
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(
                self._run_single_review, _UNIFIED_RUBRIC, issue, diff, worktree, effort
            )
            f2 = pool.submit(
                self._run_single_review, _BLAST_RADIUS_RUBRIC, issue, diff, worktree, effort
            )
            first, second = f1.result(), f2.result()

        merged = first.findings + second.findings
        usage = first.usage + second.usage
        if first.escalate_reason or second.escalate_reason:
            failures = [x for x in (first.escalate_reason, second.escalate_reason) if x]
            return ReviewResult(
                verdict="ESCALATE",
                findings=merged,
                escalate_reason=f"Required review unavailable: {'; '.join(failures)}",
                usage=usage,
            )
        final_verdict = "FAIL" if "FAIL" in (first.verdict, second.verdict) else "PASS"
        return ReviewResult(
            verdict=final_verdict,
            findings=merged,
            engine_used=f"{first.engine_used}+{second.engine_used}",
            raw_output=f"{first.raw_output}\n{second.raw_output}",
            usage=usage,
        )
