# Specification: Paired Agentic Workflow (`/bootstrap-repo` + Hermes Auto-Issue Runner)

## 1. Purpose

Two harmonized components that turn ideas or audit findings into verified Draft PRs with minimal token burn on an Omarchy 4.6 workstation (`hermes` v0.23.6, `agy`, `gh`, `uv`, shared skills in `~/.gemini/config/skills/`):

1. **`/bootstrap-repo` Skill** — converts an idea, spec, or planning thread into a standardized, agent-ready GitHub repository.
2. **`hermes-runner` (Hermes Auto-Issue Runner)** — a zero-token local `systemd --user` poller + Python orchestrator that dispatches one isolated 1:1 Hermes session per `ready-for-agent` GitHub issue, enforces local test/lint gates, runs a fresh `agy -p` review, and opens a Draft PR.

---

## 2. Hard Token-Optimization Invariants (Baked Into Both Components)

| # | Invariant | Where Enforced |
|---|---|---|
| **T1** | **Dedicated `-p issue-runner` Hermes profile:** spawn `hermes -p issue-runner chat` with coding-only toolsets (`-t terminal,file,search`) and a minimal profile `config.yaml` (`external_dirs` containing **only** symlinks to `tdd` + `ponytail`, `mcp_servers: {}`, memory disabled, no `SOUL.md`). Because `-s` preloads on top of `config.yaml`, a dedicated profile prevents ~35 unrelated skills and unused MCP schemas from leaking into every turn. | `hermes-runner` (`executor.py`) + `install.sh` |
| **T2** | **0-token Python git & GitHub plumbing:** Python performs worktree checkout, `pytest`/`ruff` gates, `git push`, `gh pr create --draft`, label swaps, and issue comments. Hermes only emits the compact Matt Pocock `pr` sections (`Summary`, `Evidence`, `Merge Danger`) in its final message using a 10-line format in `.hermes/PROMPT.md` (never loading full `pr/SKILL.md`). | `hermes-runner` (`github.py`, `worktree.py`, `executor.py`) + `.hermes/PROMPT.md` |
| **T3** | **Compact single-call review (`--disable-slash-commands`):** `standard` tickets run **1** `agy -p --disable-slash-commands --effort high --output-format json --json-schema ...` call with a ~35-line unified rubric (Spec + `AGENTS.md` Standards + Ponytail outside-the-diff caller/security/bloat check). `high-risk` tickets run **2** parallel `agy -p` calls (1: Standards+Spec, 2: `ponytail-review` blast-radius/security). Max 1 `--resume` repair pass. | `hermes-runner` (`reviewer.py`) |
| **T4** | **No double-loading `AGENTS.md` + cache-stable `--query-file`:** Hermes natively discovers `AGENTS.md` from the worktree root. `--query-file` omits `AGENTS.md` and timestamps, ordered strictly **static → dynamic** to maximize prompt-cache hits: (1) `.hermes/PROMPT.md`, (2) `STATE.md`, (3) `git log -n 10 --oneline`, (4) issue body. | `hermes-runner` (`executor.py`) |
| **T5** | **Isolated README diagram generation:** `/bootstrap-repo` delegates `diagram-design` + `export-diagram` (`docs/architecture.html` → `docs/architecture.svg`) to a **fresh subagent / `agy -p` call** (never bloating the active brainstorming thread), with an opt-out for tiny utility repos. | `/bootstrap-repo` (`SKILL.md`) |
| **T6** | **Low-churn `STATE.md`:** 1:1 workers do not edit `STATE.md` unless a ticket adds/removes a top-level module or seam; routine `STATE.md` refresh is deferred to merge time (clean hook for future auto-align / auto-merge automation). | `AGENTS.md` + `.hermes/PROMPT.md` |
| **T7** | **Filtered diffs & truncated gate logs:** Exclude lockfiles and generated assets (`':!*.lock' ':!package-lock.json' ':!*.svg' ':!*.png'`) from the `agy -p` review diff (with `--stat` fallback for oversized diffs). Truncate failing `pytest`/`ruff` output to the tail 80 lines (`--tb=short`) before passing into `--resume`. | `hermes-runner` (`executor.py`, `reviewer.py`) |
| **T8** | **Tight repair turn caps:** Cap `--resume` repair loops to `--max-turns 8` for test-gate fixes (max 2 attempts) and `--max-turns 10` for review fixes (max 1 attempt), preventing peak-context runaway before escalating to `needs-human`. | `hermes-runner` (`executor.py`, `reviewer.py`) |

