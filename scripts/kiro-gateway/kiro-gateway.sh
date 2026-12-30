#!/usr/bin/env bash
# kiro-gateway.sh — manage the kiro-gateway Docker container
set -euo pipefail

CONTAINER_NAME="${KIRO_GATEWAY_CONTAINER:-kiro-gateway}"
HOST_PORT="${KIRO_GATEWAY_HOST_PORT:-127.0.0.1:7788}"
CONTAINER_PORT="8000"
# The kiro-cli data dir is mounted at this fixed path INSIDE the container.
# KIRO_CLI_DB_FILE must reference this container path — NOT the host path — or
# the app cannot find the DB and crash-loops with "No Kiro credentials".
CONTAINER_KIRO_DIR="/home/kiro/.local/share/kiro-cli"
PI_AGENT_DIR="${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}"
STATE_FILE="${KIRO_GATEWAY_STATE_FILE:-$PI_AGENT_DIR/kiro-gateway.state}"
FORK_REMOTE="${KIRO_GATEWAY_FORK_REMOTE:-git@github.com:herocwhsu/kiro-gateway.git}"
CANONICAL_DIR="${CANONICAL_DIR:-$PI_AGENT_DIR/kiro-gateway}"
AGENT_CRED="${AGENT_CRED:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../credentials" && pwd)/agent-cred}"

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

die() { echo "ERROR: $*" >&2; exit 1; }

require_docker() {
  command -v docker &>/dev/null || die "docker not found. Install Docker Desktop (macOS) or docker-ce (Linux)."
}

kiro_data_dir() {
  case "$(uname -s)" in
    Darwin) echo "$HOME/Library/Application Support/kiro-cli" ;;
    Linux)  echo "$HOME/.local/share/kiro-cli" ;;
    *)      die "Unsupported platform: $(uname -s)" ;;
  esac
}

read_state() {
  local key="$1"
  local src="$STATE_FILE"
  if [[ ! -f "$src" && -z "${KIRO_GATEWAY_STATE_FILE:-}" && -f "$HOME/.agent-skills-setup/kiro-gateway.state" ]]; then
    src="$HOME/.agent-skills-setup/kiro-gateway.state"
  fi
  [[ -f "$src" ]] || return 0
  grep "^${key}=" "$src" | cut -d= -f2- || true
}

write_state() {
  local current="$1" previous="${2:-}"
  mkdir -p "$(dirname "$STATE_FILE")"
  {
    echo "current=$current"
    [[ -n "$previous" ]] && echo "previous=$previous"
  } > "$STATE_FILE"
  # Explicit: the conditional echo above is the group's last command and
  # returns 1 when previous is empty (fresh init). Without this, write_state
  # returns 1 and — as cmd_init's last statement before health_probe — aborts
  # init under set -e, silently skipping the probe on every fresh build.
  return 0
}

container_status() {
  # docker inspect prints a blank line to stdout AND exits non-zero when the
  # container is missing (docker 29.x), so `|| echo absent` would yield
  # "\nabsent". Capture stdout and treat empty as absent — exit-code-independent.
  local s
  s=$(docker inspect --format '{{.State.Status}}' "$CONTAINER_NAME" 2>/dev/null)
  if [[ -n "$s" ]]; then echo "$s"; else echo "absent"; fi
}

rc_file_path() {
  case "${SHELL:-}" in
    */zsh)  echo "$HOME/.zshrc" ;;
    */bash)
      if [[ "$(uname -s)" == "Darwin" ]]; then
        echo "$HOME/.bash_profile"
      else
        echo "$HOME/.bashrc"
      fi
      ;;
    *) echo "$HOME/.zshrc" ;;
  esac
}

# Stores the proxy key through agent-cred and echoes the
# shell snippet that reads it back at runtime. Notes go to stderr so stdout is
# exactly the read command.
store_proxy_key() {
  local proxy_key="${KIRO_PROXY_KEY:-}"
  # Decide whether to WRITE. setup-alias calls this only for the read-back
  # snippet, so it must never overwrite an already-stored key: doing so with the
  # prompt default (kiro-local) silently breaks auth against a gateway that was
  # built with the real key. Store only when a key is explicitly provided via
  # KIRO_PROXY_KEY, or when none is stored yet. Otherwise emit the snippet only.
  local do_store=1
  if [[ -z "$proxy_key" ]]; then
    if [[ -n "$(read_proxy_key || true)" ]]; then
      do_store=0                       # key already stored — preserve it
    else
      # `|| true`: read returns non-zero on EOF; a bare read would abort under
      # set -e before the default below applies. Degrade to the kiro-local default.
      read -rp "KIRO_PROXY_KEY value (leave blank for 'kiro-local'): " proxy_key || true
      proxy_key="${proxy_key:-kiro-local}"
    fi
  fi

  if [[ "$do_store" == "1" ]]; then
    printf '%s' "$proxy_key" | "$AGENT_CRED" put kiro-gateway proxy-key
    # The pre-agent-cred headless fallback exported the old key from this file in every new shell.
    rm -f "$HOME/.kiro-gateway-proxy-key.sh"
  fi
  # The alias reads the key through this stable path, so make sure it exists even before sync-host has run.
  if [[ ! -e "$PI_AGENT_DIR/bin/agent-cred" ]]; then
    mkdir -p "$PI_AGENT_DIR/bin"
    ln -sfn "$AGENT_CRED" "$PI_AGENT_DIR/bin/agent-cred"
  fi
  echo '$("${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}/bin/agent-cred" get kiro-gateway proxy-key 2>/dev/null)'
}

