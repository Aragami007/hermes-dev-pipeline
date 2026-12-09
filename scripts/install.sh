#!/usr/bin/env bash
set -euo pipefail

# Portable installer for /bootstrap-repo & hermes-runner (Linux & macOS).
# Zero hardcoded user paths; respects $HOME, $XDG_CONFIG_HOME, and $HERMES_HOME.

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "${SCRIPT_DIR}/.." && pwd)"

XDG_CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
RUNNER_CONFIG_DIR="${XDG_CONFIG_HOME}/hermes-runner"
PROFILE_DIR="${HERMES_HOME}/profiles/issue-runner"

INSTALL_SERVICE=false
SKIP_TOOL_INSTALL=false
FORCE=false
TUNE_LIVE=false

usage() {
  cat <<'EOF'
Usage: scripts/install.sh [OPTIONS]

Options:
  --install-service    Install and enable the 2-minute poller (systemd --user on Linux, launchd on macOS)
  --skip-tool-install  Skip `uv tool install --editable`
  --force              Overwrite existing issue-runner profile config.yaml
  --tune-live          Apply gateway performance and worker isolation settings to an existing install
  -h, --help           Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --install-service)
      INSTALL_SERVICE=true
      shift
      ;;
    --skip-tool-install)
      SKIP_TOOL_INSTALL=true
      shift
      ;;
    --force)
      FORCE=true
      shift
      ;;
    --tune-live)
      TUNE_LIVE=true
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

isolate_worker_env() {
  local shared_env="${HERMES_HOME}/.env"
  local worker_env="${PROFILE_DIR}/.env"
  if [[ ! -f "$shared_env" ]]; then
    return
  fi
  if [[ -e "$worker_env" || -L "$worker_env" ]]; then
    # Preserve an existing private file or a symlink the operator manages elsewhere.
    if [[ ! -L "$worker_env" || ! "$worker_env" -ef "$shared_env" ]]; then
      return
    fi
  fi
  (
    umask 077
    env_temp="$(mktemp "${PROFILE_DIR}/.env.XXXXXXXX")"
    trap 'rm -f -- "$env_temp"' EXIT
    # Copy only model settings. Values never go through the shell or appear in output.
    awk '/^[[:space:]]*(export[[:space:]]+)?(OPENAI_API_KEY|OPENAI_BASE_URL|OPENROUTER_API_KEY|ANTHROPIC_API_KEY|ANTHROPIC_BASE_URL|GOOGLE_API_KEY|GEMINI_API_KEY|GROQ_API_KEY|MISTRAL_API_KEY|DEEPSEEK_API_KEY|NOUS_API_KEY|XAI_API_KEY|COPILOT_GITHUB_TOKEN)[[:space:]]*=/' \
      "$shared_env" > "$env_temp"
    mv -f -- "$env_temp" "$worker_env"
  )
}

enable_usage_recorder() {
  if ! command -v hermes >/dev/null 2>&1; then
    return
  fi
  local target="${PROFILE_DIR}/plugins/hermes-runner-usage"
  mkdir -p -- "${PROFILE_DIR}/plugins"
  if [[ ! -e "$target" && ! -L "$target" ]]; then
    ln -s -- "${REPO_ROOT}/runner/src/hermes_runner/usage_plugin" "$target"
  fi
  if ! HERMES_HOME="$HERMES_HOME" hermes -p issue-runner plugins enable hermes-runner-usage +      </dev/null >/dev/null; then
    echo "  note: Hermes provider usage recorder could not be enabled" >&2
  fi
}

if [[ "$TUNE_LIVE" == "true" ]]; then
  if [[ ! -f "${HERMES_HOME}/config.yaml" || ! -f "${PROFILE_DIR}/config.yaml" ||
        ! -w "$HERMES_HOME" || ! -w "$PROFILE_DIR" ||
        ! -w "${HERMES_HOME}/config.yaml" || ! -w "${PROFILE_DIR}/config.yaml" ]]; then
    echo "Cannot tune Hermes. Both existing profile configurations and their directories must be writable." >&2
    exit 1
  fi
  export HERMES_HOME
  model="$(hermes config get model.default --json)"
  overrides="$(hermes config get agent.reasoning_overrides --json)"
  overrides="$(python3 -c '
import json
import sys

model, overrides = map(json.loads, sys.argv[1:])
overrides = overrides or {}
if isinstance(model, str) and model in overrides:
    overrides[model] = "medium"