---

## 2b. Inter-Skill Handoff Rules (Zero Upstream Forks)

All friction between upstream skills (`mattpocock-skills`, `diagram-design`, `ponytail`) is resolved inside `/bootstrap-repo`'s emitted files and `hermes-runner` — never by editing installed plugin directories:

| # | Handoff | Rule | Where Enforced |
|---|---|---|---|
| **H1** | `to-spec` → `hermes-runner` | Specs live in `docs/SPEC.md` (or issues labeled `spec`, never `ready-for-agent`). `gatekeeper.py` also skips any issue labeled `spec`/`epic` or containing `## Problem Statement` + `## User Stories` at 0 tokens. | `AGENTS.md` + `gatekeeper.py` |
| **H2** | `tdd` → Headless 1:1 Hermes | Override `tdd`'s interactive seam-confirmation prompt in headless mode: treat the issue's `Acceptance criteria` + `STATE.md` seams as pre-agreed and proceed straight to red→green. | `.hermes/PROMPT.md` |
| **H3** | `/bootstrap-repo` → `to-tickets` / `triage` | Include the 8-line **Issue Tracker & Labels** table (GitHub via `gh`, 6 labels + risk-tier rubric) in `AGENTS.md` so `to-tickets` and `triage` run immediately without asking for `/setup-matt-pocock-skills`. | `AGENTS.md` |
| **H4** | `tdd` ↔ `ponytail` | Explicit division of labor: `tdd` owns test workflow (red→green at public seams); `ponytail` owns code minimalism (6-rung reuse ladder, smallest diff, no speculative abstractions). | `.hermes/PROMPT.md` |
| **H5** | `grill-me` → `to-spec` → `/bootstrap-repo` → `to-tickets` | File-boundary reset: Session 1 writes `docs/SPEC.md` + runs `/bootstrap-repo`; Session 2 runs `/to-tickets docs/SPEC.md` in a fresh context (0 tokens of old Q&A). `AGENTS.md` instructs `to-tickets` to trust `AGENTS.md` + `STATE.md` instead of re-scanning the repo. | `/bootstrap-repo/SKILL.md` + `AGENTS.md` |
| **H6** | `ponytail-audit` → `to-tickets` | Dump audit findings to `.scratch/audit-report.md` (compact table, see M4), then run `/to-tickets .scratch/audit-report.md` in a fresh session for `must-fix` / `should-fix` items only. | `AGENTS.md` |

---

## 2c. Compact Machine-to-Machine Contracts (No Prose Where Humans Don't Read)

Where two tools/agents communicate directly without a human reader, replace prose with terse structured payloads to eliminate reprocessing and output-token waste:

| # | Boundary | Compact Contract | Token Savings |
|---|---|---|---|
| **M1** | `agy -p` Reviewer → Python → `hermes --resume` | Enforce `--json-schema`: `{"verdict":"PASS\|FAIL","findings":[{"sev":"block\|nit","file":"path:line","issue":"<=12w","fix":"<=15w"}]}`. Python drops `nit`s and feeds only `sev:"block"` lines (`file:line \| issue -> fix`) into `--resume`. | ~15 tok on PASS; ~80% smaller repair prompts |
| **M2** | 1:1 Hermes → Python Draft PR Builder | `.hermes/PROMPT.md` requires a single fenced `---PR_SUMMARY---` block (<=15 lines: `Summary`, `Evidence`, `Merge Danger`, zero narration). Python strips chatter and appends `Closes #N` + gate output at 0 tokens. | Eliminates verbose wrap-up turns & duplicate git summaries |
| **M3** | `/bootstrap-repo` → Isolated `diagram-design` Subagent | Pass a ~10-line structured graph digest (`ZONES`, `NODES`, `EDGES`, `FOCAL`, `OUT_PATH`) instead of full `docs/SPEC.md` so the diagram subagent never re-reads the repo. | Saves ~5–15k input tokens on bootstrap |
| **M4** | `ponytail-audit` → `/to-tickets` | Write `.scratch/audit-report.md` as a pipe-delimited table (`rank \| sev \| risk_tier \| area \| defect \| acceptance_check`), ~20 lines max. `/to-tickets` maps rows directly to issues without re-auditing files. | Avoids re-reading repo files during ticketing |

