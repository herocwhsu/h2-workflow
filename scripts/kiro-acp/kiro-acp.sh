#!/usr/bin/env bash
# Manage side-by-side ACP-compliant Kiro Gateway (ankitcharolia/kiro-gateway) on 127.0.0.1:7789
# for A/B comparison against the primary HTTP gateway on 127.0.0.1:7788.
#
# Usage:
#   kiro-acp.sh install|init  # clone repo, sync env via uv, render ~/.env.kiro-acp (chmod 600), start
#   kiro-acp.sh start         # start background server on 127.0.0.1:7789
#   kiro-acp.sh stop          # stop background server
#   kiro-acp.sh status        # show PID and /health probe
#   kiro-acp.sh update        # git pull + sync deps + restart
#   kiro-acp.sh uninstall     # stop server and remove ~/.pi/agent/kiro-acp, ~/.env.kiro-acp, pid & log

set -euo pipefail

AGENT_DIR="${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}"
REPO_URL="${KIRO_ACP_REPO_URL:-https://github.com/ankitcharolia/kiro-gateway.git}"
REPO_DIR="${KIRO_ACP_REPO_DIR:-$AGENT_DIR/kiro-acp}"
ENV_FILE="${KIRO_ACP_ENV_FILE:-$HOME/.env.kiro-acp}"
PID_FILE="$AGENT_DIR/kiro-acp.pid"
LOG_FILE="$AGENT_DIR/kiro-acp.log"
PORT="${KIRO_ACP_PORT:-7789}"
HOST="127.0.0.1"

read_proxy_key() {
  if [[ -n "${KIRO_ACP_API_KEY:-}" ]]; then
    printf '%s' "$KIRO_ACP_API_KEY"
    return 0
  fi
  if [[ -n "${KIRO_PROXY_KEY:-}" ]]; then
    printf '%s' "$KIRO_PROXY_KEY"
    return 0
  fi
  local k=""
  if command -v security >/dev/null 2>&1; then
    k="$(security find-generic-password -s "agent-skills-setup:kiro-gateway" -a "proxy-key" -w 2>/dev/null || true)"
  elif command -v secret-tool >/dev/null 2>&1; then
    k="$(secret-tool lookup service "agent-skills-setup:kiro-gateway" username "proxy-key" 2>/dev/null || true)"
  fi
  if [[ -n "$k" ]]; then
    printf '%s' "$k"
    return 0
  fi
  echo "error: set KIRO_ACP_API_KEY or KIRO_PROXY_KEY (or store key in macOS Keychain)" >&2
  return 1
}

render_env() {
  local key
  key="$(read_proxy_key)"
  ( umask 077
    cat <<EOF > "$ENV_FILE"
KIRO_GATEWAY_API_KEY=$key
KIRO_CLI_PATH=$(command -v kiro-cli || echo kiro-cli)
SERVER_HOST=$HOST
SERVER_PORT=$PORT
COMPLIANCE_MODE=true
ACP_TRUST_TOOLS=${ACP_TRUST_TOOLS:-false}
ACP_SURFACE_TOOL_CALLS=false
ACP_SURFACE_THINKING=true
ACP_TIMEOUT=${ACP_TIMEOUT:-1200}
MODEL_VALIDATION=warn
EOF
  )
  chmod 600 "$ENV_FILE"
  echo "Rendered $ENV_FILE (chmod 600, host=$HOST:$PORT, ACP_TRUST_TOOLS=${ACP_TRUST_TOOLS:-false})"
}

ensure_repo() {
  if [[ ! -d "$REPO_DIR/.git" ]]; then
    mkdir -p "$(dirname "$REPO_DIR")"
    git clone --depth 1 "$REPO_URL" "$REPO_DIR"
  fi
  if command -v uv >/dev/null 2>&1; then
    (cd "$REPO_DIR" && uv sync)
  else
    echo "error: 'uv' is required to run ankitcharolia/kiro-gateway (Python 3.14+); install via: brew install uv" >&2
    return 1
  fi
}

