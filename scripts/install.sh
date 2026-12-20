#!/bin/bash
# Install image-server as a launchd user agent (starts at login, restarted if it dies).
#
#   scripts/install.sh                   set up the environment, fetch models, start
#   scripts/install.sh --no-start        set everything up but leave the agent unloaded
#   scripts/install.sh --cooldown-days N cooling-off for locks created here (default 7)
#
# uv.lock and models.lock.json are local to this machine (never committed). An existing lock is
# used as is. A missing one is created here: packages resolved to releases at least N days old
# (uv lock --exclude-newer), each model pinned to its newest commit at least N days old, the same
# cooling-off that `imagectl update` applies. An installation from before the lock files left git
# gets back the versions it was using (see ensure_locks in common.sh).
#
# Needs: an Apple Silicon Mac. Installs nothing system-wide: uv, Python and the virtualenv stay in this folder; the agent plist goes to
# ~/Library/LaunchAgents. Safe to re-run.
set -euo pipefail
source "$(dirname "$0")/common.sh"

START=1
COOLDOWN_DAYS=7
while [ $# -gt 0 ]; do
  case "$1" in
    --no-start) START=0; shift ;;
    --cooldown-days) [ $# -ge 2 ] || die "--cooldown-days needs a number of days"; COOLDOWN_DAYS="$2"; shift 2 ;;
    *) die "unknown option: $1" ;;
  esac
done
[[ "$COOLDOWN_DAYS" =~ ^[0-9]+$ ]] || die "--cooldown-days takes a whole number of days, got: $COOLDOWN_DAYS"

[ "$(uname -s)" = "Darwin" ] && [ "$(uname -m)" = "arm64" ] || die "Apple Silicon macOS required (MLX)"

ensure_locks "$COOLDOWN_DAYS"
say "Installing the pinned environment (uv.lock)"
sync_env
"$PROJECT/.venv/bin/image-server" --check-config

if [ -f "$PROJECT/models.lock.json" ]; then
  say "Models (downloaded on the first run, about 9 GB each):"
else
  say "No models.lock.json on this machine: pinning each model to its newest commit at least $COOLDOWN_DAYS days old (about 9 GB each on the first run):"
fi
"$PROJECT/.venv/bin/image-server" --prefetch --cooldown-days "$COOLDOWN_DAYS"

mkdir -p "$LOG_DIR" "$HOME/Library/LaunchAgents"
TOKENS="$("$PROJECT/.venv/bin/python" -c "import sys; sys.path.insert(0,'$PROJECT/src'); from imageserver.config import load_config; print(load_config().server.tokens_file)")"
mkdir -p "$(dirname "$TOKENS")" && chmod 700 "$(dirname "$TOKENS")"

cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>$PROJECT/.venv/bin/image-server</string></array>
  <key>WorkingDirectory</key><string>$PROJECT</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
    <key>HF_HUB_OFFLINE</key><string>1</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>ProcessType</key><string>Interactive</string>
  <key>StandardOutPath</key><string>$LOG_DIR/launchd.log</string>
  <key>StandardErrorPath</key><string>$LOG_DIR/launchd.log</string>
</dict>
</plist>
EOF
plutil -lint "$PLIST" >/dev/null
say "Wrote $PLIST"

if [ "$START" -eq 1 ]; then
  stop_agent || true  # not running: fine
  launchctl bootstrap "gui/$(id -u)" "$PLIST"
  say "Started $LABEL; waiting for it to answer..."
  wait_healthy 60 || die "not healthy after a minute; see $LOG_DIR/image-server.log and $LOG_DIR/launchd.log"
fi
say
say "Next: create a token per consumer, e.g.  $PROJECT/.venv/bin/image-tokens add my-agent"