---

## 2d. Failure-Mode Circuit Breakers (S1–S7)

Deterministic 0-token guards that stop runaway token burn when a session or repository goes sideways:

| # | Failure Mode | Guard | Where Enforced |
|---|---|---|---|
| **S1** | **Broken `main` baseline** | Cache `origin/<default_branch>` commit SHA health in SQLite once per new commit (`gates.test` + `gates.lint`). If `main` is red, skip dispatch at 0 tokens and log a warning. | `gatekeeper.py` + `state.py` |
| **S2** | **Crash / 429 retry loop** | Record `pid`, `attempt_count`, and per-provider 429 cooldown in SQLite before spawning. Dead PID → `needs-human` (no infinite retry); max 1 fallback attempt; skip spawning during active cooldown. | `state.py` + `gatekeeper.py` |
| **S3** | **Empty diff or scope explosion** | Check `git diff --shortstat` before `agy -p`: if `0` changes or `>25 files` / `>1,500 lines` (on `standard-risk`), skip review at 0 tokens and escalate to `needs-human`. | `reviewer.py` |
| **S4** | **Tool-output context bomb** | `.hermes/PROMPT.md` forbids reading lockfiles, `.venv`, `node_modules`, `dist`, or files `>50 KB` whole; require targeted line ranges (`sed -n` / `rg -l`). | `.hermes/PROMPT.md` |
| **S5** | **Review-fix ping-pong** | Strict linear state machine: `implement` → `gates` (≤2 fixes) → `agy -p` (once) → if FAIL, 1 fix (`--max-turns 10`) → 1 final `gates` check (if red → `needs-human`, **never re-review**). | `executor.py` + `reviewer.py` |
| **S6** | **Duplicate remote PR / branch** | Gatekeeper checks `gh pr list --head issue-<N>` at 0 tokens before claiming; skips if a PR already exists. | `gatekeeper.py` + `github.py` |
| **S7** | **Tight turn & time budgets** | Default `max_turns: 25` (`run_budget_seconds: 900`) for `standard-risk`, `max_turns: 35` (`run_budget_seconds: 1200`) for `high-risk`. | `.hermes/repo.yaml` + `executor.py` |

---

## 2e. Portability & Security Hardening (Public-Ready Distribution)

Both skills (`skills/bootstrap-repo/` and `skills/hermes-auto-issue/`) are packaged to the open `Agent Skills` layout so any developer can install them into any agent CLI (Hermes, Antigravity, Codex, Claude Code, Copilot, OpenCode) with zero personal workstation coupling:

