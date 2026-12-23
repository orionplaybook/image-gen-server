#!/bin/bash
# Operate the launchd agent:  scripts/image-server.sh start|stop|restart|status|logs|check
set -euo pipefail
source "$(dirname "$0")/common.sh"

domain="gui/$(id -u)"
rotate_launchd_log() {  # launchd's own stdout/stderr file only holds crash output; cap it anyway
  local f="$LOG_DIR/launchd.log"
  if [ -f "$f" ] && [ "$(stat -f %z "$f")" -gt 5242880 ]; then mv -f "$f" "$f.1"; fi
}

agent_loaded() { launchctl print "$domain/$LABEL" >/dev/null 2>&1; }

# Load the agent, or start it when it is loaded. A stop can still be finishing (launchd removes
# the agent once the server has exited), so a load that fails is tried again for 20 seconds,
# and launchctl's own words are kept for the error.
LOAD_ERROR=""
load_agent() {  # [kickstart option, -k to restart a running server]
  if agent_loaded; then
    LOAD_ERROR="$(launchctl kickstart ${1:-} "$domain/$LABEL" 2>&1)" && return 0
  fi
  for _ in $(seq 1 20); do
    LOAD_ERROR="$(launchctl bootstrap "$domain" "$PLIST" 2>&1)" && return 0
    agent_loaded && return 0  # loaded by launchd in the meantime (RunAtLoad starts it)
    sleep 1
  done
  return 1
}

# Wait for a healthy server; if the agent goes away meanwhile (a stop that was finishing took
# it), load it again.
start_and_wait() {  # [kickstart option]
  [ -f "$PLIST" ] || die "not installed; run scripts/install.sh"
  rotate_launchd_log
  load_agent "${1:-}" || die "could not load the agent: ${LOAD_ERROR:-launchctl gave no reason}"
  local url; url="$(server_url)"
  for _ in $(seq 1 300); do
    if probe -fsS --max-time 2 "$url/health" >/dev/null 2>&1; then
      probe -fsS "$url/health"; echo; return 0
    fi
    agent_loaded || load_agent || true
    sleep 1
  done
  die "not healthy after 300 s; see $LOG_DIR/image-server.log and $LOG_DIR/launchd.log${LOAD_ERROR:+ (launchctl: $LOAD_ERROR)}"
}

case "${1:-status}" in
  start)
    start_and_wait ;;
  stop)
    stop_agent && say "stopped" || say "not running" ;;
  restart)
    start_and_wait -k ;;
  status)
    launchctl print "$domain/$LABEL" 2>/dev/null | grep -E $'^\t(state|pid|last exit code|runs) =' || say "agent not loaded"
    url="$(server_url)"
    probe -fsS --max-time 3 "$url/health" && echo || say "health: not answering on $url" ;;
  logs)
    exec tail -n "${2:-50}" -F "$LOG_DIR/image-server.log" ;;
  check)
    exec "$(dirname "$0")/health-check.sh" ;;
  *)
    die "usage: $0 start|stop|restart|status|logs [n]|check" ;;
esac