BLOCK_START="# >>> h2-workflow kiro-gateway >>>"
BLOCK_END="# <<< h2-workflow kiro-gateway <<<"
LEGACY_BLOCK_START="# >>> agent-skills-setup kiro-gateway >>>"
LEGACY_BLOCK_END="# <<< agent-skills-setup kiro-gateway <<<"
LEGACY_PI_BLOCK_START="# >>> pi-workflow kiro-gateway >>>"
LEGACY_PI_BLOCK_END="# <<< pi-workflow kiro-gateway <<<"

# Read the current block body (lines between sentinels), if any.
_read_block() {
  local rc="$1"
  [[ -f "$rc" ]] || return 0
  awk -v s="$BLOCK_START" -v e="$BLOCK_END" -v ls="$LEGACY_BLOCK_START" -v le="$LEGACY_BLOCK_END" -v ps="$LEGACY_PI_BLOCK_START" -v pe="$LEGACY_PI_BLOCK_END" '
    $0==s || $0==ls || $0==ps {inb=1; next} $0==e || $0==le || $0==pe {inb=0; next} inb {print}' "$rc"
}

# Rewrite the rc file with a new block body (may be empty → block removed).
_write_block() {
  local rc="$1" body="$2" tmp
  tmp="$(mktemp)"
  awk -v s="$BLOCK_START" -v e="$BLOCK_END" -v ls="$LEGACY_BLOCK_START" -v le="$LEGACY_BLOCK_END" -v ps="$LEGACY_PI_BLOCK_START" -v pe="$LEGACY_PI_BLOCK_END" '
    $0==s || $0==ls || $0==ps {inb=1; next} $0==e || $0==le || $0==pe {inb=0; next} !inb {print}' "$rc" 2>/dev/null > "$tmp"
  if [[ -n "$body" ]]; then
    { echo "$BLOCK_START"; printf '%s\n' "$body"; echo "$BLOCK_END"; } >> "$tmp"
  fi
  mv "$tmp" "$rc"
}

KEY_READ_CMD='$("${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}/bin/agent-cred" get kiro-gateway proxy-key 2>/dev/null)'

# Alias lines written before the neutral namespace read the key from the legacy keychain name; moving them
# to the resolver keeps a rotated key in sync across every alias.
_upgrade_key_reader() {
  local l="$1"
  l="${l//\$(security find-generic-password -s \"agent-skills-setup:kiro-gateway\" -a \"proxy-key\" -w 2>\/dev\/null)/$KEY_READ_CMD}"
  l="${l//\$(secret-tool lookup service \"agent-skills-setup:kiro-gateway\" username \"proxy-key\" 2>\/dev\/null)/$KEY_READ_CMD}"
  l="${l//\$\{KIRO_PROXY_KEY\}/$KEY_READ_CMD}"
  printf '%s' "$l"
}

# Insert or update one alias line (keyed by alias name) within the block.
write_managed_line() {
  local rc="$1" key="$2" line="$3"
  touch "$rc"
  local body; body="$(_read_block "$rc")"
  local newbody=""
  local found=0
  while IFS= read -r l; do
    [[ -z "$l" ]] && continue
    if [[ "$l" == *"alias $key="* ]]; then newbody+="$line"$'\n'; found=1
    else newbody+="$(_upgrade_key_reader "$l")"$'\n'; fi
  done <<< "$body"
  [[ "$found" -eq 0 ]] && newbody+="$line"$'\n'
  _write_block "$rc" "${newbody%$'\n'}"
}

remove_managed_line() {
  local rc="$1" key="$2"
  [[ -f "$rc" ]] || return 0
  local body; body="$(_read_block "$rc")"
  local newbody=""
  while IFS= read -r l; do
    [[ -z "$l" ]] && continue
    [[ "$l" == *"alias $key="* ]] && continue
    newbody+="$l"$'\n'
  done <<< "$body"
  _write_block "$rc" "${newbody%$'\n'}"
}

build_path() { echo "$CANONICAL_DIR"; }

LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CATALOG_FILE="$LIB_DIR/../../catalog.json"
PATCH_FILE="$LIB_DIR/patches/kiro-gateway-system-role.patch"
PATCH_FILE_NAMESPACE="$LIB_DIR/patches/kiro-gateway-namespace-tools.patch"
PATCH_FILE_TOOLINDEX="$LIB_DIR/patches/kiro-gateway-toolcall-index.patch"
PATCH_FILE_PRICING="$LIB_DIR/patches/kiro-gateway-pricing.patch"
PATCH_FILE_TELEMETRY="$LIB_DIR/patches/kiro-gateway-telemetry.patch"

catalog_model() {
  local agent="$1" tier="$2" value
  value=$(PYTHONPATH="$LIB_DIR/..${PYTHONPATH:+:$PYTHONPATH}" python3 -c 'import sys; from outside_agents.catalog import model_for; value = model_for(sys.argv[1], "delegate", sys.argv[2]); print(value or "")' "$agent" "$tier") || { echo "Cannot load model for $agent ($tier)" >&2; return 1; }
  [[ -n "$value" ]] || { echo "No model for $agent ($tier)" >&2; return 1; }
  printf '%s\n' "$value"
}