### Portability (P1–P3)
| # | Requirement | Design |
|---|---|---|
| **P1** | **Zero hardcoded paths or OS lock-in** | Use `$HOME`, XDG dirs (`${XDG_CONFIG_HOME:-$HOME/.config}`, `${XDG_STATE_HOME:-$HOME/.local/state}`), and skill-relative paths (`scripts/setup_labels.sh`). Support Linux (`systemd --user`) and macOS (`launchd` / `cron`) via `install.sh`. |
| **P2** | **Pluggable engines & graceful skill fallbacks** | `.hermes/repo.yaml` supports `review.engine: agy \| hermes \| codex \| claude` (default `agy`, auto-fallback to `hermes --oneshot`). `/bootstrap-repo` detects installed companion skills: if `diagram-design` is absent, falls back to a clean Mermaid block in `README.md`; if `ponytail` is absent, keeps core minimalism rules in `.hermes/PROMPT.md`. |
| **P3** | **Optional Claude Code compatibility** | Default emits single-source `AGENTS.md` only; `/bootstrap-repo --with-claude-pointer` optionally adds a 1-line `CLAUDE.md` pointer for Claude Code users. |
| **P4** | **Agent-agnostic `RunnerAdapter` seam** | Worker execution runs behind a minimal `RunnerAdapter` protocol (`adapters/base.py`: `run_once`, `resume`, `parse_usage`, `check_installed`) with built-in adapters for `hermes` (default), `agy`, `codex`, `claude`, and `custom` (`worker.engine` in `.hermes/repo.yaml`), making the entire 0-token gatekeeper, 5h quota pacer, M2M review, and AFK PR pipeline portable to any agent CLI. |

### Security & Integrity Hardening (X1–X5)
| # | Threat / Failure | Hardening Control |
|---|---|---|
| **X1** | **Prompt injection on public repos** | `gatekeeper.py` enforces `security.allowed_authors` / maintainer labeler verification via `gh api` (default: repo owner + explicit allowlist). Untrusted external issues are ignored at **0 tokens**. |
| **X2** | **Tampered gate commands** | `hermes-runner` reads `gates.*` and `security.*` **exclusively from the trusted `origin/<default_branch>` `.hermes/repo.yaml`**, never from the worker's modified worktree (prevents a worker from weakening `gates.test` to `true`). |
| **X3** | **Command injection** | All `git`, `gh`, `hermes`, and `agy` invocations use `subprocess.run([...], shell=False)` with list arguments and `--query-file`; untrusted issue titles/bodies are never shell-interpolated. |
| **X4** | **Branch & secret exfiltration guard** | Pre-push check asserts branch matches `^issue-\d+$` (never pushes to `main`/`master`), refuses push if untracked secret files (`.env`, `*.pem`, `*.key`, `id_rsa`) exist in the worktree, and scrubs common token patterns from posted GitHub comments. |
| **X5** | **Concurrency & crash safety** | Per-repo `fcntl.flock` lockfile + SQLite WAL mode (`busy_timeout=5000`) prevent overlapping timer ticks or manual `run-issue` calls from double-claiming an issue or corrupting state. |

---

## 2f. Live Checkpoint Progress & AFK Observability (0 Tokens)

So you can kick off a backlog, walk away, and see exact real-time progress at any moment — both locally in the terminal and remotely on GitHub — at **0 LLM tokens**:

| # | Surface | Design |
|---|---|---|
| **O1** | **Deterministic SQLite Checkpoint Ledger (`state.py`)** | Every issue run records 7 atomic stages (`claim_and_baseline`, `worktree`, `hermes_implement`, `local_gates`, `fresh_review`, `publish_pr`, `finalize`) with `status` (`pending \| active \| done \| failed \| skipped`), timestamps, and live detail. While Hermes runs with `--format stream-json`, Python parses turn/tool events on the fly to update `detail` (e.g., `turn 9/25 · running pytest`) at 0 tokens. |
| **O2** | **Terminal Checkpoint UI (`hermes-runner watch` & `status`)** | Pure-Python ANSI terminal renderer (zero external TUI deps) showing an overall repo progress bar (`3/7 issues · 43%`) plus a Claude-CLI-style live checkpoint tree (`✓` done, `●` active with live elapsed timer & turn detail, `○` pending, `✗` failed) per active/recent issue. |
| **O3** | **AFK GitHub Progress Comment (optional, 1 edited comment)** | Updates a single pinned progress checklist comment on the GitHub issue at each stage transition via `gh` (0 tokens, no notification spam) so you can check exact AFK status from your phone. |
| **O4** | **`/bootstrap-repo` Checkpoints** | `/bootstrap-repo` tracks its 6 scaffolding steps (`spec → AGENTS/STATE → .hermes → labels/template → isolated diagram → verify`) via the agent's live step checklist. |