print(json.dumps(overrides))
' "$model" "$overrides")"
  # The gateway reads this key even on versions whose config validator omits it.
  hermes config set agent.reasoning_effort medium --force
  hermes config set agent.reasoning_overrides "$overrides"
  hermes config set agent.max_turns 50
  hermes config set agent.api_max_retries 1
  hermes config set delegation.max_iterations 25
  hermes config set delegation.max_concurrent_children 2
  hermes config set tool_loop_guardrails.loop_caps.max_subagents 2
  hermes config set compression.proactive_prune_tokens 50000

  hermes -p issue-runner config set platforms.discord.enabled false
  hermes -p issue-runner config set platforms.whatsapp.enabled false
  hermes -p issue-runner config set memory.memory_enabled false
  hermes -p issue-runner config set memory.user_profile_enabled false
  hermes -p issue-runner config set agent.run_budget_seconds 1200
  # Fail a 429 at once so the runner cools the model down and walks its chain; Hermes would
  # otherwise sleep out a 600s Retry-After and the worker dies on its deadline (run 18).
  hermes -p issue-runner config set agent.api_max_retries 1
  hermes -p issue-runner config set tool_output.max_bytes 12000
  hermes -p issue-runner config set tool_output.max_lines 300
  hermes -p issue-runner config set file_read_max_chars 24000
  isolate_worker_env
  enable_usage_recorder
  echo "Hermes tuning saved. Use a fresh chat to load the updated session defaults."
  exit 0
fi

symlink_skill() {
  local src="$1"
  local dest_dir="$2"
  local name
  name="$(basename "$src")"
  mkdir -p "$dest_dir"
  ln -sfn "$src" "${dest_dir}/${name}"
  echo "  linked ${dest_dir}/${name} -> ${src}"
}

echo "[1/4] Symlinking Agent Skills..."
AGENT_SKILLS_DIR="${XDG_CONFIG_HOME}/agents/skills"
symlink_skill "${REPO_ROOT}/skills/bootstrap-repo" "$AGENT_SKILLS_DIR"
symlink_skill "${REPO_ROOT}/skills/hermes-auto-issue" "$AGENT_SKILLS_DIR"

if [[ -d "${HOME}/.gemini/config" ]]; then
  symlink_skill "${REPO_ROOT}/skills/bootstrap-repo" "${HOME}/.gemini/config/skills"
  symlink_skill "${REPO_ROOT}/skills/hermes-auto-issue" "${HOME}/.gemini/config/skills"
fi

echo "[2/4] Installing hermes-runner CLI..."
if [[ "$SKIP_TOOL_INSTALL" == "true" ]]; then
  echo "  skipped (--skip-tool-install)"
elif command -v uv >/dev/null 2>&1; then
  uv tool install --editable "$REPO_ROOT" --force
else
  echo "  warning: 'uv' not found on PATH; install uv or run 'pip install -e ${REPO_ROOT}'" >&2
fi

echo "[3/4] Configuring isolated Hermes profile (-p issue-runner)..."
mkdir -p "${PROFILE_DIR}/skills"

find_skill_dir() {
  local skill_name="$1"
  local candidate
  for candidate in \
    "${XDG_CONFIG_HOME}/agents/skills/${skill_name}" \
    "${HOME}/.gemini/config/skills/${skill_name}" \
    "${HOME}/.gemini/config/plugins/mattpocock-skills/skills/engineering/${skill_name}" \
    "${HOME}/.gemini/config/plugins/ponytail/skills/${skill_name}" \
    "${HERMES_HOME}/skills/${skill_name}"; do
    if [[ -d "$candidate" ]]; then
      echo "$candidate"
      return 0
    fi
  done
  return 1
}

for skill in tdd ponytail; do
  if found="$(find_skill_dir "$skill")"; then
    ln -sfn "$found" "${PROFILE_DIR}/skills/${skill}"
    echo "  linked profile skill ${skill} -> ${found}"
  else
    echo "  note: optional skill '${skill}' not found; skipping symlink (core rules remain in .hermes/PROMPT.md)"
  fi
done

for cred_file in auth.json .copilot_jwt.json; do
  if [[ -f "${HERMES_HOME}/${cred_file}" && ! -e "${PROFILE_DIR}/${cred_file}" ]]; then
    ln -sfn "${HERMES_HOME}/${cred_file}" "${PROFILE_DIR}/${cred_file}"
    echo "  linked profile credentials ${cred_file}"
  fi
done
isolate_worker_env

if [[ ! -f "${PROFILE_DIR}/config.yaml" || "$FORCE" == "true" ]]; then
  cat > "${PROFILE_DIR}/config.yaml" <<EOF
# Minimal isolated profile for 1:1 hermes-runner workers (Invariant T1)
mcp_servers: {}
memory:
  memory_enabled: false
  user_profile_enabled: false
agent:
  run_budget_seconds: 1200
  api_max_retries: 1
tool_output:
  max_bytes: 12000
  max_lines: 300
