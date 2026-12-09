"""Isolated git worktree lifecycle and pre-push branch/secret guards (T2, X3, X4, Z5)."""

from __future__ import annotations

import fnmatch
import re
import subprocess
from collections.abc import Sequence
from pathlib import Path

from hermes_runner.state_sync import sync_state_md

BRANCH_RE = re.compile(r"^issue-\d+$")
DEFAULT_SECRET_GLOBS: tuple[str, ...] = (".env", ".env.*", "*.pem", "*.key", "id_rsa*")


class WorktreeError(Exception):
    """Raised when a git worktree operation fails."""


class SecurityGuardError(WorktreeError):
    """Raised when pre-push branch or secret file guards fail (X4)."""


class WorktreeManager:
    """Manages `.worktrees/issue-<N>` branches safely with shell=False (X3, X4)."""

    def __init__(
        self,
        repo_path: Path,
        *,
        default_branch: str = "main",
        blocked_secret_globs: Sequence[str] | None = None,
    ) -> None:
        self.repo_path = repo_path
        self.default_branch = default_branch
        self.blocked_secret_globs = tuple(blocked_secret_globs or DEFAULT_SECRET_GLOBS)

    def worktree_path(self, issue_number: int) -> Path:
        return self.repo_path / ".worktrees" / f"issue-{issue_number}"

    def branch_name(self, issue_number: int) -> str:
        return f"issue-{issue_number}"

    def _git(
        self, args: list[str], *, cwd: Path | None = None, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        res = subprocess.run(
            ["git", *args],
            cwd=cwd or self.repo_path,
            shell=False,
            capture_output=True,
            text=True,
            check=False,
        )
        if check and res.returncode != 0:
            raise WorktreeError(f"git {' '.join(args)} failed: {res.stderr.strip() or res.stdout}")
        return res

    def fetch_origin(self) -> None:
        self._git(["fetch", "origin", self.default_branch], check=False)

    def origin_head_sha(self) -> str:
        res = self._git(["rev-parse", f"origin/{self.default_branch}"], check=False)
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
        return self._git(["rev-parse", "HEAD"]).stdout.strip()

    def base_ref(self) -> str:
        res = self._git(
            ["rev-parse", "--verify", f"origin/{self.default_branch}"],
            check=False,
        )
        return f"origin/{self.default_branch}" if res.returncode == 0 else "HEAD"

    def create_or_reset(self, issue_number: int) -> Path:
        """Create or reset `.worktrees/issue-<N>` on branch `issue-<N>` from origin/<default>."""
        self.fetch_origin()
        wt = self.worktree_path(issue_number)
        branch = self.branch_name(issue_number)
        base = self.base_ref()

        if wt.exists():
            self._git(["worktree", "remove", "--force", str(wt)], check=False)
        wt.parent.mkdir(parents=True, exist_ok=True)
        self._git(["worktree", "prune"], check=False)
        self._git(["worktree", "add", "-B", branch, str(wt), base])
        return wt

    @staticmethod
    def resume_ref(issue_number: int) -> str:
        return f"refs/tags/hermes/resume/issue-{issue_number}"

    def apply_resume_point(self, issue_number: int, wt_path: Path) -> str | None:
        """Re-apply a saved earlier run's changes onto the fresh worktree (0 tokens).

        Cherry-picks only the saved commit's diff, so anything merged to main since is kept.
        Returns the short sha applied, or None when there is no resume point or it conflicts
        (the worktree is then left clean and the run starts fresh).
        """
        ref = self.resume_ref(issue_number)
        if self._git(["rev-parse", "--verify", "--quiet", ref], check=False).returncode != 0:
            return None
        picked = self._git(["cherry-pick", "--no-commit", ref], cwd=wt_path, check=False)
        if picked.returncode != 0:
            self._git(["cherry-pick", "--abort"], cwd=wt_path, check=False)
            self._git(["reset", "--hard", "-q", "HEAD"], cwd=wt_path, check=False)
            self._git(["clean", "-fdq"], cwd=wt_path, check=False)
            return None
        # Left staged on purpose: `git diff <base>` (handoff, diff guard) then shows new files too.
        return self._git(["rev-parse", "--short", ref], check=False).stdout.strip() or ref

    def validate_pre_push(self, wt_path: Path, branch: str) -> list[str]:
        """Assert branch matches `^issue-\\d+$` and no secret files exist in worktree (X4)."""
        violations: list[str] = []
        if not BRANCH_RE.match(branch):
            violations.append(f"Unsafe target branch '{branch}'; must match ^issue-\\d+$")

        res = self._git(
            ["status", "--porcelain", "--untracked-files=all"],
            cwd=wt_path,
            check=False,
        )
        candidates: set[str] = set()
        for line in res.stdout.splitlines():
            if len(line) >= 4:
                path_str = line[3:].strip().strip('"')
                if " -> " in path_str:
                    path_str = path_str.split(" -> ", 1)[1]
                candidates.add(path_str)

        tracked = self._git(["ls-files"], cwd=wt_path, check=False)
        for line in tracked.stdout.splitlines():
            if line.strip():
                candidates.add(line.strip())

        for rel in sorted(candidates):
            name = Path(rel).name
            if any(
                fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(rel, pat)
                for pat in self.blocked_secret_globs
            ):
                violations.append(f"Blocked secret file in worktree: {rel}")

        return violations

    def commit_if_dirty(self, wt_path: Path, message: str) -> bool:
        """Stage and commit any dirty worktree changes if present (returns True if committed)."""
        status = self._git(["status", "--porcelain"], cwd=wt_path)
        if not status.stdout.strip():
            return False
        self._git(["add", "-A"], cwd=wt_path)
        self._git(["commit", "-m", message], cwd=wt_path)
        return True

    def push(self, wt_path: Path, branch: str) -> None:
        """Run pre-push branch & secret guard (X4), then push `issue-<N>` to origin."""
        violations = self.validate_pre_push(wt_path, branch)
        if violations:
            raise SecurityGuardError("; ".join(violations))
        self._git(["push", "-u", "origin", branch], cwd=wt_path)

    def remove(self, issue_number: int, *, delete_branch: bool = True) -> None:
        wt = self.worktree_path(issue_number)
        branch = self.branch_name(issue_number)
        if wt.exists():
            self._git(["worktree", "remove", "--force", str(wt)], check=False)
        self._git(["worktree", "prune"], check=False)
        if delete_branch:
            self._git(["branch", "-D", branch], check=False)

    def cleanup_merged(
        self,
        issue_number: int,
        *,
        pr_title: str = "",
        pr_number: int | None = None,
        sync_state: bool = True,
    ) -> None:
        """Clean up merged issue worktree & branch and sync STATE.md at 0 tokens (B4, Z5)."""
        self.remove(issue_number, delete_branch=True)
        if sync_state:
            sync_state_md(
                self.repo_path,
                pr_number=pr_number,
                issue_number=issue_number,
                title=pr_title or f"Issue #{issue_number}",
            )
