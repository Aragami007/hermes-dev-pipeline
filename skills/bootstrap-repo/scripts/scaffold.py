#!/usr/bin/env python3
"""Zero-token repository scaffolder for /bootstrap-repo (Z1, H1-H6, P1-P3)."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = SCRIPT_DIR.parent / "templates"

if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from render_arch import (  # noqa: E402
    build_editorial_digest,
    parse_modules,
    render_mermaid,
    render_svg,
)

GITHUB_LABELS: list[tuple[str, str, str]] = [
    (
        "ready-for-agent",
        "0e8a16",
        "Atomic vertical slice ready for hermes-runner (never on parent specs)",
    ),
    ("in-progress", "fbca04", "Claimed by an active worker"),
    ("standard-risk", "1d76db", "Default vertical slice (1 unified review call)"),
    (
        "high-risk",
        "b60205",
        "Auth/security, migrations, concurrency, destructive actions, or wide refactors",
    ),
    (
        "awaiting-human",
        "5319e7",
        "Paused cleanly on ---DECISION_NEEDED--- (0 tokens while waiting)",
    ),
    ("needs-human", "d93f0b", "Failed, escalated, or crashed run needing manual inspection"),
    ("blocked", "cfd3d7", "Blocked by an open Blocked by: #N dependency"),
]


def _default_config_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "hermes-runner"


def _slugify_repo(name: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", name).strip("-").lower()
    return slug or "repo"


def _format_module_map(module_map: str | list[str | dict[str, str]]) -> str:
    if isinstance(module_map, str):
        return module_map.strip()
    lines: list[str] = []
    for item in module_map:
        if isinstance(item, dict):
            path = str(item.get("path") or item.get("name") or "").strip()
            desc = str(item.get("description") or "").strip()
            lines.append(f"- `{path}` — {desc}" if desc else f"- `{path}`")
        else:
            text = str(item).strip()
            if text and not text.startswith(("-", "*")):
                text = f"- {text}"
            if text:
                lines.append(text)
    return "\n".join(lines) if lines else "- `src/` — Core application"


def _normalize_gates(gates: dict[str, Any]) -> dict[str, Any]:
    auto_fix_raw = gates.get("auto_fix", [])
    if isinstance(auto_fix_raw, str):
        auto_fix = [auto_fix_raw] if auto_fix_raw.strip() else []
    else:
        auto_fix = [str(cmd).strip() for cmd in auto_fix_raw if str(cmd).strip()]
    return {
        "auto_fix": auto_fix,
        "test": str(gates.get("test") or "uv run pytest").strip(),
        "lint": str(gates.get("lint") or "uv run ruff check .").strip(),
        "format_check": str(gates.get("format_check") or "uv run ruff format --check .").strip(),
    }


def _render_template(template_name: str, variables: dict[str, str]) -> str:
    content = (TEMPLATES_DIR / template_name).read_text(encoding="utf-8")
    for key, value in variables.items():
        content = content.replace(f"{{{{{key}}}}}", value)
    return content


def _run_cmd(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        shell=False,
        check=True,
        capture_output=True,
        text=True,
    )


def _init_git(target: Path, default_branch: str) -> None:
    if (target / ".git").exists():
        return
    _run_cmd(["git", "init", "-b", default_branch], cwd=target)


def _setup_github(
    target: Path, repo_slug: str, visibility: str, default_branch: str = "main"
) -> None:
    _run_cmd(["git", "add", "-A"], cwd=target)
    status = _run_cmd(["git", "status", "--porcelain"], cwd=target).stdout.strip()
    if status:
        _run_cmd(["git", "commit", "-m", "chore: bootstrap repository"], cwd=target)

    remotes = _run_cmd(["git", "remote"], cwd=target).stdout.split()
    if "origin" not in remotes:
        _run_cmd(
            [
                "gh",
                "repo",
                "create",
                repo_slug,
                f"--{visibility}",
                "--source",
                ".",
                "--remote",
                "origin",
            ],
            cwd=target,
        )
    _run_cmd(["git", "push", "-u", "origin", default_branch], cwd=target)
    for name, color, desc in GITHUB_LABELS:
        _run_cmd(
            [
                "gh",
                "label",
                "create",
                name,
                "--color",
                color,
                "--description",
                desc,
                "--force",
                "--repo",
                repo_slug,
            ],
            cwd=target,
        )


def register_repo(
    config_dir: Path,
    repo_path: Path,
    repo_slug: str,
    approval_mode: str = "whatsapp-plan",
) -> Path:
    """Idempotently register the bootstrapped repo in repos.yaml."""
    import yaml

    config_dir.mkdir(parents=True, exist_ok=True)
    repos_file = config_dir / "repos.yaml"
    if repos_file.exists():
        data = yaml.safe_load(repos_file.read_text(encoding="utf-8")) or {}
    else:
        data = {}

    if not isinstance(data, dict):
        data = {}
    data.setdefault("max_workers", 2)
    repos = data.setdefault("repos", [])
    if not isinstance(repos, list):
        repos = []
        data["repos"] = repos

    resolved_str = str(repo_path.resolve())
    updated = False
    for entry in repos:
        if isinstance(entry, dict) and str(entry.get("path")) == resolved_str:
            entry["name"] = repo_slug
            entry.pop("repo", None)
            entry["approval_mode"] = approval_mode
            updated = True
            break
    if not updated:
        repos.append(
            {
                "path": resolved_str,
                "name": repo_slug,
                "approval_mode": approval_mode,
            }
        )

    repos_file.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return repos_file


def _uv_bootstrap_files(target: Path, name: str, gates: dict[str, Any]) -> dict[Path, str]:
    """Minimal uv project so a fresh `main` passes its own gates (never touches existing code)."""
    commands = [*gates["auto_fix"], gates["test"], gates["lint"], gates["format_check"]]
    if (target / "pyproject.toml").exists() or not any("uv run" in c for c in commands):
        return {}
    tools = [t for t in ("pytest", "ruff") if any(f"uv run {t}" in c for c in commands)]
    deps = ", ".join(f'"{t}"' for t in tools)
    files = {
        target / "pyproject.toml": (
            f'[project]\nname = "{_slugify_repo(name)}"\nversion = "0.1.0"\n'
            f'requires-python = ">=3.12"\ndependencies = []\n\n'
            f"[dependency-groups]\ndev = [{deps}]\n\n"
            "[tool.uv]\npackage = false\n"
        )
    }
    tests = target / "tests"
    if "pytest" in tools and not any(tests.glob("test_*.py")):
        files[tests / "test_smoke.py"] = (
            '"""Placeholder so `pytest` collects a test; delete once real tests exist."""\n\n\n'
            "def test_toolchain_runs() -> None:\n    assert True\n"
        )
    return files


def scaffold_repo(
    payload: dict[str, Any],
    target: Path,
    *,
    project_name: str | None = None,
    repo_slug: str | None = None,
    default_branch: str = "main",
    with_claude_pointer: bool = False,
    no_github: bool = False,
    visibility: str = "private",
    editorial_diagram: bool = False,
    no_register: bool = False,
    config_dir: Path | None = None,
) -> dict[str, Any]:
    """Render all templates, diagram, git/GitHub setup, and repos.yaml registration."""
    for field in ("purpose", "module_map", "gates"):
        if field not in payload or not payload[field]:
            raise ValueError(f"Missing required input field: {field}")

    target = target.resolve()
    target.mkdir(parents=True, exist_ok=True)

    resolved_name = str(project_name or payload.get("project_name") or target.name).strip()
    resolved_slug = str(
        repo_slug or payload.get("repo_slug") or f"local/{_slugify_repo(resolved_name)}"
    ).strip()
    resolved_branch = str(payload.get("default_branch") or default_branch).strip()

    purpose = str(payload["purpose"]).strip()
    module_map_md = _format_module_map(payload["module_map"])
    gates = _normalize_gates(payload["gates"])
    nodes = parse_modules(payload["module_map"])
    today = dt.date.today().isoformat()

    gate_auto_fix_inline = " && ".join(gates["auto_fix"]) if gates["auto_fix"] else "none"
    if gates["auto_fix"]:
        gate_auto_fix_yaml = "\n".join(f'    - "{cmd}"' for cmd in gates["auto_fix"])
    else:
        gate_auto_fix_yaml = "    []"

    editorial_digest: str | None = None
    if editorial_diagram:
        architecture_section = "![Architecture](docs/architecture.svg)"
        editorial_digest = build_editorial_digest(resolved_name, nodes, "docs/architecture.svg")
    else:
        svg_path = target / "docs" / "architecture.svg"
        svg_path.parent.mkdir(parents=True, exist_ok=True)
        svg_path.write_text(render_svg(resolved_name, nodes), encoding="utf-8")
        mermaid_block = render_mermaid(resolved_name, nodes)
        architecture_section = (
            "![Architecture](docs/architecture.svg)\n\n"
            "<details>\n"
            "<summary>Mermaid source</summary>\n\n"
            f"{mermaid_block}\n\n"
            "</details>"
        )

    variables = {
        "project_name": resolved_name,
        "repo_slug": resolved_slug,
        "default_branch": resolved_branch,
        "purpose": purpose,
        "module_map": module_map_md,
        "date": today,
        "gate_auto_fix": gate_auto_fix_inline,
        "gate_auto_fix_yaml": gate_auto_fix_yaml,
        "gate_test": gates["test"],
        "gate_lint": gates["lint"],
        "gate_format_check": gates["format_check"],
        "architecture_section": architecture_section,
    }

    file_map: dict[Path, str] = {
        target / "AGENTS.md": _render_template("AGENTS.md.tmpl", variables),
        target / "STATE.md": _render_template("STATE.md.tmpl", variables),
        target / ".hermes" / "repo.yaml": _render_template("repo.yaml.tmpl", variables),
        target / ".hermes" / "PROMPT.md": _render_template("PROMPT.md.tmpl", variables),
        target / ".github" / "ISSUE_TEMPLATE" / "agent-ticket.md": _render_template(
            "agent-ticket.md.tmpl", variables
        ),
        target / "docs" / "adr" / "0001-architecture.md": _render_template(
            "0001-architecture.md.tmpl", variables
        ),
        target / "README.md": _render_template("README.md.tmpl", variables),
        target / ".gitignore": _render_template("gitignore.tmpl", variables),
    }

    file_map.update(_uv_bootstrap_files(target, resolved_name, gates))

    if with_claude_pointer:
        file_map[target / "CLAUDE.md"] = (
            "See [AGENTS.md](AGENTS.md) for all repository instructions.\n"
        )

    written: list[str] = []
    for dest, content in file_map.items():
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
        written.append(str(dest.relative_to(target)))

    if not editorial_diagram:
        written.append("docs/architecture.svg")

    _init_git(target, resolved_branch)

    if not no_github:
        _setup_github(target, resolved_slug, visibility, resolved_branch)

    registered_at: str | None = None
    if not no_register:
        cfg_dir = config_dir if config_dir is not None else _default_config_dir()
        registered_at = str(register_repo(cfg_dir, target, resolved_slug))

    result: dict[str, Any] = {
        "target": str(target),
        "project_name": resolved_name,
        "repo_slug": resolved_slug,
        "files": sorted(written),
        "registered_at": registered_at,
    }
    if editorial_digest is not None:
        result["editorial_digest"] = editorial_digest
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="0-token scaffolder for /bootstrap-repo.")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--input", help="Path to 3-field JSON file (or '-' for stdin)")
    source.add_argument("--json", dest="json_str", help="Inline 3-field JSON string")
    parser.add_argument("--target", default=".", help="Target repository directory")
    parser.add_argument("--name", dest="project_name", help="Override project name")
    parser.add_argument("--repo", dest="repo_slug", help="GitHub repo slug (owner/name)")
    parser.add_argument("--default-branch", default="main", help="Default git branch")
    parser.add_argument(
        "--with-claude-pointer",
        action="store_true",
        help="Add a 1-line CLAUDE.md pointer to AGENTS.md",
    )
    parser.add_argument(
        "--no-github",
        action="store_true",
        help="Skip gh repo create and gh label setup",
    )
    parser.add_argument(
        "--visibility",
        choices=["private", "public"],
        default="private",
        help="GitHub repo visibility when creating via gh",
    )
    parser.add_argument(
        "--editorial-diagram",
        action="store_true",
        help="Skip fallback SVG and emit an M3 graph digest for diagram-design",
    )
    parser.add_argument(
        "--no-register",
        action="store_true",
        help="Skip registering in hermes-runner repos.yaml",
    )
    parser.add_argument(
        "--config-dir",
        help="Override XDG config dir for hermes-runner repos.yaml",
    )
    args = parser.parse_args(argv)

    if args.json_str is not None:
        raw = args.json_str
    elif args.input == "-":
        raw = sys.stdin.read()
    else:
        raw = Path(args.input).read_text(encoding="utf-8")

    payload = json.loads(raw)
    result = scaffold_repo(
        payload,
        Path(args.target),
        project_name=args.project_name,
        repo_slug=args.repo_slug,
        default_branch=args.default_branch,
        with_claude_pointer=args.with_claude_pointer,
        no_github=args.no_github,
        visibility=args.visibility,
        editorial_diagram=args.editorial_diagram,
        no_register=args.no_register,
        config_dir=Path(args.config_dir) if args.config_dir else None,
    )
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