is_running() {
  local pid
  [[ -f "$PID_FILE" ]] || return 1
  pid="$(cat "$PID_FILE" 2>/dev/null)"
  [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null || return 1
  # A reused PID must not count as ours: require the uv/main.py command line.
  ps -p "$pid" -o command= 2>/dev/null | grep -q "main.py" || { rm -f "$PID_FILE"; return 1; }
}

cmd_start() {
  if is_running; then
    echo "kiro-acp already running (pid=$(cat "$PID_FILE"), http://$HOST:$PORT)"
    return 0
  fi
  [[ -d "$REPO_DIR" ]] || { echo "error: $REPO_DIR not found; run 'kiro-acp.sh init' first" >&2; return 1; }
  [[ -f "$ENV_FILE" ]] || render_env
  command -v uv >/dev/null 2>&1 || { echo "error: 'uv' not found; install via: brew install uv" >&2; return 1; }

  # Link env file safely without exposing secrets in process argv
  ( umask 077; cp "$ENV_FILE" "$REPO_DIR/.env"; chmod 600 "$REPO_DIR/.env" )
  (
    cd "$REPO_DIR"
    nohup uv run main.py > "$LOG_FILE" 2>&1 &
    echo $! > "$PID_FILE"
  )
  for _ in $(seq 1 60); do
    if curl -sf "http://$HOST:$PORT/health" >/dev/null 2>&1; then
      echo "Started kiro-acp (pid=$(cat "$PID_FILE"), http://$HOST:$PORT)"
      return 0
    fi
    sleep 0.5
  done
  echo "error: kiro-acp did not pass /health on http://$HOST:$PORT (check $LOG_FILE)" >&2
  cmd_stop >/dev/null 2>&1 || true
  return 1
}

cmd_stop() {
  if is_running; then
    local pid
    pid="$(cat "$PID_FILE")"
    pkill -P "$pid" 2>/dev/null || true
    kill "$pid" 2>/dev/null || true
    rm -f "$PID_FILE"
    echo "Stopped kiro-acp (pid=$pid)"
  else
    rm -f "$PID_FILE"
    echo "kiro-acp not running"
  fi
}

cmd_uninstall() {
  cmd_stop
  case "$REPO_DIR" in
    "$AGENT_DIR"/*) ;;
    *) [[ "${KIRO_ACP_FORCE:-0}" == "1" && -d "$REPO_DIR/.git" ]] || {
         echo "error: refusing to remove $REPO_DIR (outside $AGENT_DIR); set KIRO_ACP_FORCE=1 to override" >&2
         return 1
       } ;;
  esac
  rm -rf "$REPO_DIR"
  rm -f "$ENV_FILE" "$PID_FILE" "$LOG_FILE"
  echo "Uninstalled kiro-acp (removed $REPO_DIR, $ENV_FILE, $LOG_FILE)"
}

cmd_status() {
  if is_running; then
    local pid health
    pid="$(cat "$PID_FILE")"
    health="$(curl -sf "http://$HOST:$PORT/health" 2>/dev/null || echo 'unreachable')"
    echo "kiro-acp: running (pid=$pid, http://$HOST:$PORT) health=$health"
  else
    echo "kiro-acp: stopped (http://$HOST:$PORT)"
  fi
}

case "${1:-status}" in
  install|init)
    ensure_repo
    render_env
    cmd_start
    ;;
  start)     cmd_start ;;
  stop)      cmd_stop ;;
  status)    cmd_status ;;
  uninstall) cmd_uninstall ;;
  update)
    [[ -d "$REPO_DIR/.git" ]] || { echo "error: not installed; run 'kiro-acp.sh install'" >&2; exit 1; }
    (cd "$REPO_DIR" && git pull --ff-only)
    ensure_repo
    cmd_stop
    render_env
    cmd_start
    ;;
  -h|--help|help)
    sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'
    ;;
  *)
    echo "Usage: kiro-acp.sh {install|init|start|stop|status|update|uninstall}" >&2
    exit 2
    ;;
esac
