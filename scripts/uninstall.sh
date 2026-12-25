#!/bin/bash
# Remove the launchd agents (service and weekly update).
#   scripts/uninstall.sh                 stop and remove the agents; keep tokens, logs, models, venv
#   scripts/uninstall.sh --purge         also delete the venv/uv/Python in this folder, the logs,
#                                        the token file and the configured models from the HF cache
set -euo pipefail
source "$(dirname "$0")/common.sh"
NAME="Images"  # every server says the same things here: a change goes into all of them
case "$#${1:-}" in 0|1--purge) ;; *) die "unknown option: $* (only --purge)" ;; esac

HAD=0; if [ -f "$PLIST" ]; then HAD=1; fi
if stop_agent; then say "$NAME: stopped, and removed from the background services."
elif [ "$HAD" -eq 1 ]; then say "$NAME: removed from the background services (it was stopped)."
else say "$NAME: was not in the background services."; fi
rm -f "$PLIST"
# The weekly update has one name for every copy of this server: only the one that runs this copy goes.
UPDATE_LABEL="local.image-server.update"
UPDATE_PLIST="$HOME/Library/LaunchAgents/$UPDATE_LABEL.plist"
if grep -qF "<string>$PROJECT/imagectl</string>" "$UPDATE_PLIST" 2>/dev/null; then
  launchctl bootout "gui/$(id -u)/$UPDATE_LABEL" 2>/dev/null || true
  rm -f "$UPDATE_PLIST"
  say "$NAME: removed its weekly update."
fi

if [ "${1:-}" != --purge ]; then
  say "$NAME: kept its settings, tokens, logs, models and programs (.venv). --purge deletes all but the settings."
  exit 0
fi

if [ -x "$PROJECT/.venv/bin/python" ]; then
  "$PROJECT/.venv/bin/python" - "$PROJECT" <<'PY'
import sys
sys.path.insert(0, sys.argv[1] + "/src")
from huggingface_hub import scan_cache_dir
from imageserver.config import load_config
cfg = load_config()
repos = {m.repo for m in cfg.models.values()}
try:
    cache = scan_cache_dir()
    hashes = [rev.commit_hash for r in cache.repos if r.repo_id in repos for rev in r.revisions]
    if hashes:
        strategy = cache.delete_revisions(*hashes)
        print(f"deleting {len(hashes)} model revisions ({strategy.expected_freed_size_str})")
        strategy.execute()
except Exception as e:
    print(f"model cache: {e}")
tokens = cfg.server.tokens_file
if tokens.exists():
    tokens.unlink()
    print(f"deleted {tokens}")
PY
else
  warn "$NAME: its programs are gone already, so its tokens and models were not looked for and stay"
fi
rm -rf "$PROJECT/.venv" "$PROJECT/.tools" "$PROJECT/.python" "$PROJECT/.uv-cache" "$PROJECT/.previous" "$PROJECT/.previous.new" "$LOG_DIR"
say "$NAME: deleted its programs and logs; its settings stay."
say "$NAME: if Claude Code used it, remove it there too: claude mcp remove --scope user image-gen"