---

## 2g. Multi-Platform Stage Alerts & Two-Way Decision Relay (WhatsApp / GitHub Mobile)

Full AFK phone visibility and human-in-the-loop decision relay at **0 tokens while waiting**:

| # | Capability | Design |
|---|---|---|
| **D1** | **Stage-by-stage alerts (`hermes send`)** | Pluggable `notifications` config in `.hermes/repo.yaml` (`provider: hermes-send \| webhook \| none`, `target: whatsapp \| telegram \| slack:...`, `events: ["stage", "decision", "pr_opened", "needs_human"]`). Calls `hermes send --to <target>` (0 LLM tokens, reuses Hermes gateway credentials). |
| **D2** | **Structured decision pause (`---DECISION_NEEDED---`)** | If a 1:1 Hermes session hits a genuine ambiguity, it emits a compact `---DECISION_NEEDED---` block (`question` + numbered `options: 1/2/3`) and exits cleanly. SQLite records `status=awaiting_human` + `session_id` (0 tokens burned while waiting, no process timeout). |
| **D3** | **Two-way reply → `--resume` relay** | `hermes-runner` sends the numbered options to WhatsApp (`hermes send`) and posts them on the GitHub issue. The user replies via **WhatsApp** (`#14 1` routed through Hermes Gateway → `hermes-runner decide`) or **GitHub Mobile** (`/decide 1` comment picked up on the next 2m poll tick). Only trusted maintainer / paired-JID replies are accepted (`X1`). `hermes-runner` then runs `hermes -p issue-runner chat --resume <session_id>` with the chosen option so the session continues seamlessly. |
| **D4** | **GitHub label for paused decisions** | Adds `awaiting-human` label (7 labels total) so paused-for-decision issues are distinct from crashed/failed `needs-human` issues. |

---

## 2h. Rolling 5-Hour Quota Pacer & Strategic Issue Scheduler (`B1–B4`, 0 Tokens)

Prevents slamming into provider 5-hour rolling token limits mid-issue by pacing, bin-packing, and spilling across `$0` providers deterministically in Python:

| # | Capability | Design |
|---|---|---|
| **B1** | **Self-calibrating pre-run estimator** | Estimates issue token cost from free signals: risk tier (`standard-risk` = `1.0×`, `high-risk` = `1.8×`), acceptance-criteria count (`- [ ]` S/M/L multiplier), and SQLite's rolling median of actual `--usage-file` counts per `(repo, risk_tier)` (cold-start defaults: `350k` uncached standard, `650k` high-risk). |
| **B2** | **Rolling 5-hour sliding-window ledger** | Logs `(provider, repo, issue, risk_tier, uncached_tokens, total_tokens, ts)` from `hermes --usage-file` into SQLite. Enforces a configurable `20%` safety reserve (stops dispatching at `80%` of 5h cap). On any unexpected `429`, records the actual rolling 5h sum (minus `10%` margin) as the auto-calibrated ceiling. |
| **B3** | **Combined-pool multi-provider bin-packing & free-first 80%-cap spillover** | `router.py` classifies issues at 0 tokens into `fast`, `standard`, or `heavy` and schedules across the **combined pool of all authenticated providers** simultaneously in each 5-hour window (maintaining a separate 80% bucket per provider, including `agy` review token reservations). **Free-first ordering:** `fast` (`OpenRouter :free` → `Copilot Pro`), `standard` (`OpenRouter :free` → `Copilot Pro` → `OpenAI Codex` → `Antigravity Gemini`), and `heavy` (`OpenAI Codex High` → `Antigravity Gemini High` → `Claude High`, `allow_downgrade: false`). Each tier walks its ordered `chain` and picks the first eligible provider under 80%; if a `:free` run fails local gates, it auto-escalates once to the next paid provider in the chain. A ticket only rolls into Window 2 when **every** eligible provider in its `chain` is at ≥ 80% (or it is `Blocked by` a prior issue). |
| **B4** | **WhatsApp Plan Approval Gate & combined-pool forecast (`hermes-runner plan`)** | `/bootstrap-repo` auto-registers new repos in `repos.yaml` with `approval_mode: whatsapp-plan`. When new `ready-for-agent` issues appear, `hermes-runner` computes the combined-pool 5-hour window schedule (showing per-provider utilization across OpenRouter, Copilot, Codex, Gemini, Claude) at 0 tokens and sends it to WhatsApp. Nothing runs until the user replies `approve <repo>` (or `replan <repo> #N heavy`). Merging a Draft PR in GitHub Mobile closes `#N`, cleans up worktree `issue-<N>`, and auto-unblocks the next dependent issue on the next 2m poll tick. |