# _require_fix <label> <file> <marker-regex> <patch-file> [extra-marker-regex ...]
#
# One tracked fix: assert all markers are present, else apply the patch and
# assert again. Aborts loudly rather than building from known-broken code. Kept
# as a helper because there are several of these and bash 3.2 has no associative
# arrays to table-drive them.
_require_fix() {
  local label="$1" file="$2" marker="$3" patch="$4"
  shift 4
  local extra_markers=("$@")
  local repo; repo="$(build_path)"

  [[ -f "$file" ]] || die "Cannot find $file — is the build path a kiro-gateway checkout?"

  local all_present=1 m
  for m in "$marker" "${extra_markers[@]+"${extra_markers[@]}"}"; do
    if ! grep -Eq "$m" "$file"; then
      all_present=0
      break
    fi
  done
  if [[ "$all_present" -eq 1 ]]; then
    echo "Fix-guard: $label present."
    return 0
  fi

  echo "Fix-guard: $label missing — applying tracked patch..."
  [[ -f "$patch" ]] || die "Fix patch missing: $patch"
  if git -C "$repo" apply --check "$patch" 2>/dev/null; then
    git -C "$repo" apply "$patch" || die "$label patch --check passed but apply failed in $repo — aborting."
  else
    die "$label patch will not apply cleanly to $repo — aborting before build. If an older tracked patch is already applied, reset the patched file (e.g. git -C \"$repo\" checkout -- kiro/pricing.py kiro/telemetry.py) and retry."
  fi
  for m in "$marker" "${extra_markers[@]+"${extra_markers[@]}"}"; do
    grep -Eq "$m" "$file" || die "Fix-guard: $label still absent after patch — aborting."
  done
  echo "Fix-guard: $label patch applied."
  return 0
}

# Assert every tracked fix is present before any build. Each is a fork-local
# carry that an upstream sync (cmd_update runs `git pull --ff-only`) would
# silently revert, which is the whole reason they are patches and not just
# commits.
fix_guard() {
  local repo; repo="$(build_path)"

  # role accepts system — without it, any system-role request 422s. The marker is
  # the presence of "system" INSIDE the Literal, which upstream's
  # `role: Literal["user", "assistant"]` cannot satisfy, so broken code can never
  # false-positive as fixed. An earlier version of this patch widened the field to
  # a bare `role: str`, which accepted every role including garbage and broke
  # upstream's own invalid-role test; the marker matched that shape, so keep this
  # regex anchored on the role SET, not on the annotation being permissive.
  # AnthropicResponse's `role: Literal["assistant"]` has no "system" and is safe.
  _require_fix "role accepts system" \
    "$repo/kiro/models_anthropic.py" \
    '^\s*role:\s*Literal\[[^]]*"system"' \
    "$PATCH_FILE"

  # Namespace tool flattening — Codex 0.149.1 sends no top-level `tools` key;
  # declarations arrive as `additional_tools` holding `namespace` containers.
  # Unflattened, every nested tool is dropped and the model reports having no
  # terminal tool. Anchored to the `def` so a comment or a call site cannot
  # satisfy it.
  _require_fix "namespace tool flattening" \
    "$repo/kiro/responses_adapter.py" \
    '^def _flatten_tool_namespaces\(' \
    "$PATCH_FILE_NAMESPACE"

  # Streamed tool calls keyed by the upstream index. As a list built with
  # append(), an upstream whose first tool_call delta carried index 1 landed at
  # position 0 and the next `assistant_tool_calls[index]` read raised
  # IndexError — swallowed by the broad except and surfaced as response.failed.
  # Marker is the type annotation, so a rename fails the guard loudly (patch
  # re-applied, abort if it cannot) rather than silently skipping.
  _require_fix "tool-call index keying" \
    "$repo/kiro/responses_adapter.py" \
    '^\s*assistant_tool_calls: Dict\[int' \
    "$PATCH_FILE_TOOLINDEX"

  _require_fix "pricing suffix stripping and helium rule" \
    "$repo/kiro/pricing.py" \
    '^def _strip_effort_suffixes\(' \
    "$PATCH_FILE_PRICING"

  _require_fix "telemetry normalization and OTLP fields" \
    "$repo/kiro/telemetry.py" \
    '^def canonicalize_model_name\(' \
    "$PATCH_FILE_TELEMETRY" \
    '^def _langfuse_response_ok\(' \
    '^def _redact_error_window\(' \
    '^def _redact_error_name_values\('
}

