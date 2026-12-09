# ADR 0001: Paired `/bootstrap-repo` + Zero-Token 1:1 Hermes Auto-Issue Architecture

- **Status:** Accepted
- **Date:** 2026-12-08

## Context

Long-lived multi-agent coordinator sessions (e.g., `/orchestrate`) accumulate 300k+ context tokens while polling, tracking dependencies, and routing tickets, driving high token burn and rate-limit cooldowns. Meanwhile, ad-hoc repositories lack a consistent, machine-readable contract for autonomous issue workers.

## Decisions

1. **Zero-Token Local Dispatch (`systemd --user` + Python Gatekeeper):**
   Move polling (`gh issue list`), `Blocked by` dependency resolution, concurrency capping (`max 1–2`), worktree management, `pytest`/`ruff` gates, `git push`, and `gh pr create` out of LLM context into deterministic Python (`hermes-runner`).
2. **1:1 Fresh Isolated Hermes Sessions:**
   Each `ready-for-agent` issue runs in a dedicated git worktree (`issue-<N>`) with a clean Hermes session seeded only with `STATE.md`, `.hermes/PROMPT.md`, the issue body, and `git log -n 10 --oneline` (relying on Hermes's native `AGENTS.md` discovery to avoid double-loading).
3. **Single-Source `AGENTS.md` (No `CLAUDE.md` or `GEMINI.md`):**
   Hermes, Antigravity (`agy`), OpenAI Codex, and GitHub Copilot all natively read `AGENTS.md`. Runner-only headless rules live in `.hermes/PROMPT.md` so interactive chats never pay tokens for them.
4. **Replace `karpathy-guidelines` with `ponytail` (`full`):**
   `ponytail` overlaps ~80% with `karpathy-guidelines` while providing a concrete 6-rung reuse ladder suited to headless execution (no "stop and ask" stalls). `ponytail-review` complements Matt Pocock's `code-review` on outside-the-diff caller/security checks, and `ponytail-audit` feeds existing-repo debt into `to-tickets`.
5. **Strict Context & Review Scoping (8 Token Optimizations T1–T8):**
   - Run 1:1 workers under a dedicated lightweight Hermes profile (`hermes -p issue-runner`) with only `tdd` + `ponytail`, `mcp_servers: {}`, no memory/SOUL, and `-t terminal,file,search`.
   - Order `--query-file` strictly static → dynamic (`.hermes/PROMPT.md` → `STATE.md` → `git log` → issue body) with no `AGENTS.md` duplication or timestamps.
   - Run `agy -p --disable-slash-commands` on a lockfile/asset-filtered diff (1-call unified review on `standard`, 2-call dual review only on `high-risk`).
   - Truncate failing gate logs to tail 80 lines and cap `--resume` repairs (`--max-turns 8` test fix, `--max-turns 10` review fix).
   - Isolate `/bootstrap-repo`'s `diagram-design` README SVG generation into a fresh subagent so it never inflates planning threads.
   - Defer routine `STATE.md` refreshes to merge time to prevent worktree conflicts.
6. **Zero-Fork Inter-Skill Handoffs & Compact M2M Payloads (H1–H6, M1–M4):**
   - Never fork upstream plugins (`mattpocock-skills`, `diagram-design`, `ponytail`); resolve all handoff friction in `AGENTS.md`, `.hermes/PROMPT.md`, and `gatekeeper.py` (skipping `spec`/`epic` issues, overriding `tdd`'s interactive seam prompt in headless mode, providing the tracker/label table + risk-tier rubric in `AGENTS.md`, and enforcing file-boundary resets via `docs/SPEC.md` and `.scratch/audit-report.md`).
   - Use terse machine-to-machine contracts where no human reads the payload: strict `--json-schema` review verdict (`PASS|FAIL` + `block`-only lines), fenced `---PR_SUMMARY---` block from Hermes, ~10-line graph digest into the isolated `diagram-design` subagent, and a ~20-line pipe table for `.scratch/audit-report.md`.
7. **Failure-Mode Circuit Breakers (S1–S7):**
   Cache `main` SHA gate health (skip dispatch if `main` is red), track `pid`/`attempt_count`/429 cooldowns in SQLite, check `gh pr list --head issue-<N>` for duplicate PRs, reject empty or oversized (`>25 files`/`>1,500 lines`) diffs before review, cap turns by risk tier (`25` standard / `35` high-risk), forbid whole-file reads `>50 KB` in `.hermes/PROMPT.md`, and enforce a strict linear pipeline with no review-fix ping-pong.
8. **Portability & Security Hardening (P1–P4, X1–X5):**
   Package both `skills/bootstrap-repo/` and `skills/hermes-auto-issue/` to the open `Agent Skills` standard with zero hardcoded paths, Linux (`systemd --user`) + macOS (`launchd`) support, a pluggable `RunnerAdapter` seam (`worker.engine: hermes | agy | codex | claude | custom`) + pluggable review engines (`agy | hermes | codex | claude`), and graceful fallback when optional skills (`diagram-design`, `ponytail`) are absent. Enforce maintainer/allowlist trust checks on issues, read `gates.*` only from trusted `origin/<default_branch>`, use `shell=False` everywhere, guard branches/secrets before `git push`, and use `fcntl.flock` + SQLite WAL for concurrency safety.
9. **0-Token AFK Checkpoint Progress & WhatsApp Decision Relay (`O1–O4`, `D1–D4`):**
   Record 7 atomic pipeline checkpoints per issue in SQLite WAL (parsing `hermes --format stream-json` for live turn/tool detail at 0 tokens), expose a pure-Python ANSI live dashboard (`hermes-runner watch`), maintain one edited checklist comment on GitHub Mobile, send stage/milestone alerts via `hermes send --to whatsapp` (configurable per platform), and pause cleanly on `---DECISION_NEEDED---` (`awaiting-human`, 0 tokens while waiting) until the user replies via WhatsApp (`#N 1`) or GitHub Mobile (`/decide 1`) to `--resume` the session.
10. **3-Tier Complexity Router, Ordered 80%-Cap Fallback Chains & WhatsApp Plan Approval (`B1–B4`):**
    Classify issues deterministically at 0 tokens into `fast` (OpenRouter `:free` → Copilot), `standard` (Copilot Pro → OpenAI Codex → Antigravity Gemini), and `heavy` (OpenAI Codex High → Antigravity Gemini High → Claude High; never downgrades), walking each tier's ordered `chain` against per-provider 80% rolling 5-hour caps tracked via `hermes --usage-file` (with auto-calibration on 429 and `fast → standard` escalation on gate failure). Auto-register bootstrapped repos behind a WhatsApp Plan Approval Gate (`approve <repo>` / `replan`), and auto-unblock downstream issues when PRs are merged on GitHub Mobile.
11. **Maximum Deterministic Python & Template Offload (`Z1–Z5`, `W1–W4`):**
    Move all mechanical work out of LLM context into Python scripts + static templates: `scaffold.py` renders repo files/labels/registration (LLM supplies only `purpose`/`module_map`/`gates`), `templates.py` formats every WhatsApp & GitHub message, `commands.py` parses inbound WhatsApp commands pre-LLM, `gates.py` runs `ruff format`/`--fix` at 0 tokens before any `--resume`, `handoff.py` emits ~300-token git-worktree handoff blocks on model switch, and `state_sync.py` updates `STATE.md` on merge. LLMs are reserved strictly for spec thinking, code/tests, and semantic review.
12. **Configurable `merge_policy` Seam:**
   Default to Draft PR + human merge (`merge_policy: human-draft`; amended 2026-12-09: default is now `human-review`, which opens the PR ready for review and still leaves the merge to a human), keeping the post-PR step configurable so a future `auto-align` / `auto-merge` automation can plug in without changing the runner's core pipeline.

## Consequences

- Idle polling, gate execution, and GitHub plumbing cost **0 LLM tokens**.
- Cold-start context per issue drops to ~10–15k tokens (an estimated 35–50% additional reduction on top of removing the coordinator loop).
- Every repository bootstrapped with `/bootstrap-repo` is immediately compatible with `hermes-runner` and Matt Pocock's `/to-tickets` workflow.