---

## 2i. Zero-Waste Handoffs & Free-Pool Micro-Optimizations (`W1–W4`)

| # | Optimization | Design |
|---|---|---|
| **W1** | **0-token WhatsApp command interceptor** | Deterministic pre-LLM regex handler matches `^(approve\|replan\|pause\|status)\b` and `^#\d+\s+` directly, invoking `hermes-runner` and replying via `hermes send` at **0 LLM tokens** (no gateway LLM wake-up). |
| **W2** | **Curated OpenRouter `:free` model rotation + account RPD tracking** | Instead of blindly trying non-coding `:free` models, `.hermes/repo.yaml` defines a ranked shortlist of tool-calling coding `:free` models with per-model 429 cooldowns in SQLite **plus** an account-wide daily request counter (OpenRouter enforces an account-wide RPD cap across all `:free` models, while per-model rotation bypasses upstream RPM 429s). When all `:free` models are cooled down or RPD hits 80%, the router spills cleanly to Copilot Pro → Codex → Gemini. |
| **W3** | **Tier-scaled review effort** | `fast` tier → `agy -p --effort low` (~6k tok, or skip LLM review for docs/config-only diffs with green lint); `standard` → 1 unified call `high`; `heavy` → 2 parallel calls `high`. |
| **W4** | **Ultra-lean git-worktree model handoff (~300 tok)** | When Model A hands off to Model B (429 mid-run or `:free → paid` escalation), **never** `--resume` Model A's raw chat transcript. Keep Model A's worktree edits on disk and start Model B fresh with a deterministic 15-line Python-generated `HANDOFF` block (`reason`, `git diff --stat`, tail-30 gate output, remaining work) — zero wasted history tokens. |

---

## 2j. Deterministic Script & Template Boundary (Maximum LLM Offload — `Z1–Z5`)

Everything mechanical runs in Python scripts + static templates at **0 LLM tokens**, restricting LLMs strictly to (1) product/spec thinking, (2) writing code & tests, and (3) semantic code review:

| # | Script / Module | What Moves Out of LLM Context (0 Tokens) |
|---|---|---|
| **Z1** | `skills/bootstrap-repo/scripts/scaffold.py` + `templates/` | Renders `.hermes/repo.yaml`, `.hermes/PROMPT.md`, `agent-ticket.md`, `.gitignore`, `0001-architecture.md`, and fixed `AGENTS.md` sections; runs `git init`, `gh repo create`, initial push, 7 labels, and `repos.yaml` registration. LLM only passes 3 tiny fields (`purpose`, `module_map`, `gates`) (~200 tok). Optional 0-token Mermaid/SVG diagram (`--editorial-diagram` opts into isolated `diagram-design`). |
| **Z2** | `templates.py` + `notify.py` | Fixed Python templates render **all** outbound messages: WhatsApp 5h plans, stage alerts, `---DECISION_NEEDED---` option prompts, Draft PR pings, failure alerts, GitHub Mobile live checkpoint comment, and Draft PR bodies (`Summary`/`Evidence`/`Merge Danger` + gate output + `Closes #N`). |
| **Z3** | `commands.py` | Pre-LLM regex handler parses inbound WhatsApp commands (`approve`, `replan #N <tier>`, `#N <choice>`, `pause`, `status`), runs `hermes-runner`, and replies via `hermes send` at 0 tokens. |
| **Z4** | `gates.py` (0-token auto-fix) | Before ever calling `hermes --resume` on lint/format failure, runs configured `gates.auto_fix` (`ruff format`, `ruff check --fix`) deterministically at 0 tokens. |
| **Z5** | `handoff.py` + `state_sync.py` | `handoff.py` builds the 15-line `HANDOFF` block on model switch; `state_sync.py` deterministically updates `STATE.md`'s last-merged PR and module tree on merge at 0 tokens. |