# Expand a leading ~ to $HOME and make absolute.
_expand_path() {
  local p="$1"
  # shellcheck disable=SC2088 # intentional: matching literal "~/" prefix in case patterns, not shell-expanding it
  case "$p" in
    "~") p="$HOME" ;;
    "~/"*) p="$HOME/${p#\~/}" ;;
  esac
  case "$p" in
    /*) echo "$p" ;;
    *)  echo "$PWD/$p" ;;
  esac
}

_is_git_repo() { [[ -d "$1/.git" ]] || git -C "$1" rev-parse --git-dir >/dev/null 2>&1; }

require_git() { command -v git &>/dev/null || die "git not found."; }

# Ensure $CANONICAL_DIR resolves to a kiro-gateway checkout.
# KIRO_GATEWAY_DIR (if set) is the non-interactive answer; blank prompt = clone.
resolve_build_path() {
  mkdir -p "$(dirname "$CANONICAL_DIR")"

  local answer="${KIRO_GATEWAY_DIR-__UNSET__}"
  if [[ "$answer" == "__UNSET__" ]]; then
    # `|| answer=""`: read returns non-zero on EOF (closed stdin, e.g. piped/CI
    # run without KIRO_GATEWAY_DIR). Under set -e a bare read would abort; degrade
    # to blank instead, which is the documented "clone fresh" default.
    read -rp "Path to an existing kiro-gateway checkout (blank = clone fresh): " answer || answer=""
  fi

  if [[ -n "$answer" ]]; then
    local target; target="$(_expand_path "$answer")"
    _is_git_repo "$target" || die "Not a git checkout: $target"
    if [[ -L "$CANONICAL_DIR" ]]; then
      rm -f "$CANONICAL_DIR"
    elif [[ -e "$CANONICAL_DIR" ]]; then
      die "Refusing to overwrite existing $CANONICAL_DIR — remove it or unset KIRO_GATEWAY_DIR."
    fi
    ln -s "$target" "$CANONICAL_DIR"
    local remote; remote="$(git -C "$target" remote get-url origin 2>/dev/null || true)"
    [[ "$remote" == "$FORK_REMOTE" ]] || echo "Note: $target origin is '$remote' (not $FORK_REMOTE) — using it anyway." >&2
    echo "Linked $CANONICAL_DIR -> $target"
    return 0
  fi

  if _is_git_repo "$CANONICAL_DIR"; then
    echo "Using existing clone at $CANONICAL_DIR"
    return 0
  fi
  if [[ -e "$CANONICAL_DIR" && ! -L "$CANONICAL_DIR" ]]; then
    die "Refusing to overwrite existing $CANONICAL_DIR — remove it first."
  fi
  require_git
  echo "Cloning $FORK_REMOTE -> $CANONICAL_DIR"
  git clone "$FORK_REMOTE" "$CANONICAL_DIR"
}

image_exists() { docker image inspect "kiro-gateway:$1" >/dev/null 2>&1; }

build_image() {
  local repo; repo="$(build_path)"
  # `|| true`: git rev-parse exits non-zero on a repo with no commits or a
  # corrupt/shallow .git; a bare assignment would abort under set -e before the
  # die-guard below can produce a clear message.
  local sha; sha="$(git -C "$repo" rev-parse --short HEAD 2>/dev/null || true)"
  [[ -n "$sha" ]] || die "Could not resolve git SHA in $repo"
  docker build -t "kiro-gateway:$sha" "$repo" >&2
  echo "$sha"
}

# Non-root container user (uid 999) writes usage.jsonl and debug logs here. Keep the
# directory private (0700); widen it only when the daemon does not map ownership
# (native Linux Docker) and the probe shows the container user cannot write.
prepare_logs_dir() {
  local sha="$1" dir="$HOME/kiro-gateway-logs"
  mkdir -p "$dir"; chmod 700 "$dir"
  if ! docker run --rm -v "$dir:/probe" --entrypoint sh "kiro-gateway:$sha" -c 'touch /probe/.w && rm -f /probe/.w' >/dev/null 2>&1; then
    chmod 777 "$dir"
    echo "  Note: container user cannot write to a private $dir on this Docker host; widened to 0777." >&2
  fi
}

start_container() {
  local sha="$1"
  local data_dir; data_dir=$(kiro_data_dir)
  [[ -d "$data_dir" ]] || die "kiro data dir not found: $data_dir. Run Kiro CLI once, then retry."
  prepare_logs_dir "$sha" || return 1
  local catalog_mount=()
  if [[ -f "$CATALOG_FILE" ]]; then
    catalog_mount=(-v "$CATALOG_FILE:/app/catalog.json:ro")
  fi
  docker run -d \
    --name "$CONTAINER_NAME" \
    --restart unless-stopped \
    --add-host=host.docker.internal:host-gateway \
    -p "${HOST_PORT}:${CONTAINER_PORT}" \
    --env-file "$HOME/.env.kiro-gateway" \
    -v "${data_dir}:${CONTAINER_KIRO_DIR}:ro" \
    -v "$HOME/kiro-gateway-logs:/app/debug_logs" \
    "${catalog_mount[@]+"${catalog_mount[@]}"}" \
    "kiro-gateway:$sha" \
    python main.py || return 1
  echo "Started $CONTAINER_NAME (kiro-gateway:$sha)"
}

# ---------------------------------------------------------------------------
# subcommands
# ---------------------------------------------------------------------------

read_proxy_key() {
  local k
  k="$("$AGENT_CRED" get kiro-gateway proxy-key 2>/dev/null || true)"
  if [[ -n "$k" ]]; then
    printf '%s' "$k"
  elif [[ -n "${KIRO_PROXY_KEY:-}" ]]; then
    printf '%s' "$KIRO_PROXY_KEY"
  fi
}

render_env_file() {
  # `|| true`: security exits 44 when the item is absent (empty keychain on a
  # fresh host). A bare assignment would inherit that under set -e and abort
  # BEFORE the store-and-retry fallback below can run, defeating bootstrap.
  local key; key="$(read_proxy_key || true)"
  [[ -n "$key" ]] || { store_proxy_key >/dev/null; key="$(read_proxy_key || true)"; }
  # Fail loud rather than write PROXY_API_KEY= and start an unauthenticated
  # gateway (no keychain tool, or store failed).
  [[ -n "$key" ]] || die "No proxy key available (keychain empty and no keychain tool) — cannot render ~/.env.kiro-gateway."
  # Container path, not host path: the DB is read from inside the container,
  # where kiro_data_dir is mounted at CONTAINER_KIRO_DIR (see start_container).
  local db="${CONTAINER_KIRO_DIR}/data.sqlite3"
  local envf="$HOME/.env.kiro-gateway"
  # Values are UNQUOTED: docker --env-file does NOT strip quotes, so a quoted
  # value would reach the container with literal double-quotes embedded
  # (breaking auth and the DB path). --env-file reads the whole post-`=` line
  # verbatim, so spaces in the DB path (…/Application Support/…) are preserved.
  # FIRST_TOKEN_TIMEOUT: gateway default (15) 500s high-effort/large-prompt
  # calls (e.g. Claude Code subagents) before first token; 240 covers slow
  # replies and stays below STREAMING_READ_TIMEOUT (600).
  # SQLITE_READONLY: the kiro-cli data dir is bind-mounted :ro (see
  # start_container), so the gateway's post-refresh write-back to that DB can
  # never succeed. Left unset, every refresh logs two WARNINGs whose text
  # ("no matching keys found") misdescribes the cause: the keys DO match, but
  # the UPDATE is rejected and the error is swallowed. Setting this skips the
  # write-back before it opens the DB. Upstream default is false.
  # FAKE_REASONING=false: the gateway injects a <thinking_mode> prompt block into
  # every request. Since 2026-10-05 Kiro answers it with a REASONING_EXTRACTION
  # refusal (Sonnet always, Opus once tool history is present), which the
  # gateway passes on as an empty 200 reply. Upstream default is enabled.
  # umask scoped to a subshell so it doesn't leak to the rest of the script.
  ( umask 077
    tmpf=$(mktemp "${envf}.XXXXXX")
    trap 'rm -f "${tmpf:-}"' EXIT
    printf 'PROXY_API_KEY=%s\nKIRO_CLI_DB_FILE=%s\nFIRST_TOKEN_TIMEOUT=240\nSTREAMING_READ_TIMEOUT=600\nSQLITE_READONLY=true\nFAKE_REASONING=false\nWEB_SEARCH_ENABLED=false\nDEFAULT_MAX_INPUT_TOKENS=1000000\n' "$key" "$db" > "$tmpf"
    if [[ -f "$CATALOG_FILE" ]]; then
      printf 'PRICING_CATALOG_FILE=/app/catalog.json\n' >> "$tmpf"
    fi
    local lf_env="${LANGFUSE_ENV_FILE:-$HOME/.pi/agent/langfuse.env}"
    if [[ -f "$lf_env" ]]; then
      local lf_host lf_pk lf_sk lf_cf_id lf_cf_secret lf_mode lf_skip
      lf_host=$(awk -F= '/^LANGFUSE_HOST=/{sub(/^[^=]*=/,""); gsub(/^["'\'']|["'\'']$/,""); print; exit}' "$lf_env")
      lf_pk=$(awk -F= '/^LANGFUSE_PUBLIC_KEY=/{sub(/^[^=]*=/,""); gsub(/^["'\'']|["'\'']$/,""); print; exit}' "$lf_env")
      lf_sk=$(awk -F= '/^LANGFUSE_SECRET_KEY=/{sub(/^[^=]*=/,""); gsub(/^["'\'']|["'\'']$/,""); print; exit}' "$lf_env")
      lf_cf_id=$(awk -F= '/^CF_ACCESS_CLIENT_ID=/{sub(/^[^=]*=/,""); gsub(/^["'\'']|["'\'']$/,""); print; exit}' "$lf_env")
      lf_cf_secret=$(awk -F= '/^CF_ACCESS_CLIENT_SECRET=/{sub(/^[^=]*=/,""); gsub(/^["'\'']|["'\'']$/,""); print; exit}' "$lf_env")
      lf_mode=$(awk -F= '/^LANGFUSE_API_MODE=/{sub(/^[^=]*=/,""); gsub(/^["'\'']|["'\'']$/,""); print; exit}' "$lf_env")
      if [[ -n "${LANGFUSE_SKIP_CLIENTS+x}" ]]; then
        lf_skip="$LANGFUSE_SKIP_CLIENTS"
      elif grep -q '^LANGFUSE_SKIP_CLIENTS=' "$lf_env"; then
        lf_skip=$(awk -F= '/^LANGFUSE_SKIP_CLIENTS=/{sub(/^[^=]*=/,""); if ((substr($0,1,1)=="\"" && substr($0,length($0),1)=="\"") || (substr($0,1,1)=="'"'"'" && substr($0,length($0),1)=="'"'"'")) $0=substr($0,2,length($0)-2); print; exit}' "$lf_env")
      else
        lf_skip="pi,claude-cli,codex,health-probe"
      fi
      case "$lf_skip" in
        *$'\n'*|*$'\r'*) die "LANGFUSE_SKIP_CLIENTS must not contain newlines" ;;
      esac
      if [[ -n "$lf_host" && -n "$lf_pk" && -n "$lf_sk" ]]; then
        lf_host="${lf_host/localhost/host.docker.internal}"
        lf_host="${lf_host/127.0.0.1/host.docker.internal}"
        printf 'LANGFUSE_HOST=%s\nLANGFUSE_PUBLIC_KEY=%s\nLANGFUSE_SECRET_KEY=%s\nLANGFUSE_SKIP_CLIENTS=%s\n' \
          "$lf_host" "$lf_pk" "$lf_sk" "$lf_skip" >> "$tmpf"
        if [[ -n "$lf_cf_id" && -n "$lf_cf_secret" ]]; then
          printf 'CF_ACCESS_CLIENT_ID=%s\nCF_ACCESS_CLIENT_SECRET=%s\n' "$lf_cf_id" "$lf_cf_secret" >> "$tmpf"
        fi
        if [[ -n "$lf_mode" ]]; then
          printf 'LANGFUSE_API_MODE=%s\n' "$lf_mode" >> "$tmpf"
        fi
      fi
    fi
    mv -f "$tmpf" "$envf" )
  chmod 600 "$envf"
  echo "Rendered $envf (chmod 600)"
  sync_hermes_env_key "$key"
}

# Hermes's gateway service runs scheduled jobs under launchd, which cannot read
# the login keychain the hermes-kiro alias uses, so the key is mirrored into
# Hermes's own .env (config.yaml reads it via key_env: KIRO_PROXY_KEY). Only
# touches an existing ~/.hermes; every other line is kept as-is.
sync_hermes_env_key() {
  local key="$1" henv="$HOME/.hermes/.env"
  [[ -d "$HOME/.hermes" ]] || return 0
  ( umask 077
    tmp=$(mktemp "$HOME/.hermes/.env.XXXXXX")
    { if [[ -f "$henv" ]]; then grep -v '^KIRO_PROXY_KEY=' "$henv" || true; fi
      printf 'KIRO_PROXY_KEY=%s\n' "$key"; } > "$tmp"
    mv "$tmp" "$henv" )
  chmod 600 "$henv"
  echo "Synced KIRO_PROXY_KEY into $henv (chmod 600)"
}

health_probe() {
  command -v curl &>/dev/null || { echo "curl not found — skipping health probe." >&2; return 0; }
  local key; key="$(read_proxy_key)" || true
  local model body
  model=$(catalog_model "kiro-gw:claude" "normal") || return 1
  body='{"model":"'"$model"'","max_tokens":16,"messages":[{"role":"user","content":"ping"},{"role":"system","content":"be terse"}]}'
  # Poll: the app has a blocking startup (token refresh, account init) and does
  # not bind its port for several seconds after `docker run -d` returns. Retry
  # while the connection is refused (HTTP 000), but fail FAST on any real HTTP
  # response other than 200 (e.g. 422/500 — server is up and rejecting, so
  # retrying won't help). Overridable for tests via HEALTH_PROBE_RETRIES/INTERVAL.
  local retries="${HEALTH_PROBE_RETRIES:-20}" interval="${HEALTH_PROBE_INTERVAL:-2}"
  local i code
  for (( i=1; i<=retries; i++ )); do
    # `|| true`: curl exits non-zero (7) on connection-refused while still
    # printing 000. Under `set -e` a bare assignment would inherit that exit and
    # kill the script on the first probe — before the retry loop can wait for the
    # app to bind its port. Absorb it here; the 000 case below drives the retry.
    code=$(curl -s -o /dev/null -w '%{http_code}' \
      "http://${HOST_PORT}/v1/messages" \
      -H "content-type: application/json" \
      -H "x-api-key: ${key}" \
      -H "anthropic-version: 2023-06-01" \
      -H "x-kiro-client: health-probe" \
      -d "$body" 2>/dev/null || true)
    case "$code" in
      200)
        echo "Health probe: HTTP 200 — system-role request accepted."
        return 0
        ;;
      000|000000|"")
        sleep "$interval" ;;  # not listening yet — wait and retry
      *)
        echo "Health probe FAILED: HTTP $code" >&2
        docker logs --tail 30 "$CONTAINER_NAME" 2>&1 | sed 's/^/  /' >&2 || true
        die "Gateway returned HTTP $code for a system-role request." ;;
    esac
  done
  echo "Health probe FAILED: gateway not ready after $((retries * interval))s" >&2
  docker logs --tail 30 "$CONTAINER_NAME" 2>&1 | sed 's/^/  /' >&2 || true
  die "Gateway did not become ready (no HTTP 200 within timeout)."
}

cmd_status() {
  local codex_rc; codex_rc=$(rc_file_path)
  if grep -q "alias codex-kiro=.*model_provider=kiro" "$codex_rc" 2>/dev/null; then
    echo "Codex:      configured (codex-kiro alias in $codex_rc, uses ~/.codex)"
  elif grep -q "alias codex-kiro=" "$codex_rc" 2>/dev/null; then
    echo "Codex:      OUTDATED - codex-kiro still uses ~/.codex-kiro (run setup-codex)"
  else
    echo "Codex:      not configured"
  fi
  if [[ -L "$CANONICAL_DIR" ]]; then
    echo "Build path: linked → $(readlink "$CANONICAL_DIR")"
  elif [[ -d "$CANONICAL_DIR" ]]; then
    echo "Build path: cloned ($CANONICAL_DIR)"
  else
    echo "Build path: not set up (run 'init')"
  fi
  local cur; cur=$(read_state current)
  [[ -n "$cur" ]] && echo "Image:      kiro-gateway:$cur"
  if [[ ! -f "$STATE_FILE" ]]; then
    echo "State file: no state file (run 'init' first)"
    return 0
  fi
  require_docker
  local state
  state=$(container_status)
  echo "Container:  $state"
  echo "Current:    $(read_state current)"
  local prev
  prev=$(read_state previous)
  [[ -n "$prev" ]] && echo "Previous:   $prev" || echo "Previous:   (none)"
  echo "Port:       $HOST_PORT → $CONTAINER_PORT"
}

# Idempotent bring-up. Check container state FIRST; only the absent branch
# builds a new image and writes state — so re-running init on a live container
# never rebuilds/redeploys and never records a sha that isn't actually running
# (that drift would make status/rollback trust a lie). `update` is the explicit
# rebuild+redeploy path.
cmd_init() {
  require_docker
  local state; state=$(container_status)
  case "$state" in
    running)
      echo "$CONTAINER_NAME already running (kiro-gateway:$(read_state current)). Use 'update' to rebuild+redeploy."
      return 0
      ;;
    exited|created|paused)
      echo "Restarting existing container (image unchanged)..."
      docker start "$CONTAINER_NAME"
      ;;
    absent)
      resolve_build_path
      fix_guard
      render_env_file
      local sha; sha="$(build_image)"
      start_container "$sha"
      # Rotate the image we just displaced into 'previous', matching cmd_update.
      # Passing read_state previous here instead would carry the stale previous
      # forward and drop the displaced sha — and since --env-file binds at
      # create time, stop+rm+init is the deploy path in practice, so rollback
      # never got a target. Only rotate on a sha CHANGE: a re-init that rebuilds
      # the same sha must not set previous=current, which would aim rollback at
      # the running image.
      local displaced; displaced=$(read_state current)
      if [[ -n "$displaced" && "$displaced" != "$sha" ]]; then
        write_state "$sha" "$displaced"
      else
        write_state "$sha" "$(read_state previous)"
      fi
      ;;
    *) die "Unexpected container state: $state" ;;
  esac
  [[ "${SKIP_HEALTH_PROBE:-0}" == "1" ]] || health_probe
}

cmd_uninstall() {
  require_docker
  if [[ "$(container_status)" != "absent" ]]; then
    docker stop "$CONTAINER_NAME" >/dev/null 2>&1 || true
    docker rm "$CONTAINER_NAME" >/dev/null
  fi
  local image
  while IFS= read -r image; do
    [[ -n "$image" ]] && { docker rmi "$image" >/dev/null 2>&1 || true; }
  done < <(docker images --format '{{.Repository}}:{{.Tag}}' | grep '^kiro-gateway:' || true)
  rm -f "$HOME/.env.kiro-gateway" "$STATE_FILE" "$HOME/.kiro-gateway-proxy-key.sh"
  echo "Removed container, images, env file and state."
  echo "Kept (remove manually if unwanted): the credential kiro-gateway/proxy-key (remove it with: agent-cred delete kiro-gateway proxy-key),"
  echo "  shell aliases (claude-kiro/codex-kiro/hermes-kiro), ~/kiro-gateway-logs, ~/.hermes/.env key."
}

# Return 0 iff $patch is already committed in $repo's HEAD.
_patch_in_head() {
  local repo="$1" patch="$2"
  shift 2
  case "$patch" in
    /*) ;;
    *)  patch="$PWD/$patch" ;;
  esac
  (
    tmp="$(mktemp -d)"
    trap 'rm -rf "${tmp:-}"' EXIT
    local f
    for f in "$@"; do
      mkdir -p "$tmp/$(dirname "$f")"
      git -C "$repo" show "HEAD:$f" > "$tmp/$f" 2>/dev/null || exit 1
    done
    ( cd "$tmp" && git apply -R --check "$patch" >/dev/null 2>&1 )
  )
}

# Fast-forward $repo cleanly even when fix_guard previously applied tracked
# patches to the working tree or global git config sets pull.rebase=true.
# Only tracked patches present solely as unstaged working-tree edits (not in
# HEAD and without staged changes) are unwound before pull; any pull failure
# restores every unwound patch before aborting.
_pull_repo_ff() {
  local repo="$1"
  local patches=(
    "$PATCH_FILE_TELEMETRY"
    "$PATCH_FILE_PRICING"
    "$PATCH_FILE_TOOLINDEX"
    "$PATCH_FILE_NAMESPACE"
    "$PATCH_FILE"
  )
  local unwound=()
  local patch f
  for patch in "${patches[@]}"; do
    [[ -f "$patch" ]] || continue
    case "$patch" in
      /*) ;;
      *)  patch="$PWD/$patch" ;;
    esac
    local files=()
    while IFS= read -r f; do
      [[ -n "$f" ]] && files+=("$f")
    done < <(git -C "$repo" -c core.quotePath=false apply --numstat "$patch" 2>/dev/null | cut -f3- || true)
    [[ ${#files[@]} -gt 0 ]] || continue
    ! git -C "$repo" diff --quiet -- "${files[@]}" 2>/dev/null || continue
    git -C "$repo" diff --cached --quiet -- "${files[@]}" 2>/dev/null || continue
    if _patch_in_head "$repo" "$patch" "${files[@]}"; then
      continue
    fi
    if git -C "$repo" apply -R --check "$patch" >/dev/null 2>&1; then
      if ! git -C "$repo" apply -R "$patch"; then
        local j
        for (( j=${#unwound[@]}-1; j>=0; j-- )); do
          git -C "$repo" apply "${unwound[$j]}" >/dev/null 2>&1 || true
        done
        die "Failed to unwind tracked patch $patch before git pull"
      fi
      unwound+=("$patch")
    fi
  done

  if ! git -C "$repo" pull --no-rebase --ff-only >&2; then
    local i
    for (( i=${#unwound[@]}-1; i>=0; i-- )); do
      git -C "$repo" apply "${unwound[$i]}" >/dev/null 2>&1 || true
    done
    die "git pull failed in $repo"
  fi
}

cmd_update() {
  require_docker
  resolve_build_path
  local repo; repo="$(build_path)"
  _pull_repo_ff "$repo"
  fix_guard
  local env_before="" env_backup=""
  if [[ -f "$HOME/.env.kiro-gateway" ]]; then
    env_before="$(cksum < "$HOME/.env.kiro-gateway")"
    env_backup="$(mktemp "${TMPDIR:-/tmp}/kiro-env.XXXXXX")"
    cp -p "$HOME/.env.kiro-gateway" "$env_backup"
  fi
  render_env_file
  local env_after; env_after="$(cksum < "$HOME/.env.kiro-gateway")"
  local new_sha; new_sha="$(build_image)"
  local current; current=$(read_state current)
  # --env-file is read at container creation, so a changed env (Langfuse switch,
  # rotated key) needs a recreate even when the image SHA is unchanged.
  if [[ "$new_sha" == "$current" ]] && image_exists "$new_sha" && [[ "$env_before" == "$env_after" ]]; then
    echo "Already up to date: kiro-gateway:$new_sha"; return 0
  fi
  if [[ "$(container_status)" != "absent" ]]; then
    docker stop "$CONTAINER_NAME"; docker rm "$CONTAINER_NAME"
  fi
  # The subshell keeps die() from exiting the script, so a failed start or probe can restore the old gateway.
  if ! ( start_container "$new_sha" && { [[ "${SKIP_HEALTH_PROBE:-0}" == "1" ]] || health_probe; } ); then
    docker rm -f "$CONTAINER_NAME" >/dev/null 2>&1 || true
    if [[ -n "${current:-}" ]] && image_exists "$current"; then
      echo "Update to kiro-gateway:$new_sha failed; restoring kiro-gateway:$current" >&2
      [[ -n "$env_backup" ]] && cp -p "$env_backup" "$HOME/.env.kiro-gateway"
      start_container "$current" >&2 || echo "WARNING: could not restart kiro-gateway:$current" >&2
    fi
    [[ -n "$env_backup" ]] && rm -f "$env_backup"
    die "update failed; state left at ${current:-<none>}"
  fi
  [[ -n "$env_backup" ]] && rm -f "$env_backup"
  write_state "$new_sha" "${current:-}"
}

cmd_setup_alias() {
  local rc; rc=$(rc_file_path)
  local read_cmd; read_cmd=$(store_proxy_key)
  local claude_normal claude_better
  claude_normal=$(catalog_model "kiro-gw:claude" "normal") || return 1
  claude_better=$(catalog_model "kiro-gw:claude" "better") || return 1
  write_managed_line "$rc" "claude-kiro" \
    "alias claude-kiro='ANTHROPIC_BASE_URL=http://localhost:7788 ANTHROPIC_MODEL=${claude_normal} ANTHROPIC_DEFAULT_OPUS_MODEL=${claude_better} ANTHROPIC_DEFAULT_SONNET_MODEL=${claude_normal} ANTHROPIC_DEFAULT_HAIKU_MODEL=${claude_normal} CLAUDE_AUTOCOMPACT_PCT_OVERRIDE=70 ANTHROPIC_API_KEY=${read_cmd} claude --disallowedTools WebSearch'"
  write_managed_line "$rc" "hermes-kiro" \
    "alias hermes-kiro='ANTHROPIC_BASE_URL=http://localhost:7788 ANTHROPIC_API_KEY=${read_cmd} hermes --provider anthropic --model ${claude_normal}'"
  echo "Reconciled claude-kiro/hermes-kiro in $rc. Activate: source $rc"
  # An alias is expanded from the copy a shell loaded at startup, so shells and
  # tmux panes opened earlier keep sending the old model until they re-source.
  # A pane left on the old claude-sonnet-5 pin kept failing with HTTP 400 for
  # days after this file was fixed (2026-10-07).
  echo "Shells already open keep the old aliases until you run: source $rc (in each tmux pane too)"
}

# Like claude-kiro: plain codex on the normal ~/.codex home, with the gateway
# passed as -c overrides. A separate CODEX_HOME hid every rule, hook and skill
# installed into ~/.codex.
cmd_setup_codex() {
  local rc; rc=$(rc_file_path)
  local read_cmd; read_cmd=$(store_proxy_key)
  local codex_normal
  codex_normal=$(catalog_model "kiro-gw:gpt" "normal") || return 1
  write_managed_line "$rc" "codex-kiro" \
    "alias codex-kiro='KIRO_PROXY_KEY=${read_cmd} codex -c model_provider=kiro -c model_providers.kiro.name=Kiro -c model_providers.kiro.base_url=http://localhost:7788/v1 -c model_providers.kiro.env_key=KIRO_PROXY_KEY -c model_providers.kiro.wire_api=responses -c model=${codex_normal} -c model_reasoning_effort=medium -c model_context_window=1000000 -c model_auto_compact_token_limit=700000'"
  if [[ -d "$HOME/.codex-kiro" ]]; then
    echo "Note: $HOME/.codex-kiro is no longer used; codex-kiro now runs on ~/.codex. Remove it once its session history is not needed." >&2
  fi
  command -v codex &>/dev/null || echo "Note: codex not found. Install: npm i -g @openai/codex"
  echo "Reconciled codex-kiro in $rc. Activate: source $rc"
}

# Never deletes a codex home: codex-kiro shares ~/.codex with plain codex.
cmd_remove_codex() {
  local rc; rc=$(rc_file_path)
  remove_managed_line "$rc" "codex-kiro"
  echo "Removed codex-kiro from $rc"
}

cmd_rollback() {
  local previous; previous=$(read_state previous)
  [[ -n "$previous" ]] || die "no previous version recorded. Rollback requires at least one prior update."
  require_docker
  image_exists "$previous" || die "previous image kiro-gateway:$previous not present on this host — cannot roll back."
  local current; current=$(read_state current)
  echo "Rolling back: $current -> $previous"
  if [[ "$(container_status)" != "absent" ]]; then
    docker stop "$CONTAINER_NAME"; docker rm "$CONTAINER_NAME"
  fi
  start_container "$previous"
  write_state "$previous" "$current"
}

# ---------------------------------------------------------------------------
# dispatch
# ---------------------------------------------------------------------------

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  case "${1:-}" in
    init)          cmd_init ;;
    update)        cmd_update ;;
    rollback)      cmd_rollback ;;
    status)        cmd_status ;;
    stop)          require_docker; docker stop "$CONTAINER_NAME" ;;
    start)         require_docker; docker start "$CONTAINER_NAME" ;;
    uninstall)     cmd_uninstall ;;
    setup-alias)   cmd_setup_alias ;;
    setup-codex)   cmd_setup_codex ;;
    remove-codex)  cmd_remove_codex ;;
    __resolve_build_path) resolve_build_path ;;
    __fix_guard)   fix_guard ;;
    __render_env)  render_env_file ;;
    __health_probe) health_probe ;;
    *)             die "Unknown subcommand: '${1:-}'. Use: init | update | rollback | status | start | stop | uninstall | setup-alias | setup-codex | remove-codex" ;;

  esac
fi
