---
name: bootstrap-repo
description: Convert a spec or planning thread into a standardized, agent-ready GitHub repository with AGENTS.md, STATE.md, .hermes/ config, issue template, 7 GitHub labels, architecture diagram, and hermes-runner registration at near-zero LLM tokens.
---

# `/bootstrap-repo` — Zero-Token Agent-Ready Repository Scaffolder

Bootstrap any new or existing repository so `hermes-runner`, `/to-tickets`, and 1:1 isolated issue workers can operate on it immediately with zero manual setup.

## Checkpoints (Track via Step List)

1. `spec` — Read `docs/SPEC.md` (or planning notes) and extract 3 fields.
2. `AGENTS/STATE` & `.hermes` — Run `scripts/scaffold.py` to render all templates.
3. `labels/template` — Verify `.github/ISSUE_TEMPLATE/agent-ticket.md` and 7 GitHub labels.
4. `isolated diagram` — Keep 0-token SVG/Mermaid fallback, or delegate `--editorial-diagram`.
5. `verify` — Check rendered files and print next-step instructions.

## Procedure

### 1. Extract 3 Compact Fields (~200 tokens)

Read `docs/SPEC.md` (if present) or the active planning thread and produce only:

```json
{
  "purpose": "One-paragraph description of the repository.",
  "module_map": [
    {"path": "src/app/", "description": "Core application logic"},
    {"path": "tests/", "description": "Automated test suite"}
  ],
  "gates": {
    "auto_fix": ["uv run ruff format .", "uv run ruff check --fix ."],
    "test": "uv run pytest",
    "lint": "uv run ruff check .",
    "format_check": "uv run ruff format --check ."
  }
}
```

Do **not** hand-write `AGENTS.md`, `STATE.md`, `.hermes/repo.yaml`, `.hermes/PROMPT.md`, or `.github/ISSUE_TEMPLATE/agent-ticket.md` — `scripts/scaffold.py` renders all of them deterministically at 0 tokens.

### 2. Run `scripts/scaffold.py`

Run the skill-relative scaffolder from the target repository root:

```bash
python3 <skill-dir>/scripts/scaffold.py \
  --target . \
  --repo <owner/name> \
  --json '<3-field JSON>'
```

Useful flags:
- `--no-github` — local-only bootstrap (skip `gh repo create` and `gh label create`).
- `--with-claude-pointer` — add a 1-line `CLAUDE.md` pointer to `AGENTS.md` for Claude Code users.
- `--editorial-diagram` — skip the 0-token fallback SVG and emit a ~10-line graph digest for an isolated `diagram-design` subagent.
- `--visibility public|private` — visibility for `gh repo create` (default `private`).

### 3. Optional Isolated Editorial Diagram (`--editorial-diagram`)

Only if `--editorial-diagram` was requested **and** the `diagram-design` skill is installed:
- Launch a **fresh isolated subagent** (or `agy -p`) — never run `diagram-design` in the active planning thread.
- Pass **only** the `editorial_digest` (`TITLE`, `ZONES`, `NODES`, `EDGES`, `FOCAL`, `OUT_PATH`) returned by `scaffold.py` — never pass full `docs/SPEC.md` or source files.
- Ask the subagent to generate `docs/architecture.html` and export `docs/architecture.svg`.
- If `diagram-design` is not installed, omit `--editorial-diagram` and keep the 0-token SVG + Mermaid fallback.

### 4. Verify & Hand Off (File-Boundary Reset)

1. Confirm `AGENTS.md`, `STATE.md`, `.hermes/repo.yaml`, `.hermes/PROMPT.md`, `.github/ISSUE_TEMPLATE/agent-ticket.md`, `docs/adr/0001-architecture.md`, and `README.md` exist and contain no unreplaced `{{...}}` placeholders.
2. Tell the user to open a **fresh session** (0 tokens of planning Q&A) and run:
   - `/to-tickets docs/SPEC.md` (which reads `AGENTS.md` and `STATE.md` directly and creates `ready-for-agent` + `standard-risk`/`high-risk` issues).
   - `hermes-runner plan --propose` (or wait for the 2-minute poll tick) to review and approve the 5-hour combined-pool schedule.