---

## 3. Component A: `/bootstrap-repo` Skill

Location: `skills/bootstrap-repo/` (symlinked to `~/.gemini/config/skills/bootstrap-repo`).

### Emitted Repository Artifacts
- **`AGENTS.md`** (~80–120 lines): single source of truth across Hermes, Antigravity (`agy`), Codex, and Copilot. **No `CLAUDE.md` or `GEMINI.md`.** Follows `writing-for-agents`: 1-paragraph purpose, 15–20 line module map, exact `test`/`lint`/`format` commands, hard invariants, **Ticket Risk-Tier Labeling Rule** (instructing `/to-tickets` and `/triage` to apply `high-risk` vs `standard-risk` alongside `ready-for-agent`), disclosed pointers to `docs/SPEC.md` and `docs/adr/`, and skill references by name (`grilling`, `to-spec`, `to-tickets`, `ponytail-audit`, `tdd`, `ponytail`, `code-review`, `ponytail-review`, `pr`, `diagram-design`).
- **`STATE.md`** (~30–50 lines): living snapshot of `main` and active seams for cheap cold-starts.
- **`.hermes/repo.yaml`**: machine-readable runner config (`default_branch`, `max_workers`, `merge_policy`, `gates`, `models`, `toolsets`, `skills`).
- **`.hermes/PROMPT.md`**: ~25-line Hermes-only headless execution contract (worktree discipline, `tdd` + `ponytail` `full` workflow, compact `pr` output sections, `STATE.md` boundary rule). Never loaded in interactive chats.
- **`README.md`**: overview, quickstart, and an **Architecture** section embedding `docs/architecture.svg` (generated in an isolated subagent via `diagram-design` + `export-diagram`).
- **`docs/SPEC.md` & `docs/adr/0001-architecture.md`**: disclosed on-demand behind pointers in `AGENTS.md`.
- **`.github/ISSUE_TEMPLATE/agent-ticket.md`**: retains Matt Pocock's `to-tickets` schema (`Parent`, `What to build`, `Acceptance criteria`, `Blocked by`) plus optional `Risk tier` (`standard | high`).
- **GitHub labels** (via idempotent `scripts/setup_labels.sh` using `gh`): `ready-for-agent`, `in-progress`, `standard-risk`, `high-risk`, `awaiting-human`, `needs-human`, `blocked`.
  - **Risk-tier rubric** (enforced in `AGENTS.md` when `/to-tickets` or `/triage` labels issues, without forking `mattpocock-skills`): tag `high-risk` for auth/security, data-loss/migrations, concurrency/locking, destructive/external actions, or wide cross-module refactors; tag `standard-risk` for all other vertical slices.

---

## 4. Component B: `hermes-runner` (Hermes Auto-Issue Runner)

Location: `runner/` (Python 3.12+, `uv`, CLI entry point `hermes-runner`).

### Configuration
- **Global registry:** `~/.config/hermes-runner/repos.yaml` — lists watched local repo paths + global `max_workers` cap (default `2`).
- **Per-repo config:** `<repo>/.hermes/repo.yaml` — overrides `max_workers` (1–2), `gates` (`test`, `lint`, `format_check`), `models` (implement / review / fallback), and `merge_policy` (`human-review` default: PR opens ready for review; `human-draft` opens a draft; a human merges either way; future hook for `auto-align` / `auto-merge`).

