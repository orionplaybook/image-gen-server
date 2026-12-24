#!/bin/bash
# Upgrades are explicit. Nothing here runs on a schedule.
#
#   scripts/upgrade.sh --check            list pinned packages that have newer releases (changes nothing)
#   scripts/upgrade.sh                    apply the current uv.lock (after `git pull` or an edited pin),
#                                         fetch any new models, restart (when it runs), check health
#
# uv.lock and models.lock.json are local to this machine, never committed.
# To move a pin: edit the version in pyproject.toml, run `.tools/bin/uv lock` (or
# `uv lock --upgrade-package mflux`), review the uv.lock change, run tests, then this script.
# Roll back: copy the files back from your own copy and run this script again. After a
# `imagectl update`, use `imagectl update --back`.
set -euo pipefail
source "$(dirname "$0")/common.sh"
UV="$(uv_bin)"
cd "$PROJECT"

if [ "${1:-}" = "--check" ]; then
  "$UV" pip list --outdated --python "$PROJECT/.venv/bin/python" 2>/dev/null \
    | grep -iE '^(Package|-|mlx|mflux|mcp|pillow|fastapi|uvicorn|starlette|transformers|torch|huggingface|python-multipart)' || true
  exit 0
fi

lock_project
ensure_locks 7
say "Applying uv.lock"
sync_env
"$PROJECT/.venv/bin/image-server" --check-config
say "Models:"
"$PROJECT/.venv/bin/image-server" --prefetch
if [ -f "$PLIST" ] && ! launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then
  say "The server was stopped, and stays stopped. To start it: ./imagectl start"
  exit 0
fi
"$PROJECT/scripts/image-server.sh" restart
"$PROJECT/scripts/health-check.sh"
