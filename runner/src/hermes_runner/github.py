"""0-token GitHub CLI (`gh`) wrapper with shell=False and secret scrubbing (T2, X1-X4, O3, D3)."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PROGRESS_MARKER = "<!-- hermes-runner:progress -->"

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{16,}\b"), "[REDACTED]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "[REDACTED]"),
    (re.compile(r"\bsk-(?:ant-|or-v1-|proj-)?[A-Za-z0-9_-]{16,}\b"), "[REDACTED]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED]"),
    (re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/-]{16,}=*"), r"\1[REDACTED]"),
    (
        re.compile(r"(?i)\b([A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|API_KEY)\s*[=:]\s*)[^\s\"']+"),
        r"\1[REDACTED]",
    ),
)

_DECIDE_RE = re.compile(r"^\s*/decide\s+(.+?)\s*$", re.MULTILINE | re.IGNORECASE)


def scrub_secrets(text: str) -> str:
    """Redact common API tokens and credentials before posting to GitHub (X4)."""
    result = text
    for pattern, repl in _SECRET_PATTERNS:
        result = pattern.sub(repl, result)
    return result


@dataclass(frozen=True)
class Issue:
    number: int
    title: str
    body: str
    labels: list[str] = field(default_factory=list)
    author: str = ""
    state: str = "OPEN"
    url: str = ""


class GitHubError(Exception):
    """Raised when a gh CLI invocation fails."""


class GitHubClient:
    """Thin 0-token wrapper around `gh` using shell=False (X3)."""

    def __init__(
        self,
        repo: str,
        *,
        cwd: Path | None = None,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    ) -> None:
        self.repo = repo
        self.cwd = cwd
        self._runner = runner

    def _run(self, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
        res = self._runner(
            ["gh", *args],
            cwd=self.cwd,
            shell=False,
            capture_output=True,
            text=True,
            check=False,
        )
        if check and res.returncode != 0:
            raise GitHubError(f"gh {' '.join(args)} failed: {res.stderr.strip() or res.stdout}")
        return res

    def repo_owner(self) -> str:
        return self.repo.split("/", 1)[0] if "/" in self.repo else ""

    def list_issues(
        self,
        *,
        label: str | None = "ready-for-agent",
        state: str = "open",
        limit: int = 50,
    ) -> list[Issue]:
        cmd = [
            "issue",
            "list",
            "--repo",
            self.repo,
            "--state",
            state,
            "--limit",
            str(limit),
            "--json",
            "number,title,body,labels,author,state,url",
        ]
        if label:
            cmd.extend(["--label", label])
        res = self._run(cmd)
        raw = json.loads(res.stdout or "[]")
        return [self._parse_issue(item) for item in raw]

    def get_issue(self, number: int) -> Issue:
        res = self._run(
            [
                "issue",
                "view",
                str(number),
                "--repo",
                self.repo,
                "--json",
                "number,title,body,labels,author,state,url",
            ]
        )
        return self._parse_issue(json.loads(res.stdout))

    def get_issue_state(self, number: int) -> str:
        res = self._run(
            ["issue", "view", str(number), "--repo", self.repo, "--json", "state"],
            check=False,
        )
        if res.returncode != 0:
            return "OPEN"
        data = json.loads(res.stdout or "{}")
        return str(data.get("state", "OPEN")).upper()

    def is_trusted_issue(self, issue: Issue, allowed_authors: Sequence[str] = ()) -> bool:
        """Verify issue author or `ready-for-agent` labeler is repo owner or allowlisted (X1)."""
        trusted = {a.lower() for a in allowed_authors if a}
        owner = self.repo_owner().lower()
        if owner:
            trusted.add(owner)
        if issue.author and issue.author.lower() in trusted:
            return True
        if not self.repo or "/" not in self.repo:
            return False
        res = self._run(
            ["api", f"repos/{self.repo}/issues/{issue.number}/events"],
            check=False,
        )
        if res.returncode != 0:
            return False
        try:
            events = json.loads(res.stdout or "[]")
        except json.JSONDecodeError:
            return False
        for ev in reversed(events):
            if (
                isinstance(ev, dict)
                and ev.get("event") == "labeled"
                and (ev.get("label") or {}).get("name") == "ready-for-agent"
            ):
                actor = str((ev.get("actor") or {}).get("login", "")).lower()
                return actor in trusted
        return False

    def has_existing_pr(self, head_branch: str) -> str | None:
        """Return URL if an open/draft PR already exists for head_branch (S6)."""
        res = self._run(
            [
                "pr",
                "list",
                "--repo",
                self.repo,
                "--head",
                head_branch,
                "--state",
                "open",
                "--json",
                "url,state",
            ],
            check=False,
        )
        if res.returncode != 0:
            return None
        try:
            prs = json.loads(res.stdout or "[]")
        except json.JSONDecodeError:
            return None
        for pr in prs:
            if isinstance(pr, dict) and pr.get("url"):
                return str(pr["url"])
        return None

    def is_pr_merged(self, head_branch: str) -> bool:
        res = self._run(
            [
                "pr",
                "list",
                "--repo",
                self.repo,
                "--head",
                head_branch,
                "--state",
                "merged",
                "--json",
                "url,state",
            ],
            check=False,
        )
        if res.returncode != 0:
            return False
        try:
            prs = json.loads(res.stdout or "[]")
        except json.JSONDecodeError:
            return False
        return bool(prs)

    def swap_labels(
        self,
        issue_number: int,
        *,
        add: Sequence[str] = (),
        remove: Sequence[str] = (),
    ) -> None:
        if not add and not remove:
            return
        cmd = ["issue", "edit", str(issue_number), "--repo", self.repo]
        for lbl in add:
            cmd.extend(["--add-label", lbl])
        for lbl in remove:
            cmd.extend(["--remove-label", lbl])
        self._run(cmd, check=False)

    def create_pr(self, *, head: str, base: str, title: str, body: str, draft: bool) -> str:
        safe_body = scrub_secrets(body)
        res = self._run(
            [
                "pr",
                "create",
                "--repo",
                self.repo,
                *(["--draft"] if draft else []),
                "--head",
                head,
                "--base",
                base,
                "--title",
                title,
                "--body",
                safe_body,
            ]
        )
        return res.stdout.strip()

    def post_comment(self, issue_number: int, body: str) -> int | None:
        safe_body = scrub_secrets(body)
        res = self._run(
            [
                "api",
                "-X",
                "POST",
                f"repos/{self.repo}/issues/{issue_number}/comments",
                "-f",
                f"body={safe_body}",
            ],
            check=False,
        )
        if res.returncode != 0:
            return None
        try:
            data = json.loads(res.stdout or "{}")
            return int(data["id"]) if "id" in data else None
        except (json.JSONDecodeError, ValueError, TypeError):
            return None

    def upsert_progress_comment(
        self,
        issue_number: int,
        body: str,
        *,
        comment_id: int | None = None,
    ) -> int | None:
        """Maintain a single edited progress checklist comment on the issue (O3)."""
        tagged = body if PROGRESS_MARKER in body else f"{PROGRESS_MARKER}\n{body}"
        safe_body = scrub_secrets(tagged)
        target_id = comment_id
        if target_id is None:
            for comment in self.list_comments(issue_number):
                if PROGRESS_MARKER in str(comment.get("body", "")):
                    target_id = int(comment["id"])
                    break
        if target_id is not None:
            res = self._run(
                [
                    "api",
                    "-X",
                    "PATCH",
                    f"repos/{self.repo}/issues/comments/{target_id}",
                    "-f",
                    f"body={safe_body}",
                ],
                check=False,
            )
            if res.returncode == 0:
                return target_id
        return self.post_comment(issue_number, safe_body)

    def list_comments(self, issue_number: int) -> list[dict[str, Any]]:
        res = self._run(
            ["api", f"repos/{self.repo}/issues/{issue_number}/comments"],
            check=False,
        )
        if res.returncode != 0:
            return []
        try:
            data = json.loads(res.stdout or "[]")
            return [c for c in data if isinstance(c, dict)]
        except json.JSONDecodeError:
            return []

    def find_decide_comment(
        self,
        issue_number: int,
        *,
        trusted_users: set[str],
    ) -> tuple[str, str] | None:
        """Find latest `/decide <choice>` comment from a trusted user (D3, X1)."""
        trusted_lower = {u.lower() for u in trusted_users if u}
        for comment in reversed(self.list_comments(issue_number)):
            author = str((comment.get("user") or {}).get("login", ""))
            if author.lower() not in trusted_lower:
                continue
            m = _DECIDE_RE.search(str(comment.get("body", "")))
            if m:
                return m.group(1).strip(), author
        return None

    @staticmethod
    def _parse_issue(item: dict[str, Any]) -> Issue:
        raw_labels = item.get("labels") or []
        labels: list[str] = []
        for lbl in raw_labels:
            if isinstance(lbl, dict) and lbl.get("name"):
                labels.append(str(lbl["name"]))
            elif isinstance(lbl, str):
                labels.append(lbl)
        author_raw = item.get("author")
        author = (
            str(author_raw.get("login", ""))
            if isinstance(author_raw, dict)
            else str(author_raw or "")
        )
        return Issue(
            number=int(item["number"]),
            title=str(item.get("title", "")),
            body=str(item.get("body", "") or ""),
            labels=labels,
            author=author,
            state=str(item.get("state", "OPEN")).upper(),
            url=str(item.get("url", "")),
        )