### Execution Pipeline (Per Poll Tick, 0 Tokens While Idle)
1. **Poll (`systemd --user` timer every 2m):** runs `gh issue list --label ready-for-agent --state open --json ...` across registered repos.
2. **Gatekeeper (0 tokens):**
   - Skips issues already `in-progress`, `needs-human`, or tracked in local SQLite state.
   - Parses `Blocked by` (both Matt Pocock's `## Blocked by` section and inline `Blocked by: #N`) and skips if any referenced issue is still open.
   - Enforces global and per-repo `max_workers` cap with file lock.
3. **Claim & Isolate (0 tokens):**
   - Swaps label `ready-for-agent` → `in-progress`.
   - Fetches `origin/<default_branch>` and creates isolated git worktree `.worktrees/issue-<N>` on branch `issue-<N>`.
4. **1:1 Hermes Implementation:**
   - Writes `--query-file` ordered **static → dynamic** (`.hermes/PROMPT.md` → `STATE.md` → `git log -n 10 --oneline` → issue body; no `AGENTS.md` duplication, no volatile timestamps).
   - Runs `hermes -p issue-runner chat --oneshot --in <worktree> --query-file <file> -t terminal,file,search -s tdd,ponytail --max-turns <N> --run-budget <S> --yolo --format stream-json` with configured provider/model/reasoning (and fallback provider if primary errors).
5. **Local Verification Gates (0 tokens):**
   - Runs `gates.test`, `gates.lint`, `gates.format_check` from `.hermes/repo.yaml`.
   - On failure: passes tail 80 lines of failure output to up to **2** repair turns via `hermes -p issue-runner chat --resume <session_id> --max-turns 8`.
6. **Fresh Review (`agy -p`):**
   - Computes filtered `git diff <base>...HEAD -- . ':!*.lock' ':!package-lock.json' ':!*.svg' ':!*.png'`.
   - Routes review tier at 0 tokens from the GitHub risk label (`high-risk` → dual; `standard-risk` or unlabeled → single; falls back to `## Risk tier` in issue body if unlabeled):
     - `standard-risk`: 1 `agy -p --disable-slash-commands --effort high --output-format json --json-schema ...` call (unified Spec + Standards + Ponytail blast-radius rubric).
     - `high-risk`: 2 parallel `agy -p` calls (Standards+Spec + Ponytail blast-radius/security).
   - On blocking findings: max **1** repair pass via `hermes -p issue-runner chat --resume <session_id> --max-turns 10`, then re-run local gates.
7. **Publish or Escalate (0 tokens):**
   - **Success:** Python commits any clean worktree changes if needed, pushes `issue-<N>`, opens a PR, ready for review unless `merge_policy: human-draft` (`Closes #N`, Matt Pocock `Summary / Evidence / Merge Danger` body + gate results + run metadata), removes `in-progress`, posts summary comment, and honors `merge_policy` (`human-review` default).
   - **Failure / timeout / exhausted retries:** removes `in-progress`, adds `needs-human`, posts concise failure summary comment, and preserves the worktree for inspection.

### CLI Subcommands
- `hermes-runner poll` — single poll pass across registered repos (invoked by `systemd --user` / `launchd` timer).
- `hermes-runner run-issue <repo-path> <issue-number>` — manual single-issue execution with live checkpoint rendering when attached to a TTY.
- `hermes-runner plan [repo] [--propose]` — 0-token multi-window forecast showing tier/model routing across 5-hour windows (`--propose` sends the plan to WhatsApp for approval).
- `hermes-runner approve <repo>` — approves the pending execution plan so polling begins dispatching issues.
- `hermes-runner watch [repo]` — live-refreshing AFK terminal dashboard (overall project progress bar, quota headroom, + Claude-CLI-style checkpoint tree per active/recent issue).
- `hermes-runner decide <repo-path> <issue-number> <choice>` — records a human decision (from WhatsApp gateway hook or CLI) and resumes the paused Hermes session via `--resume`.
- `hermes-runner status` — one-shot snapshot of overall progress, active workers, recent runs, and blocked/needs-human issues.
- `hermes-runner doctor` — verifies `hermes`, `agy`, `gh` auth, `-p issue-runner` profile, `repos.yaml`, and `.hermes/repo.yaml` schemas.
