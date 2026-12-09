# Stale & Unavailable Models — do not route to these

Verified 2026-12-09 by direct 1-line probes through `hermes -p issue-runner` (a rejected call costs
0 tokens, but each dead chain entry used to cost up to ~10s of retries and, before the fall-through
fix, escalated the whole issue to `needs-human`). Re-verify before removing an entry.

The runner enforces this list at runtime: `hermes-runner` benches any model whose provider error
says *deprecated / no longer available / not supported / no endpoints / unknown provider* for 30
days in the `cooldowns` table (`executor._STALE_MODEL_COOLDOWN_S`) and falls through to the next
chain entry. The entries below are pre-seeded the same way.

## GitHub Copilot (`provider: copilot`, plugin `github-copilot`)

| Model ID | Provider response |
|---|---|
| `auto` | Resolves to `gpt-5.4` → `HTTP 400: model has been deprecated`. **Never use `auto`; pin an ID.** |
| `gpt-5.4` | deprecated |
| `gpt-5-mini` | rejected (HTTP 400) |
| `gpt-5.2`, `gpt-5.2-codex` | not supported / rejected |
| `claude-sonnet-4.5` | not supported |
| `claude-sonnet-4.6` | deprecated |
| `grok-code-fast-1` | not supported |
| `claude-sonnet-5.5`, `claude-sonnet-5`, `claude-haiku-5.5`, `claude-opus-5.5` | not supported on this account |
| `gpt-6.1`, `gpt-6`, `gpt-6-mini`, `gpt-5.5`, `gpt-5.5-mini` | not supported on this account |
| `gemini-3-pro`, `gemini-3.5-pro` | not supported on this account |

## OpenRouter (`provider: openrouter`) — free tier only

Hermes masks a missing endpoint as *"didn't answer after 3 attempts — temporarily unavailable"*,
so these look transient at runtime; they are absent from OpenRouter's live `:free` + `tools`
catalog (`GET https://openrouter.ai/api/v1/models`).

| Model ID | Status |
|---|---|
| `qwen/qwen3-coder:free` | no longer served free (3 retries, then fail) |
| `mistralai/devstral-small:free` | no longer served free |
| `deepseek/deepseek-r1:free` | no longer served free |
| `google/gemma-4-31b-it:free` | listed, but rate-limited on every attempt (transient — retry later) |

## Verified working (2026-12-09)

| Provider | Model ID | Notes |
|---|---|---|
| copilot | `gpt-4.1` | Copilot Pro included model |
| copilot | `gpt-4o` | Copilot Pro included model |
| openrouter | `openrouter/free` | Free router (routes only to `:free` models) |
| openrouter | `nvidia/nemotron-3-ultra-550b-a55b:free` | tools, 1M ctx |
| openrouter | `nvidia/nemotron-3.5-super-vl:free` | tools, 1M ctx |
| openrouter | `meta/muse-ember-1.1:free` | tools, 1M ctx |
| openai-codex | `gpt-6.1-sol` | ChatGPT Codex Pro via Hermes; probed 2026-12-09 |

Policy for this workstation: the free + Copilot-only rule was a pilot restriction, lifted
2026-12-09. Codex (`openai-codex`) leads heavy work and reviews; fast/standard stay free-first and
escalate to Codex. `agy` and Claude are available but not wired into chains yet.