file_read_max_chars: 24000
platforms:
  discord:
    enabled: false
  whatsapp:
    enabled: false
soul: null
skills:
  external_dirs:
    - "${PROFILE_DIR}/skills"
EOF
  echo "  wrote ${PROFILE_DIR}/config.yaml"
else
  echo "  preserved existing ${PROFILE_DIR}/config.yaml (pass --force to overwrite)"
fi
# Keep SOUL.md empty so Hermes never injects persona tokens into 1:1 coding workers (T1)
: > "${PROFILE_DIR}/SOUL.md"

enable_usage_recorder

# Copilot left Hermes core for the `github-copilot` plugin; without it in this profile every
# `provider: copilot` chain entry fails with "Unknown provider 'copilot'".
if command -v hermes >/dev/null 2>&1 && [[ ! -d "${PROFILE_DIR}/plugins/github-copilot" ]]; then
  if hermes -p issue-runner plugins install github-copilot </dev/null >/dev/null 2>&1; then
    echo "  installed github-copilot provider plugin into issue-runner profile"
  else
    echo "  note: could not install github-copilot plugin; run 'hermes -p issue-runner plugins install github-copilot'" >&2
  fi
fi

mkdir -p "${RUNNER_CONFIG_DIR}"
if [[ ! -f "${RUNNER_CONFIG_DIR}/repos.yaml" ]]; then
  cat > "${RUNNER_CONFIG_DIR}/repos.yaml" <<'EOF'
max_workers: 2
repos: []
EOF
  echo "  initialized ${RUNNER_CONFIG_DIR}/repos.yaml"
else
  echo "  preserved existing ${RUNNER_CONFIG_DIR}/repos.yaml"
fi

# The shipped unit only knows generic bin dirs; agent CLIs (codex, claude, agy, hermes) often live
# elsewhere. Freeze the installer's PATH into a drop-in so the timer sees what the user sees (P1).
write_systemd_path_dropin() {
  local dropin_dir="$1/hermes-runner.service.d"
  mkdir -p "$dropin_dir"
  # systemd expands %-specifiers in Environment=; escape literal % as %%.
  printf '[Service]\nEnvironment="PATH=%s"\n' "${PATH//%/%%}" > "${dropin_dir}/path.conf"
  echo "  froze current PATH into ${dropin_dir}/path.conf"
}

echo "[4/4] Scheduler setup..."
if [[ "$INSTALL_SERVICE" == "true" ]]; then
  OS_NAME="$(uname -s)"
  if [[ "$OS_NAME" == "Linux" ]]; then
    SYSTEMD_USER_DIR="${XDG_CONFIG_HOME}/systemd/user"
    mkdir -p "$SYSTEMD_USER_DIR"
    cp "${REPO_ROOT}/runner/systemd/hermes-runner.service" "${SYSTEMD_USER_DIR}/hermes-runner.service"
    cp "${REPO_ROOT}/runner/systemd/hermes-runner.timer" "${SYSTEMD_USER_DIR}/hermes-runner.timer"
    write_systemd_path_dropin "$SYSTEMD_USER_DIR"
    systemctl --user daemon-reload
    systemctl --user enable --now hermes-runner.timer
    echo "  enabled systemd --user timer (hermes-runner.timer)"
  elif [[ "$OS_NAME" == "Darwin" ]]; then
    LAUNCH_DIR="${HOME}/Library/LaunchAgents"
    PLIST_DEST="${LAUNCH_DIR}/com.hermes.runner.plist"
    mkdir -p "$LAUNCH_DIR" "${HOME}/Library/Logs"
    ESCAPED_HOME="$(printf '%s' "$HOME" | sed 's/[&|\\]/\\&/g')"
    ESCAPED_PATH="$(printf '%s' "$PATH" | sed 's/[&|\\]/\\&/g')"
    sed "s|__HOME__|${ESCAPED_HOME}|g; s|<string>[^<]*/usr/bin:/bin</string>|<string>${ESCAPED_PATH}</string>|" \
      "${REPO_ROOT}/runner/launchd/com.hermes.runner.plist" > "$PLIST_DEST"
    launchctl bootout "gui/$(id -u)" "$PLIST_DEST" 2>/dev/null || true
    launchctl bootstrap "gui/$(id -u)" "$PLIST_DEST"
    echo "  loaded launchd agent (${PLIST_DEST})"
  else
    echo "  unsupported OS '${OS_NAME}' for automatic scheduler install; run 'hermes-runner poll' via cron." >&2
  fi
else
  echo "  skipped (re-run with --install-service to install the 2-minute poller)"
fi

echo "Done. Next: run 'hermes-runner doctor' to verify your environment."
