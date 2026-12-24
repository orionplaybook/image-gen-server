# Shared settings for the scripts in this folder. Sourced, not run.
# Everything the service needs lives in this project folder: uv (.tools), Python (.python),
# the virtualenv (.venv) and uv's cache (.uv-cache). Models go to the Hugging Face cache
# (~/.cache/huggingface), shared with other tools that use it.

PROJECT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LABEL="${IMAGE_SERVER_LABEL:-local.image-server}"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG_DIR="${IMAGE_SERVER_LOG_DIR:-$HOME/Library/Logs/image-server}"
# uv and Python: the versions here, or the newer ones `imagectl update` has moved this machine to
# (runtime.lock, machine-local). A Python pin for another minor version than pyproject.toml's is ignored.
runtime_pin() { sed -n "s/^$1=\([0-9.]*\)\$/\1/p" "$PROJECT/runtime.lock" 2>/dev/null | head -1 || true; }
UV_VERSION="$(printf '%s\n' 0.14.0 "$(runtime_pin uv)" | sort -V | tail -1)"
PYTHON_MINOR="$(sed -n 's/^requires-python = "==\([0-9]*\.[0-9]*\)\.\*".*/\1/p' "$PROJECT/pyproject.toml" 2>/dev/null || true)"
PYTHON_PIN="$(runtime_pin python)"
if [ -n "$PYTHON_PIN" ] && [ "${PYTHON_PIN%.*}" = "$PYTHON_MINOR" ]; then export UV_PYTHON="$PYTHON_PIN"; fi
export UV_PYTHON_INSTALL_DIR="$PROJECT/.python"
export UV_CACHE_DIR="$PROJECT/.uv-cache"
export UV_PYTHON_PREFERENCE="only-managed"
export UV_PYTHON_INSTALL_BIN=0  # no python3.x links in ~/.local/bin: the Python stays in .python
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

say()  { printf '%s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
die()  { printf 'error: %s\n' "$*" >&2; exit 1; }

uv_bin() {
  # IMAGE_SERVER_UV names a uv to use as is (the tests use it for a stand-in).
  if [ -n "${IMAGE_SERVER_UV:-}" ]; then printf '%s\n' "$IMAGE_SERVER_UV"; return; fi
  # A uv already on PATH is fine if it is the pinned version; otherwise use (or create) the
  # project-local copy, installed with pip into .tools from the system Python. Nothing system-wide.
  if command -v uv >/dev/null 2>&1 && [ "$(uv --version | awk '{print $2}')" = "$UV_VERSION" ]; then
    command -v uv; return
  fi
  if [ ! -x "$PROJECT/.tools/bin/uv" ] || [ "$("$PROJECT/.tools/bin/uv" --version | awk '{print $2}')" != "$UV_VERSION" ]; then
    say "Setting up uv $UV_VERSION in $PROJECT/.tools" >&2
    /usr/bin/python3 -m venv "$PROJECT/.tools" >&2
    "$PROJECT/.tools/bin/pip" install -q --force-reinstall --disable-pip-version-check "uv==$UV_VERSION" >&2
  fi
  printf '%s\n' "$PROJECT/.tools/bin/uv"
}

# Make .venv match uv.lock and the pinned Python.
sync_env() { local uv; uv="$(uv_bin)" && (cd "$PROJECT" && "$uv" sync --frozen --all-groups --quiet); }

# One update at a time: the same lock file as `imagectl update` (an flock on the open file, held
# until this script and everything it started have ended, also when it is stopped halfway).
lock_project() {
  exec 9>>"$PROJECT/.update.lock"
  # -I: an isolated interpreter (no current folder on sys.path).
  /usr/bin/python3 -I -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)' 2>/dev/null \
    || { echo "An update, or a change to the models, is already running." >&2; exit 1; }
}

# Make sure uv.lock exists before anything installs from it (models.lock.json is created by
# `image-server --prefetch`). The lock files are machine-local; they used to be committed, so on an
# installation from before that (a .venv exists), `git pull` deleted them: put back the last
# committed version, the pins this machine was running. Otherwise (a new machine, or no history)
# resolve uv.lock from scratch, counting only releases at least $1 days old.
ensure_locks() {  # cooldown days (whole number)
  local days="${1:-7}" f sha cutoff
  for f in uv.lock models.lock.json; do
    [ -f "$PROJECT/$f" ] && continue
    [ -d "$PROJECT/.venv" ] || continue
    sha="$(git -C "$PROJECT" log -1 --format=%H --diff-filter=D -- "$f" 2>/dev/null)" || sha=""
    [ -n "$sha" ] || continue
    if git -C "$PROJECT" show "$sha^:./$f" > "$PROJECT/$f.restore" 2>/dev/null; then
      mv "$PROJECT/$f.restore" "$PROJECT/$f"
      say "Restored $f from git (${sha:0:10}^), the version this installation was using"
    else
      rm -f "$PROJECT/$f.restore"
    fi
  done
  cutoff="$(date -u -v-"${days}"d +%Y-%m-%dT%H:%M:%SZ)"
  if [ -f "$PROJECT/uv.lock" ] && ! (cd "$PROJECT" && "$(uv_bin)" lock --check --exclude-newer "$cutoff" --quiet >/dev/null 2>&1); then
    # pyproject.toml changed (a git pull) since uv.lock was made: add what it needs, keeping every
    # other pin. Otherwise `uv sync --frozen` would silently install the old set.
    say "uv.lock does not match pyproject.toml: updating it (pins kept; new packages from before $cutoff)"
    (cd "$PROJECT" && "$(uv_bin)" lock --quiet --exclude-newer "$cutoff")
  fi
  if [ ! -f "$PROJECT/uv.lock" ]; then
    say "No uv.lock on this machine: resolving packages released before $cutoff ($days-day cooling-off)"
    (cd "$PROJECT" && "$(uv_bin)" lock --quiet --exclude-newer "$cutoff")
  fi
}

# Base URL from the config (config.local.toml overrides config.toml), http or https.
server_url() {
  "$PROJECT/.venv/bin/python" - "$PROJECT" <<'PY'
import sys
sys.path.insert(0, sys.argv[1] + "/src")
from imageserver.config import base_url, load_config
print(base_url(load_config().server))
PY
}

# curl for unauthenticated local probes; -k because a local HTTPS certificate is issued for the
# Mac's name, not 127.0.0.1 (no token is ever sent by these probes).
probe() { curl -k "$@"; }

# bootout returns before launchd has let go of the agent, and a bootstrap in that moment fails with
# "5: Input/output error". So: wait until it is gone.
stop_agent() {
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || return 1
  local i
  for ((i = 0; i < 60; i++)); do
    launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || return 0
    sleep 0.5
  done
  warn "$LABEL is still stopping after 30 seconds"
}

wait_healthy() {  # seconds
  local url; url="$(server_url)"
  for _ in $(seq 1 "${1:-300}"); do
    if probe -fsS --max-time 2 "$url/health" >/dev/null 2>&1; then
      probe -fsS "$url/health"; echo; return 0
    fi
    sleep 1
  done
  return 1
}
