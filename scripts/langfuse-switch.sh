#!/usr/bin/env bash
# Switch active Langfuse profile (~/.pi/agent/langfuse.<name>.env -> ~/.pi/agent/langfuse.env)
# without printing secrets. Works identically on existing and new hosts.
#
# Usage:
#   langfuse-switch.sh status          # show active host & available profiles
#   langfuse-switch.sh save <name>     # save current langfuse.env as langfuse.<name>.env (chmod 600)
#   langfuse-switch.sh <name>          # activate langfuse.<name>.env -> langfuse.env (chmod 600)
#   langfuse-switch.sh test            # ping /api/public/health & /api/public/projects on active host

set -euo pipefail

AGENT_DIR="${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}"
ACTIVE="$AGENT_DIR/langfuse.env"

read_val() {
  local file="$1" key="$2"
  awk -F= -v k="$key" '$1 == k {sub(/^[^=]*=/,""); gsub(/^["'\'']|["'\'']$/,""); print; exit}' "$file"
}

validate_name() {
  local name="$1"
  if [[ ! "$name" =~ ^[A-Za-z0-9._-]+$ ]]; then
    echo "error: invalid profile name '$name' (use letters, digits, ., _, -)" >&2
    exit 2
  fi
}

cmd_status() {
  if [[ -f "$ACTIVE" ]]; then
    local host cf_id mode
    host="$(read_val "$ACTIVE" LANGFUSE_HOST || true)"
    cf_id="$(read_val "$ACTIVE" CF_ACCESS_CLIENT_ID || true)"
    mode="$(read_val "$ACTIVE" LANGFUSE_API_MODE || true)"
    echo "Active:   ${host:-<unset>} (mode=${mode:-ingestion}, cf-access=$([[ -n "$cf_id" ]] && echo on || echo off))"
  else
    echo "Active:   <not configured> ($ACTIVE missing)"
  fi
  echo "Profiles:"
  local found=0 f name h
  for f in "$AGENT_DIR"/langfuse.*.env; do
    [[ -f "$f" ]] || continue
    found=1
    name="${f##*/langfuse.}"
    name="${name%.env}"
    h="$(read_val "$f" LANGFUSE_HOST || true)"
    printf "  %-12s %s\n" "$name" "${h:-<unset>}"
  done
  [[ "$found" -eq 1 ]] || echo "  (none yet — run: langfuse-switch.sh save local)"
}

cmd_save() {
  local name="${1:-}"
  [[ -n "$name" ]] || { echo "Usage: langfuse-switch.sh save <name>" >&2; exit 2; }
  validate_name "$name"
  [[ -f "$ACTIVE" ]] || { echo "error: $ACTIVE does not exist" >&2; exit 1; }
  local dst="$AGENT_DIR/langfuse.${name}.env"
  ( umask 077; cp "$ACTIVE" "$dst" )
  chmod 600 "$dst"
  echo "Saved profile '$name' ($(read_val "$dst" LANGFUSE_HOST || echo '<unset>')) -> $dst (chmod 600)"
}

cmd_test() {
  [[ -f "$ACTIVE" ]] || { echo "error: $ACTIVE does not exist" >&2; exit 1; }
  local host pk sk cf_id cf_sec
  host="$(read_val "$ACTIVE" LANGFUSE_HOST || true)"
  host="${host%/}"
  pk="$(read_val "$ACTIVE" LANGFUSE_PUBLIC_KEY || true)"
  sk="$(read_val "$ACTIVE" LANGFUSE_SECRET_KEY || true)"
  cf_id="$(read_val "$ACTIVE" CF_ACCESS_CLIENT_ID || true)"
  cf_sec="$(read_val "$ACTIVE" CF_ACCESS_CLIENT_SECRET || true)"
  [[ -n "$host" ]] || { echo "error: LANGFUSE_HOST not set in $ACTIVE" >&2; exit 1; }

  local cf_args=()
  if [[ -n "$cf_id" && -n "$cf_sec" ]]; then
    cf_args=(-H "CF-Access-Client-Id: $cf_id" -H "CF-Access-Client-Secret: $cf_sec")
  fi

  local health_code auth_code otel_code="" mode
  mode="$(read_val "$ACTIVE" LANGFUSE_API_MODE || true)"
  health_code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 8 ${cf_args[@]+"${cf_args[@]}"} "$host/api/public/health" || echo 000)"
  auth_code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 8 -X POST -H "Content-Type: application/json" -d '{"batch":[]}' -u "$pk:$sk" ${cf_args[@]+"${cf_args[@]}"} "$host/api/public/ingestion" || echo 000)"
  local otel_part=""
  if [[ "$mode" == "otel" || "$mode" == "v4" ]]; then
    otel_code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 8 -X POST -H "Content-Type: application/json" -H "x-langfuse-ingestion-version: 4" -d '{"resourceSpans":[]}' -u "$pk:$sk" ${cf_args[@]+"${cf_args[@]}"} "$host/api/public/otel/v1/traces" || echo 000)"
    otel_part=" | otlp=HTTP $otel_code"
  fi
  echo "Langfuse test ($host, mode=${mode:-ingestion}): health=HTTP $health_code | ingest-auth=HTTP $auth_code${otel_part} | cf-access=$([[ -n "$cf_id" ]] && echo on || echo off)"
  [[ "$health_code" =~ ^2 ]] && [[ "$auth_code" =~ ^2 ]] && { [[ -z "$otel_code" ]] || [[ "$otel_code" =~ ^2 ]]; }
}

cmd_switch() {
  local name="$1"
  validate_name "$name"
  local src="$AGENT_DIR/langfuse.${name}.env"
  [[ -f "$src" ]] || { echo "error: profile not found: $src" >&2; exit 1; }
  local tmp="$AGENT_DIR/.langfuse.env.$$.tmp"
  ( umask 077; cp "$src" "$tmp" )
  chmod 600 "$tmp"
  mv -f "$tmp" "$ACTIVE"
  local host cf_id
  host="$(read_val "$ACTIVE" LANGFUSE_HOST || true)"
  cf_id="$(read_val "$ACTIVE" CF_ACCESS_CLIENT_ID || true)"
  echo "Switched Langfuse -> '$name' ($host, cf-access=$([[ -n "$cf_id" ]] && echo on || echo off))"
  echo "Next:"
  echo "  - In open Pi sessions: /langfuse reload && /langfuse ping"
  echo "  - If using kiro-gateway: bash ~/Project/pi-workflow/scripts/kiro-gateway/kiro-gateway.sh update"
}

case "${1:-status}" in
  status) cmd_status ;;
  save)   cmd_save "${2:-}" ;;
  test)   cmd_test ;;
  -h|--help|help)
    sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//'
    ;;
  *)      cmd_switch "$1" ;;
esac
