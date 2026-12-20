#!/bin/bash
# Upgrades are explicit. Nothing here runs on a schedule.
#
#   scripts/upgrade.sh --check            list pinned packages that have newer releases (changes nothing)
#   scripts/upgrade.sh                    apply the current uv.lock (after `git pull` or an edited pin),
#                                         fetch any new models, restart, check health
#
# uv.lock and models.lock.json are local to this machine, never committed.
# To move a pin: edit the version in pyproject.toml, run `.tools/bin/uv lock` (or
# `uv lock --upgrade-package mflux`), review the uv.lock change, run tests, then this script.
# Roll back: copy the files back from your own copy, or from the last `imagectl update` backup
# (~/Library/Logs/image-server/update-backup/), and run this script again.
set -euo pipefail
source "$(dirname "$0")/common.sh"
UV="$(uv_bin)"
cd "$PROJECT"

if [ "${1:-}" = "--check" ]; then
  "$UV" pip list --outdated --python "$PROJECT/.venv/bin/python" 2>/dev/null \
    | grep -iE '^(Package|-|mlx|mflux|mcp|pillow|fastapi|uvicorn|starlette|transformers|torch|huggingface|python-multipart)' || true
  exit 0
fi

ensure_locks 7
say "Applying uv.lock"
sync_env
"$PROJECT/.venv/bin/image-server" --check-config
say "Models:"
"$PROJECT/.venv/bin/image-server" --prefetch
"$(dirname "$0")/image-server.sh" restart
"$(dirname "$0")/health-check.sh"
