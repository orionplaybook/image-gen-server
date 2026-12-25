"""imagectl: one command for everything you can do with image-server.

  imagectl status                      is it running, is a model in memory
  imagectl version                     this version, and the Orion Playbook tool contract it follows
  imagectl create "a red fox"          make an image and print where it was saved
  imagectl edit photo.jpg "at night"   change an image
  imagectl models [list]               configured models, their size and pinned version
  imagectl models discover|add|remove|unload|clean   find, add, remove and unload models
  imagectl unload                      give the model's memory back now
  imagectl tokens add|list|revoke      manage consumer tokens
  imagectl connect claude-code         give Claude Code the image tools (MCP)
  imagectl config                      what is configured
  imagectl selftest                    live check, image included
  imagectl update [--check]            update packages and models (tested, rolled back on failure)
  imagectl autoupdate enable|disable|status   weekly automatic update
  imagectl start|stop|restart|logs|check|install|upgrade|uninstall

Run `imagectl <command> --help` for the options of each command. version, status, config,
models list, discover and add, tokens list and tokens add take --json: one JSON object on standard output, for
programs (the Orion Playbook Toolkit app); messages go to standard error, a failure is
{"error": {"code", "message"}} with exit 1.

Talking to the service needs a token. imagectl uses, in order: --token, $IMAGE_SERVER_TOKEN, or
its own token, which it creates on first use (consumer "imagectl") and keeps next to the token
store, readable by you only. The server address comes from the config, or --url /
$IMAGE_SERVER_URL (for example http://other-mac:8120).
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import io
import json
import mimetypes
import re
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from . import __version__
from .config import PROJECT_DIR, load_config, warnings
from .tokens import TokenStore

CLI_CONSUMER = "imagectl"
SCRIPTS = PROJECT_DIR / "scripts"
TOOL_ID = "image"     # the id in orion-tool.json
CONTRACT = 1          # the Orion Playbook tool contract version this command follows


class CliError(Exception):
    def __init__(self, message: str, code: str = "failed"):
        super().__init__(message)
        self.code = code  # short and stable, for --json


# --- HTTP ---------------------------------------------------------------------------------

class Client:
    """Minimal HTTP client on the standard library (the service environment has no extras)."""

    def __init__(self, base_url: str, token: str | None, timeout: float = 300, cafile: str | None = None):
        self.base_url, self.token, self.timeout = base_url.rstrip("/"), token, timeout
        self.tls = None
        if self.base_url.startswith("https://") and cafile:
            import ssl
            # Trust the server's own (possibly self-signed) certificate; on loopback its name
            # will not match 127.0.0.1, which is fine for a connection that never leaves the Mac.
            self.tls = ssl.create_default_context(cafile=cafile)
            if urllib.parse.urlsplit(self.base_url).hostname in ("127.0.0.1", "::1", "localhost"):
                self.tls.check_hostname = False

    def request(self, method: str, path: str, body: bytes | None = None,
                headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
        h = dict(headers or {})
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(self.base_url + path, data=body, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self.tls) as r:
                return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
        except urllib.error.HTTPError as e:
            return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()
        except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
            raise CliError(f"cannot reach image-server at {self.base_url}: {getattr(e, 'reason', e)}\n"
                           f"  Is it running?  imagectl status") from None

    def json(self, method: str, path: str, payload: dict | None = None) -> dict:
        body = json.dumps(payload).encode() if payload is not None else None
        status, _, data = self.request(method, path, body, {"Content-Type": "application/json"} if body else None)
        check(status, data)
        return json.loads(data)


def check(status: int, data: bytes) -> None:
    if status < 400:
        return
    try:
        message = json.loads(data)["error"]["message"]
    except Exception:
        message = data.decode("utf-8", "replace")[:300]
    hint = {401: "\n  The token was refused. Check --token / $IMAGE_SERVER_TOKEN, or remove the saved "
                 "imagectl token so a new one is created."}.get(status, "")
    raise CliError(f"HTTP {status}: {message}{hint}")


def multipart(fields: dict[str, str], files: list[Path]) -> tuple[bytes, str]:
    boundary = "----imagectl" + uuid.uuid4().hex
    parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
             for k, v in fields.items()]
    for i, path in enumerate(files):
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="image[]"; filename="image-{i}"\r\n'
                     f"Content-Type: {ctype}\r\n\r\n".encode() + path.read_bytes() + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


# --- context ------------------------------------------------------------------------------

def base_url(args) -> str:
    if args.url or os.environ.get("IMAGE_SERVER_URL"):
        url = (args.url or os.environ["IMAGE_SERVER_URL"]).rstrip("/")
        return url[:-3] if url.endswith("/v1") else url
    from .config import base_url as config_base_url
    return config_base_url(_config(args).server)


def saved_token_path(args) -> Path:
    return load_config(args.config).server.tokens_file.with_name("imagectl.token")


def token_for(args) -> str:
    if args.token:
        return args.token
    if os.environ.get("IMAGE_SERVER_TOKEN"):
        return os.environ["IMAGE_SERVER_TOKEN"]
    path = saved_token_path(args)
    if path.exists():
        return path.read_text().strip()
    # First use on this Mac: create the CLI's own consumer token and keep it, private.
    store = TokenStore(load_config(args.config).server.tokens_file)
    if any(e["name"] == CLI_CONSUMER for e in store.names()):
        store.revoke(CLI_CONSUMER)  # its saved copy is gone: replace it
    token = store.add(CLI_CONSUMER)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token + "\n")
    print(f"(created imagectl's own token, consumer {CLI_CONSUMER!r}, saved in {path})", file=sys.stderr)
    return token


def client(args, auth: bool = True) -> Client:
    return Client(base_url(args), token_for(args) if auth else None, timeout=args.timeout, cafile=_cafile(args))


def _cafile(args) -> str | None:
    if args.url or os.environ.get("IMAGE_SERVER_URL"):
        return None  # another server: the system's trust store
    return _config(args).server.tls_cert or None


def run_script(name: str, *extra: str) -> int:
    command = ["/bin/bash", str(SCRIPTS / name), *extra]
    if "logs" in extra:  # becomes the script, so that stopping this command stops the log too
        sys.stdout.flush()
        os.execv(command[0], command)
    return subprocess.call(command)


# --- commands -----------------------------------------------------------------------------

def _config(args):
    """The configuration, or a CliError that says why it cannot be read (a broken tool)."""
    try:
        return load_config(args.config)
    except (OSError, ValueError, KeyError, TypeError) as e:  # tomllib's errors are ValueErrors
        raise CliError(f"The configuration cannot be read: {e}", code="config_invalid") from None


def emit(obj: dict) -> int:
    """--json: one object on standard output, nothing else."""
    print(json.dumps(obj, ensure_ascii=False))
    return 0


def _agent(label: str) -> tuple[str, dict[str, str]]:
    """The launchd agent: ("loaded" | "not_loaded" | "unknown", its top-level fields)."""
    try:
        out = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{label}"],
                             capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return "unknown", {}
    if out.returncode == 0:
        return "loaded", {k.strip(): v.strip() for line in out.stdout.splitlines()
                          if line.startswith("\t") and not line.startswith("\t\t") and " = " in line
                          for k, v in [line.split(" = ", 1)]}
    return ("not_loaded" if "could not find service" in (out.stdout + out.stderr).lower() else "unknown"), {}


def _health(args, url: str) -> tuple[int | None, dict]:
    """(HTTP status of /health, its JSON), or (None, {}) when nothing answers."""
    try:
        status, _, data = Client(url, None, timeout=5, cafile=_cafile(args)).request("GET", "/health")
    except CliError:
        return None, {}
    try:
        return status, (json.loads(data) if status == 200 else {})
    except ValueError:
        return status, {}


def _pid(value) -> int | None:
    """A process id from launchctl's text or the health answer, or None when it is not one."""
    try:
        pid = int(value)
    except (TypeError, ValueError):
        return None
    return pid if pid > 0 and not isinstance(value, bool) else None


def _processes(info: dict[str, str], running: bool, health: dict) -> list[dict]:
    """The processes that make up the tool (contract: status `processes`). The server's id comes
    from launchd, or else from the server's own health answer; the worker's only from that answer.
    Nothing is looked up by process name, and nothing new is run."""
    found = []
    server = _pid(info.get("pid")) or (_pid(health.get("pid")) if running else None)
    if server:
        found.append({"name": "image server", "pid": server, "role": "tool"})
    worker = _pid(health.get("worker_pid")) if running else None
    if worker and worker != server:
        found.append({"name": "image worker", "pid": worker, "role": "tool"})
    return found


def cmd_version(args) -> int:
    if getattr(args, "json", False):
        return emit({"tool": TOOL_ID, "version": __version__, "contract": CONTRACT})
    print(f"image-server {__version__} (Orion Playbook tool contract {CONTRACT})")
    return 0


def cmd_status(args) -> int:
    """Exit 0 also when the service is stopped: that is a state, not a failure (`imagectl check`
    is the command whose exit code says whether the service is healthy)."""
    url = base_url(args)
    label = os.environ.get("IMAGE_SERVER_LABEL", "local.image-server")
    service, info = _agent(label)
    status, health = _health(args, url)
    if getattr(args, "json", False):
        from . import versions
        cfg = _config(args)
        running = status == 200
        loaded = [{"name": n, "memory_gb": cfg.models[n].memory_gb if n in cfg.models else None}
                  for n in health.get("models", [])]
        if running:
            message = (f"Running, {len(loaded)} model{'s' if len(loaded) > 1 else ''} in memory: "
                       f"{', '.join(m['name'] for m in loaded)}." if loaded else "Running, no model in memory.")
        elif status is not None:
            message = f"The service answers HTTP {status} on its health route. See: imagectl logs"
        elif service == "loaded":
            message = "Not answering yet; the background agent is loaded. See: imagectl logs"
        else:
            message = "Stopped. Start it with: imagectl start"
        details: dict = {"agent": label}
        if info:
            details |= {"agent_state": info.get("state"), "pid": info.get("pid")}
        if running:
            details |= {"queued": health.get("queued"), "packages": health.get("version")}
            if health.get("version"):
                details["running_version"] = str(health["version"]).split()[0]  # the server's own, without its packages
        reply = {"installed": (PROJECT_DIR / ".venv" / "bin" / "python").exists(), "running": running,
                 "url": url, "service": service, "version": __version__,
                 "memory_gb": sum(m["memory_gb"] or 0 for m in loaded) if running else None,
                 "loaded_models": loaded, "message": message, "details": details,
                 "runs_on": versions.runs_on(("mflux", versions.installed("mflux")), ("MLX", versions.installed("mlx")))}
        if processes := _processes(info, running, health):
            reply["processes"] = processes
        return emit(reply)
    if service == "loaded":
        print(f"launchd agent {label}: {info.get('state', '?')}"
              + (f", pid {info['pid']}" if "pid" in info else "")
              + (f", started {info.get('runs', '?')} time(s)" if "runs" in info else ""))
    else:
        print(f"launchd agent {label}: not loaded (imagectl install, or imagectl start)")
    if status is None:
        print(f"service: not answering on {url}")
        return 0
    print(f"service: {url}  {health.get('status', f'HTTP {status}')}, in memory: "
          f"{', '.join(health.get('models', [])) or 'no model'}")
    return 0 if status == 200 else 1


def _finish(args, reply: dict) -> int:
    for i, item in enumerate(reply["data"]):
        if args.output:
            target = Path(args.output).expanduser()
            if len(reply["data"]) > 1:
                target = target.with_stem(f"{target.stem}-{i + 1}")
            if target.exists() and not args.overwrite:
                raise CliError(f"{target} exists (add --overwrite); the image is also in {item['file']}")
            target.write_bytes(base64.b64decode(item["b64_json"]))
            print(target)
        else:
            print(item["file"])
        if args.verbose:
            print(f"  {reply['model']}, {reply['size']}, seed {item['seed']}", file=sys.stderr)
    if args.open:
        subprocess.run(["open", *[item["file"] for item in reply["data"] if Path(item["file"]).exists()]])
    return 0


def _format(args) -> str:
    return {".jpg": "jpeg", ".jpeg": "jpeg", ".webp": "webp"}.get(Path(args.output or "").suffix.lower(), "png")


def _fields(args) -> dict:
    f = {"prompt": sys.stdin.read() if args.prompt == "-" else args.prompt, "model": args.model, "size": args.size,
         "n": args.count, "seed": args.seed, "output_format": _format(args)}
    return {k: v for k, v in f.items() if v is not None}


def cmd_create(args) -> int:
    return _finish(args, client(args).json("POST", "/v1/images/generations", _fields(args)))


def cmd_edit(args) -> int:
    files = [Path(f).expanduser() for f in args.images]
    for f in files:
        if not f.is_file():
            raise CliError(f"no such file: {f}")
    body, ctype = multipart({k: str(v) for k, v in _fields(args).items()}, files)
    status, _, data = client(args).request("POST", "/v1/images/edits", body, {"Content-Type": ctype})
    check(status, data)
    return _finish(args, json.loads(data))


def cmd_upscale(args) -> int:
    file = Path(args.image).expanduser()
    if not file.is_file():
        raise CliError(f"no such file: {file}")
    fields = {"output_format": _format(args)} | ({"scale": str(args.scale)} if args.scale else {})
    body, ctype = multipart(fields, [file])
    status, _, data = client(args).request("POST", "/v1/images/upscales", body, {"Content-Type": ctype})
    check(status, data)
    return _finish(args, json.loads(data))


def cmd_unload(args) -> int:
    done = client(args).json("POST", "/v1/unload")["unloaded"]
    print("the model left memory" if done else "no model was in memory")
    return 0


def models_unload(args) -> int:
    name = args.name
    if name not in _config(args).models:
        raise CliError(f"no model named {name!r} (imagectl models)", code="not_found")
    done = _unload(args, name, "Unload")
    print(f"{name} left memory; its next request loads it again" if done else f"{name} is not in memory")
    return 0


def _unload(args, name: str, action: str) -> bool:
    """Take a model out of the running service's memory; False when it is not there."""
    try:
        health = json.loads(Client(base_url(args), None, timeout=5, cafile=_cafile(args)).request("GET", "/health")[2])
        loaded = health["models"]
    except (CliError, ValueError, KeyError, TypeError):
        raise CliError("image-server is not running, so no model is in memory", code="not_running") from None
    done = False
    if name in loaded:
        # Checked here too: a service started before ?model= existed would wait for the image.
        busy = bool(health.get("queued"))
        status, data = 409, b""
        if not busy:
            status, _, data = client(args).request("POST", f"/v1/unload?model={name}")
        if status == 409:
            raise CliError(f"an image is being made now. {action} the model when it is done", code="busy")
        check(status, data)
        done = json.loads(data)["unloaded"]
    return done


def _unload_removed(args, name: str) -> None:
    """Before a model's files go. A service that is stopped or on another machine keeps nothing here."""
    if args.url or os.environ.get("IMAGE_SERVER_URL"):
        return
    try:
        if _unload(args, name, "Remove"):
            print(f"{name} left memory")
    except CliError as e:
        if e.code != "not_running":
            raise


def _licence(notes: str) -> str | None:
    """The licence a model's notes end with, as in "... (Z-Image Turbo, Apache-2.0)"."""
    m = re.search(r"\([^()]*,\s*([A-Za-z][\w.+-]*-[\w.+-]+)\)\s*$", notes)
    return m.group(1) if m else None


def _models_json(cfg, sizes: dict[str, int], loaded: list[str]) -> dict:
    from . import modellock, modelset
    pins = modellock.load()
    edits = cfg.resolve_for_edit(None)
    local = modelset.read(cfg.source[0].with_name("config.local.toml"))
    from .engines import FAMILIES
    return {"models": [{
        "name": m.name, "kind": "upscale" if m.spec.upscales else "image",
        "repo": m.repo, "revision": pins.get(m.repo, {}).get("revision"),
        "default": m.name == cfg.images.default, "loaded": m.name in loaded,
        "size_gb": round(sum(sizes.get(r, 0) for r in (m.repo, *m.extra_repos)) / 1e9, 2) if m.repo in sizes else None,
        "memory_gb": m.memory_gb,
        "aliases": sorted(a for a, t in cfg.aliases.items() if t == m.name),
        "description": m.notes or None, "licence": _licence(m.notes),
        "removable": _why_not_removable(cfg, m.name) is None,
        "renamable": modelset.has_block(local, m.name),
        "can_default": _can_default(cfg, m),
        "used_by": ["create_image"] * m.spec.makes + ["edit_image"] * m.spec.edits,
        "default_for": ["create_image"] * (m.name == cfg.images.default and m.spec.makes)
                       + ["edit_image"] * (m is edits and m.spec.edits),
        "default_titles": ["new images"] * (m.name == cfg.images.default)
                          + ["edits"] * (m is edits and m.spec.edits) + ["enlarging"] * (m is cfg.upscaler()),
        "details": {"family": m.family, "edits": m.spec.edits, "makes": m.spec.makes, "steps": m.steps,
                    "only_by_name": m.only_by_name, "pinned": pins.get(m.repo, {}).get("date")},
    } for m in cfg.models.values()],
        "available": [{"name": n, "repo": repo, "size_gb": about.get("disk_gb"), "licence": _licence(about.get("notes", "")),
                       "kind": "upscale" if FAMILIES[about["family"]].upscales else "image", "note": about.get("notes") or None}
                      for n, (_, repo) in cfg.off.items() if (about := cfg.off_about[n]).get("family") in FAMILIES],
        "unused": [{"repo": r, "size_gb": round(sizes[r] / 1e9, 2)} for r in _unused(cfg, sizes)]}


def _can_default(cfg, m) -> list[dict]:
    """What this model could become the default for. A default for new images that can also edit does
    the edits too; the default for edits counts only next to one that cannot."""
    default, edits = cfg.models[cfg.images.default], cfg.resolve_for_edit(None)
    out = []
    if m.spec.makes and m is not default:
        out.append({"for": "create", "title": "new images and edits" if m.spec.edits and m is not edits else "new images"})
    if m.spec.edits and not default.spec.edits and m is not edits:
        out.append({"for": "edit", "title": "edits"})
    return out


def _unused(cfg, sizes: dict[str, int]) -> list[str]:
    """Downloads of this tool that no configured model uses: what `models clean` deletes."""
    from . import modellock
    return sorted(r for r in modellock.downloaded() & set(sizes) if r not in modellock.required_repos(cfg))


def _why_not_removable(cfg, name: str) -> tuple[str, str] | None:
    """(code, sentence) when `models remove` refuses this model. A default is never removed."""
    edits = cfg.resolve_for_edit(None)
    for option, is_default, what in (
            ("", name == cfg.images.default, "default model"),
            (" --for edit", edits is not None and edits.spec.edits and edits.name == name, "default model for edits")):
        if is_default:
            return "default_model", (f"{name!r} is the {what}, which cannot be removed. Make another model the default "
                                     f"first: imagectl models default NAME{option}")
    users = [repr(a) for a, t in cfg.aliases.items() if t == name]
    if users:
        return "in_use", f"{name!r} is still used by the name{'s' * (len(users) > 1)} {', '.join(users)}; point that to another model first"
    return None


def _local_config(args) -> Path:
    return _config(args).source[0].with_name("config.local.toml")


def _try_config(args, text: str):
    try:
        return load_config(args.config, local_text=text)
    except Exception as e:  # noqa: BLE001
        raise CliError(f"the new config would be invalid ({e}); nothing changed", code="invalid_config") from None


def _download(args, cfg, repo: str) -> None:
    """Download and pin; a stop ends the command here, with nothing changed."""
    from . import modelset

    def stopped() -> None:
        message = "Stopped: the model was not added. Adding it again continues the download."
        print(f"\nerror: {message}", file=sys.stderr)
        if args.json:
            args.emit({"error": {"code": "interrupted", "message": message}})
    try:
        modelset.download(cfg, repo, stopped)
    except modelset.Refused as e:
        raise CliError(f"{e}; the model was not added", code=e.code) from None


def _added(args, name: str) -> int:
    from . import modellock
    if args.json:
        cfg = load_config(args.config)
        args.emit(next(m for m in _models_json(cfg, modellock.cached_repos(), [])["models"] if m["name"] == name))
    print("Next: imagectl restart")
    return 0


def models_add(args) -> int:
    from . import modelset
    from .engines import FAMILIES, family_of
    cfg, path, name, repo = _config(args), _local_config(args), args.name, args.repo
    if name in cfg.models or name in cfg.aliases:
        raise CliError(f"{name!r} is already a model or alias name (imagectl models)", code="exists")
    known = next((n for n, (_, r) in cfg.off.items() if r == repo or (n == name and repo is None)), None)
    if known:  # came with the tool, and is off: back under its own name and settings
        table, repo = cfg.off[known]
        on = lambda: modelset.with_enabled(modelset.read(path), table, True)  # noqa: E731
        new = _try_config(args, on())
        if known not in new.models:
            raise CliError(f"{known!r} is turned off in another settings file; turn it on there", code="set_elsewhere")
        print(f"{known!r} came with imagectl: turning it on; downloading and pinning {repo}:", flush=True)
        _download(args, new, repo)
        modelset.write(path, on())
        print(f"added {known!r}")
        return _added(args, known)
    if repo is None:
        raise CliError("name the Hugging Face repo too: imagectl models add NAME REPO", code="usage")
    if name in cfg.off:
        raise CliError(f"{name!r} is the name of a model that came with imagectl and is off; choose another name", code="exists")
    if not modelset.NAME.fullmatch(name):
        raise CliError("a model name has letters, digits, '-' and '_', at most 64", code="invalid_name")
    if not modelset.REPO.fullmatch(repo):
        raise CliError(f"{repo!r} is not a Hugging Face repo (ACCOUNT/MODEL)", code="not_found")
    if used := next((m.name for m in cfg.models.values() if m.repo == repo), None):
        raise CliError(f"{repo} is already there, as {used!r}", code="exists")
    try:
        from huggingface_hub import HfApi
        tags = HfApi().model_info(repo, expand=["tags"]).tags or []
    except Exception as e:  # noqa: BLE001
        e = modelset.explain(repo, e)
        raise CliError(str(e), code=e.code) from None
    licence = next((t.split(":", 1)[1] for t in tags if t.startswith("license:")), None)
    found = family_of(repo, tags)
    family, title = (args.family, found[1] if found else args.family) if args.family else (found or (None, None))
    if family not in FAMILIES:
        raise CliError(f"this server cannot run {repo}, as far as its page on Hugging Face tells. It runs "
                       f"{', '.join(FAMILIES)}; if this is one of those, say so with --family", code="unsupported")
    size = modelset.size_of(repo)
    memory = args.memory_gb or (_memory_estimate(size) if size else None)
    if memory is None:
        raise CliError(f"Hugging Face does not say how large {repo} is; say how much memory it takes with --memory-gb",
                       code="memory_needed")
    odd = modelset.warn_licence(repo, licence)
    bits = re.search(r"-(q\d|bf16)$", repo)
    about = ", ".join(x for x in (title, bits and (bits[1][1:] + "-bit" if bits[1][0] == "q" else "16-bit"), licence) if x)
    notes = "Added on this Mac." + ("" if args.memory_gb else " Its memory is an estimate.") + f" ({about})"
    lines = [f"[models.{name}]", f'repo = "{repo}"', f'family = "{family}"', f"memory_gb = {memory:g}",
             f"notes = {json.dumps(notes)}"]
    if odd:
        lines.append("only_by_name = true   # its licence may not allow every use, so the server never picks it itself")
    import time
    # Built again from the file after the download: it may have been edited meanwhile.
    text = lambda: modelset.with_block(modelset.read(path), name, time.strftime("%Y-%m-%d"), lines)  # noqa: E731
    new = _try_config(args, text())
    print(f"downloading and pinning {repo} (up to {memory:g} GB of memory in use):", flush=True)
    _download(args, new, repo)
    _try_config(args, text())
    modelset.write(path, text())
    print(f"added {name!r} ({repo}) to {path.name}\nRemove it again with: imagectl models remove {name}")
    return _added(args, name)


def _memory_estimate(size: int) -> float:
    """GB in use, from the size on disk: a quarter more, up to the next half. High on purpose: too
    high only refuses a model when memory is short, too low could make the Mac run short."""
    import math
    return math.ceil(size / 1e9 * 1.25 * 2) / 2


def _confirm(args, question: str) -> bool:
    if args.yes:
        return True
    if not sys.stdin.isatty():
        raise CliError("needs confirmation; add --yes", code="confirm")
    return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")


def models_remove(args) -> int:
    from . import modellock, modelset, stopping
    cfg, path, name = _config(args), _local_config(args), args.name
    if name not in cfg.models:
        raise CliError(f"no model named {name!r} (imagectl models)", code="not_found")
    if why := _why_not_removable(cfg, name):
        raise CliError(why[1], code=why[0])
    repo = cfg.models[name].repo

    def text() -> str:
        now = modelset.read(path)
        return modelset.without_block(now, name) if modelset.has_block(now, name) \
            else modelset.with_enabled(now, f"models.{name}", False)
    if name in _try_config(args, text()).models:
        raise CliError(f"{name!r} is set in another settings file; take it out there", code="set_elsewhere")
    if not _confirm(args, f"Remove model {name!r} ({repo})"
                    + ("" if args.keep_files else " and delete its downloaded files") + "?"):
        return 1
    with stopping.exclusive(modellock.LOCK_PATH.parent) as mine:
        if not mine:
            raise CliError("an update or a download is running; try again when it has finished", code="busy")
        _unload_removed(args, name)
        modelset.write(path, text())
        cfg = load_config(args.config)
        needed = modellock.required_repos(cfg)
        modellock.save({r: pin for r, pin in modellock.load().items() if r in needed})
        print(f"removed {name!r}" + (f"; add it back with: imagectl models add {name}" if name in cfg.off else ""))
        if not args.keep_files and repo not in needed:  # another model may use the same repo
            print(f"deleted {repo} ({modellock.delete_cached(repo) / 1e9:.1f} GB)")
    print("restart to apply: imagectl restart")
    return 0


def _write_settings(args, text, applied) -> None:
    """Write `text()` to config.local.toml, unless `applied(config)` says another file overrules it."""
    from . import modellock, modelset, stopping
    with stopping.exclusive(modellock.LOCK_PATH.parent) as mine:
        if not mine:
            raise CliError("an update or a download is running; try again when it has finished", code="busy")
        new = text()
        if not applied(_try_config(args, new)):
            raise CliError("another settings file sets this; change it there", code="set_elsewhere")
        modelset.write(_local_config(args), new)


def models_default(args) -> int:
    """Use a model when none is named: for new images, or for edits. The names of other programs'
    models that meant the old default follow, so that the old one can then be removed."""
    from . import modelset
    name, cfg = args.name, _config(args)
    if name not in cfg.models:
        raise CliError(f"no model named {name!r} (imagectl models)", code="not_found")
    model, old = cfg.models[name], cfg.images.default
    edits = cfg.resolve_for_edit(None)
    if args.use == "edit":
        if not model.spec.edits:
            raise CliError(f"{name!r} cannot edit images", code="unsupported")
        if edits is model:
            print(f"{name} is already the default for edits")
            return 0
        if cfg.models[old].spec.edits:
            raise CliError(f"{old!r}, the default for new images, also does the edits. Make {name!r} the default for "
                           "both: imagectl models default " + name, code="unsupported")
        _write_settings(args, lambda: modelset.with_setting(modelset.read(_local_config(args)), "images", "edit_default", name),
                        lambda c: c.resolve_for_edit(None).name == name)
        print(f"{name} is now the default for edits, instead of {edits.name}\nrestart to apply: imagectl restart")
        return 0
    if not model.spec.makes:
        raise CliError(f"{name!r} only enlarges images", code="unsupported")
    if name == old:
        print(f"{name} is already the default for new images")
        return 0
    follow = [a for a, t in cfg.aliases.items() if t == old]

    def text() -> str:
        now = modelset.with_setting(modelset.read(_local_config(args)), "images", "default", name)
        if model.spec.edits:  # it does the edits from now on; the setting must not keep another model in use
            now = modelset.with_setting(now, "images", "edit_default", name)
        elif cfg.models[old].spec.edits:  # the old default goes on with the edits
            now = modelset.with_setting(now, "images", "edit_default", old)
        for a in follow:
            now = modelset.with_setting(now, "aliases", a, name)
        return now
    _write_settings(args, text, lambda c: c.images.default == name and all(c.aliases[a] == name for a in follow))
    print(f"{name} is now the default for new images{' and edits' if model.spec.edits else ''}, instead of {old}\n"
          "restart to apply: imagectl restart")
    return 0


def models_rename(args) -> int:
    """Another name for a model that was added here. What the settings say about it follows."""
    from . import modelset
    name, new, cfg = args.name, args.new_name, _config(args)
    if name not in cfg.models:
        raise CliError(f"no model named {name!r} (imagectl models)", code="not_found")
    if not modelset.has_block(modelset.read(_local_config(args)), name):
        raise CliError(f"{name!r} keeps its name: only a model added with `imagectl models add` can be renamed", code="unsupported")
    if not modelset.NAME.fullmatch(new):
        raise CliError("a model name has letters, digits, '-' and '_', at most 64", code="invalid_name")
    if new in cfg.models or new in cfg.aliases or new in cfg.off:
        raise CliError(f"{new!r} is already a model or alias name (imagectl models)", code="exists")

    def text() -> str:
        now = modelset.renamed_block(modelset.read(_local_config(args)), name, new)
        for setting in ("default", "edit_default"):
            if getattr(cfg.images, setting) == name:
                now = modelset.with_setting(now, "images", setting, new)
        for a in (a for a, t in cfg.aliases.items() if t == name):
            now = modelset.with_setting(now, "aliases", a, new)
        return now
    _write_settings(args, text, lambda c: new in c.models and name not in c.models)
    print(f"renamed {name!r} to {new!r}; programs that ask for {name!r} must now ask for {new!r}\n"
          "restart to apply: imagectl restart")
    return 0


def models_discover(args) -> int:
    """Models on Hugging Face in the format this server runs, newest first. A search also shows those it
    cannot run, so that whoever looks for one by name learns why it is not on offer."""
    import datetime as dt

    from huggingface_hub import HfApi

    from . import modellock, modelset
    from .engines import family_of, why_not
    cfg = _config(args)
    configured, cached = {m.repo: m.name for m in cfg.models.values()}, modellock.cached_repos()
    off = {repo: name for name, (_, repo) in cfg.off.items()}
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=args.days) if args.days else None
    try:
        found = list(HfApi().list_models(author=args.author, search=args.search, sort="last_modified", limit=1000,
                                         expand=["lastModified", "downloads", "pipeline_tag", "tags"]))
    except Exception as e:  # noqa: BLE001
        raise CliError(f"cannot reach Hugging Face ({str(e).strip().splitlines()[0][:200] if str(e).strip() else type(e).__name__})",
                       code="download_failed") from None
    out = []
    for m in found:
        family = family_of(m.id, m.tags or [])
        if (cutoff and m.last_modified < cutoff) or not (family or args.all or args.search):
            continue
        licence = next((t.split(":", 1)[1] for t in (m.tags or []) if t.startswith("license:")), None)
        with contextlib.redirect_stderr(io.StringIO()):
            odd = modelset.warn_licence(m.id, licence)
        notes = [family[1] if family else why_not(m.id, m.tags or []),
                 f"already configured as {configured[m.id]!r}" if m.id in configured
                 else f"came with imagectl as {off[m.id]!r}, turned off" if m.id in off
                 else "downloaded" if m.id in cached else "", "check the licence" if odd else ""]
        out.append({"repo": m.id, "kind": "image", "updated": m.last_modified.isoformat(), "licence": licence,
                    "size_gb": None, "supported": family is not None,
                    "note": "; ".join(n for n in notes if n),
                    "details": {"downloads": m.downloads or 0, "family": family[0] if family else None,
                                "configured": m.id in configured, "downloaded": m.id in cached}})
    sizes = modelset.sizes_of([c["repo"] for c in out if c["supported"]])
    for c in out:
        if size := sizes.get(c["repo"]):
            c["size_gb"] = round(size / 1e9, 2)
            c["details"]["memory_gb"] = _memory_estimate(size)
    if args.json:
        return args.emit({"candidates": out})
    for c in out:
        print(f"  {c['updated'][:10]}  {c['repo']}  {c['size_gb'] or '?'} GB, licence {c['licence'] or '?'}; {c['note']}")
    print("\nUse one:  imagectl models add NAME REPO   (then imagectl restart)" if out else "  none")
    return 0


def cmd_models(args) -> int:
    from . import modellock
    args.emit = emit
    if args.models_cmd in ("discover", "add"):
        run = {"discover": models_discover, "add": models_add}[args.models_cmd]
        if not args.json:
            return run(args)
        out = sys.stdout  # the one object goes there, everything for people to standard error
        args.emit = lambda obj: print(json.dumps(obj, ensure_ascii=False), file=out, flush=True) or 0
        with contextlib.redirect_stdout(sys.stderr):
            return run(args)
    if args.models_cmd == "remove":
        return models_remove(args)
    if args.models_cmd in ("unload", "default", "rename"):
        return {"unload": models_unload, "default": models_default, "rename": models_rename}[args.models_cmd](args)
    cfg = _config(args)
    sizes = modellock.cached_repos()
    unused = _unused(cfg, sizes)
    if args.json:
        return emit(_models_json(cfg, sizes, _health(args, base_url(args))[1].get("models", [])))
    if args.models_cmd == "clean":
        if not unused:
            print("nothing to clean: every model downloaded for image-server is in use")
            return 0
        for r in unused:
            print(f"  {sizes[r] / 1e9:5.1f} GB  {r}")
        if not _confirm(args, f"Delete these {len(unused)} unused models?"):
            return 1
        for r in unused:
            modellock.delete_cached(r)
        print(f"freed {sum(sizes[r] for r in unused) / 1e9:.1f} GB")
        return 0
    try:
        loaded = json.loads(Client(base_url(args), None, timeout=5, cafile=_cafile(args)).request("GET", "/health")[2])["models"]
    except (CliError, ValueError, KeyError):
        loaded = []
    pins = modellock.load()
    for m in cfg.models.values():
        pin = pins.get(m.repo, {})
        names = ", ".join(a for a, t in cfg.aliases.items() if t == m.name) or "-"
        print(f"{m.name}{' (default)' if m.name == cfg.images.default else ''}{'  [in memory]' if m.name in loaded else ''}")
        print(f"    {m.repo} @ {pin.get('revision', 'not pinned')[:10]} ({pin.get('date', '?')}), "
              f"{sizes.get(m.repo, 0) / 1e9:.1f} GB on disk, {m.memory_gb:g} GB in use")
        does = "enlarges" if m.spec.upscales else "makes and edits" if m.spec.edits else "makes"
        print(f"    {does} images, {m.steps} step{'s' if m.steps > 1 else ''}; also answers to: {names}")
        if m.notes:
            print(f"    {m.notes}")
    if unused:
        print(f"\nDownloaded but not used ({sum(sizes[r] for r in unused) / 1e9:.1f} GB): {', '.join(unused)}\n"
              "    remove with: imagectl models clean")
    return 0


def cmd_tokens(args) -> int:
    store = TokenStore(_config(args).server.tokens_file)
    as_json = getattr(args, "json", False)
    if args.tokens_cmd == "add":
        try:
            token = store.add(args.name)
        except ValueError as e:
            exists = "already exists" in str(e)
            if not as_json:
                raise CliError(str(e)) from None
            raise CliError(f"A token named {args.name!r} already exists. Revoke it first: imagectl tokens revoke "
                           f"{args.name}" if exists else "A token name uses lowercase letters, digits, '.', '_' or "
                           "'-', at most 64 characters, and starts with a letter or digit.",
                           code="exists" if exists else "invalid_name") from None
        print(f"Token for {args.name!r} (shown once; store it with that program):", file=sys.stderr)
        if as_json:
            emit({"name": args.name, "token": token})
        else:
            print(token)
    elif args.tokens_cmd == "list":
        try:
            names = store.names()
        except (OSError, ValueError) as e:
            raise CliError(f"The token store {store.path} cannot be read: {e}", code="tokens_unreadable") from None
        if as_json:
            emit({"tokens": [{"name": e["name"], "created": e["created"] or None} for e in names]})
        else:
            for e in names:
                print(f"{e['name']:30} created {e['created']}")
            if not names:
                print(f"no tokens yet ({store.path})")
    elif args.tokens_cmd == "revoke":
        if not store.revoke(args.name):
            raise CliError(f"no token named {args.name!r} (imagectl tokens list)")
        if args.name == CLI_CONSUMER:
            saved_token_path(args).unlink(missing_ok=True)
        print(f"revoked {args.name!r}; it stops working immediately")
    if warning := store.check_permissions():
        print(f"warning: {warning}", file=sys.stderr)
    return 0


def cmd_connect(args) -> int:
    """Register the MCP tools with Claude Code at user scope, with a token of its own."""
    from .config import base_url as config_base_url
    cfg = load_config(args.config)
    claude = shutil.which("claude")
    if not claude:
        raise CliError("the `claude` command is not on PATH")
    store, name, server = TokenStore(cfg.server.tokens_file), args.token_name, args.server_name

    def mcp(*a: str) -> subprocess.CompletedProcess:
        try:
            return subprocess.run([claude, "mcp", *a], capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            raise CliError(f"`claude mcp {a[0]}` did not finish within 60 s") from None

    registered = mcp("get", server).returncode == 0
    has_token = any(e["name"] == name for e in store.names())
    if (registered or has_token) and not args.replace_token:
        what = " and ".join(x for x, y in ((f"Claude Code already has a server named {server!r}", registered),
                                           (f"a token named {name!r} exists", has_token)) if y)
        raise CliError(f"{what}; nothing was changed. Add --replace-token to replace what is there")
    if registered:
        # Checked after removal: an entry at local or project scope would win over the new one.
        if mcp("remove", "--scope", "user", server).returncode != 0 or mcp("get", server).returncode == 0:
            raise CliError(f"Claude Code still has a server named {server!r}, perhaps at local or project scope "
                           f"(claude mcp get {server}). Remove it, then run this again")
    if has_token:
        store.revoke(name)
    token = store.add(name)
    url = config_base_url(cfg.server) + "/mcp"
    p = mcp("add", "--scope", "user", "--transport", "http", server, url, "--header", f"Authorization: Bearer {token}")
    if p.returncode != 0:
        store.revoke(name)
        raise CliError("claude mcp add failed, so Claude Code has no such server now: "
                       + (p.stderr or p.stdout).strip().replace(token, "<token>"))
    print(f"registered {server!r} with Claude Code (user scope) at {url}, token {name!r}")
    print(f"new Claude Code sessions have the tools; check with:  claude mcp get {server}")
    return 0


def _plain(value):
    """A setting as JSON: paths as strings, tables as objects."""
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if hasattr(value, "__dataclass_fields__"):
        return {k: _plain(getattr(value, k)) for k in value.__dataclass_fields__}
    return value


def _config_json(cfg) -> dict:
    """The effective configuration. There are no secrets in it (tokens live hashed in their own
    file); the TLS key is a file the server reads, and only whether one is set is shown."""
    from .config import base_url as config_base_url
    url = config_base_url(cfg.server)
    server = _plain(cfg.server) | {"tls_key": "set" if cfg.server.tls_key else "not set"}
    models = {m.name: {"repo": m.repo, "family": m.family, "memory_gb": m.memory_gb, "steps": m.steps,
                       "notes": m.notes, "extra_repos": m.extra_repos, "only_by_name": m.only_by_name}
              for m in cfg.models.values()}
    try:
        tokens = {t["name"] for t in TokenStore(cfg.server.tokens_file).names()}
    except (OSError, ValueError):
        tokens = set()
    return {"url": url, "mcp_url": url + "/mcp", "files": [str(p.resolve()) for p in cfg.source],
            "settings": {"server": server, "images": _plain(cfg.images), "models": models,
                         "aliases": dict(cfg.aliases)},
            "saves_to": {"folder": str(cfg.images.folders.output_dir),
                         "clients": {n: str(f.output_dir) for n, f in cfg.images.consumers.items()}},
            "details": {"warnings": warnings(cfg, tokens)}}


def cmd_config(args) -> int:
    cfg = _config(args)
    if getattr(args, "json", False):
        return emit(_config_json(cfg))
    s, i = cfg.server, cfg.images
    print("config files: " + ", ".join(str(p) for p in cfg.source))
    print(f"listens on:   {s.host}:{s.port}")
    print(f"tokens:       {s.tokens_file}")
    print(f"logs:         {s.log_dir}{'  (content logging ON)' if s.log_content else ''}")
    print(f"memory:       a model starts if {i.min_free_gb:g} GB stay free, leaves after {i.idle_unload_s:g} s idle")
    for name, f in [("images", i.folders), *i.consumers.items()]:
        print(f"{name + ':':13} {f.output_dir}" + (f"  (seen as {f.client_dir})" if f.client_dir else ""))
        for d in [*map(str, f.image_dirs), *(f"{k} -> {v}" for k, v in f.path_map.items())]:
            print(f"{'':13}   may also edit from {d}")
    for m in cfg.models.values():
        print(f"model {m.name}{' (default)' if m.name == i.default else ''}: {m.repo}")
    for w in warnings(cfg, {t["name"] for t in TokenStore(s.tokens_file).names()}):
        print(f"warning: {w}", file=sys.stderr)
    print("edit config.toml (or config.local.toml), then: imagectl restart")
    return 0


def cmd_script(args) -> int:
    mapping = {"start": ("image-server.sh", ["start"]), "stop": ("image-server.sh", ["stop"]),
               "restart": ("image-server.sh", ["restart"]), "check": ("health-check.sh", []),
               "install": ("install.sh", []), "uninstall": ("uninstall.sh", []), "upgrade": ("upgrade.sh", []),
               "logs": ("image-server.sh", ["logs", str(getattr(args, "lines", 50))])}
    script, extra = mapping[args.cmd]
    if args.cmd == "install" and args.no_start:
        extra = ["--no-start"]
    if args.cmd == "uninstall" and args.purge:
        extra = ["--purge"]
    if args.cmd == "upgrade" and args.check:
        extra = ["--check"]
    return run_script(script, *extra)


def _mcp_call(c: Client, tool: str, arguments: dict) -> tuple[dict, int]:
    """One MCP tool call as plain JSON-RPC (the server keeps no sessions): its JSON, and how many
    previews came with it."""
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
    status, _, data = c.request("POST", "/mcp", json.dumps(body).encode(), {
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
    check(status, data)
    reply = json.loads(data)
    if "error" in reply:
        raise CliError(reply["error"].get("message", "MCP error"))
    content = reply["result"]["content"]
    if reply["result"].get("isError"):
        raise CliError(content[0]["text"])
    return json.loads(content[0]["text"]), sum(p["type"] == "image" for p in content)


def cmd_selftest(args) -> int:
    """Live check of the running service: health, auth, then one small image with each
    model and one edit over MCP. Short of memory, the images are skipped, not failed: that is the Mac, not the server."""
    url, ok = base_url(args), True

    def report(good: bool, name: str, detail: str) -> None:
        nonlocal ok
        ok &= good
        print(f"{'ok  ' if good else 'FAIL'} {name}: {detail}")

    status, _, data = Client(url, None, timeout=10, cafile=_cafile(args)).request("GET", "/health")
    report(status == 200, "health", data.decode()[:120] if status == 200 else f"HTTP {status}")
    for path in ("/v1/models", "/mcp"):
        status, _, _ = Client(url, None, timeout=10, cafile=_cafile(args)).request("GET", path)
        report(status == 401, "token required", f"HTTP {status} without a token on {path}")
    c, made = client(args), []
    try:
        r = c.json("POST", "/v1/images/generations", {"prompt": "self-test: a red apple on a white table",
                                                      "size": "512x512", "seed": 1})["data"][0]
        made.append(r["file"])
        png = base64.b64decode(r["b64_json"])
        report(png.startswith(b"\x89PNG") and len(png) > 50_000, "create", f"{len(png) // 1024} KB, saved as {r['file']}")
        models = [m for m in c.json("GET", "/v1/models")["data"] if "alias_of" not in m]
        used = {m["id"] for m in models if m["default"]}
        if any(m["edits"] for m in models):
            out, previews = _mcp_call(c, "edit_image", {"prompt": "self-test: make the apple green", "images": [r["file"]],
                                                        "size": "512x512", "seed": 1, "wait_s": 90})
            for _ in range(4):  # one answer waits 90 s at most
                if out["status"] == "done":
                    break
                out, previews = _mcp_call(c, "get_image", {"job_id": out["job_id"], "wait_s": 90})
            made += [i["file"] for i in out.get("images", [])]
            report(out["status"] == "done" and previews == 1, "edit over MCP", f"{out['status']}, {previews} preview")
            used.add(out["model"])
        for m in models:  # an update can break one model and not the others
            if m["upscales"]:
                body, ctype = multipart({"scale": "1.5"}, [Path(r["file"])])
                status, _, data = c.request("POST", "/v1/images/upscales", body, {"Content-Type": ctype})
                check(status, data)
                big = json.loads(data)
                made.append(big["data"][0]["file"])
                report(big["size"] == "768x768", "upscale", f"to {big['size']}")
            elif m["id"] not in used:
                one = c.json("POST", "/v1/images/generations", {"prompt": "self-test: a red apple on a white table",
                                                                "size": "512x512", "seed": 1, "model": m["id"]})["data"][0]
                made.append(one["file"])
                report(len(one["b64_json"]) > 65_000, "create", f"with {m['id']}")
    except CliError as e:
        if "free memory" in str(e) or "memory was left" in str(e):
            print(f"skip images: {e}")
        else:
            report(False, "images", str(e))
    for f in made:  # exactly the files this test made
        Path(f).unlink(missing_ok=True)
    print("self-test passed" if ok else "self-test FAILED")
    return 0 if ok else 1


def cmd_update(args) -> int:
    from .updater import StepFailed, Updater, changes_json
    as_json = getattr(args, "json", False)
    if as_json and not args.check:
        raise CliError("--json goes with --check only", code="usage")
    u = Updater(args.config, cooldown_days=args.cooldown_days,
                log=lambda m: print(m, file=sys.stderr if as_json else sys.stdout, flush=True))
    if args.back or args.cleanup:
        status = u.go_back(restart=not args.no_restart) if args.back else u.cleanup()
        return 0 if status["result"] in ("went-back", "cleaned") else 1
    if args.check:
        try:
            changes = u.check()
        except StepFailed as e:
            raise CliError(f"could not work out the update: {e.reason()}") from None
        if as_json:
            return emit(changes_json(changes)) or 0
        for r in changes["runtime"]:
            print(f"{r['name']}: {r['old']} -> {r['new']} (released {r['released']})")
        for p in changes["packages"]:
            print(f"package {p['name']}: {p['old'] or '-'} -> {p['new'] or 'removed'}"
                  + (f" (released {p['released']})" if p.get("released") else ""))
        for m in changes["models"]:
            print(f"model {m['repo']}: {(m['old'] or '-')[:10]} -> {m['new'][:10]} ({m['date']})")
        for w in changes["waiting"]:
            print(f"waiting (released {w['released']}; younger than {args.cooldown_days:g} days, or tied to one that is): "
                  f"{w['name']} {w['old']} -> {w['new']}")
        if not changes["runtime"] and not changes["packages"] and not changes["models"]:
            print(f"up to date (counting releases at least {args.cooldown_days:g} days old)")
        for h in changes["held"]:
            print(f"not updated automatically: {h['name']} {h['available']} is available (now {h['current']})")
        return 0
    status = u.apply(restart=not args.no_restart)
    return 0 if status["result"] in ("updated", "up-to-date") else 1


def cmd_autoupdate(args) -> int:
    from . import updater
    if getattr(args, "json", False):
        if args.action != "status":
            raise CliError("--json goes with status only", code="usage")
        return emit(updater.schedule_json(load_config(args.config).server.log_dir)) or 0
    if args.action == "enable":
        when = updater.enable_schedule(args.weekday, args.time, args.cooldown_days, load_config(args.config).server.log_dir)
        print(f"automatic updates on: {when}, releases at least {args.cooldown_days:g} days old.")
        print("results: imagectl autoupdate status")
    elif args.action == "disable":
        print("automatic updates off" if updater.disable_schedule() else "automatic updates were not on")
    else:
        desc = updater.schedule_description()
        print(f"automatic updates: {desc or 'off (imagectl autoupdate enable)'}")
        path = load_config(args.config).server.log_dir / "update-status.json"
        if path.exists():
            st = json.loads(path.read_text())
            print(f"last run: {st.get('finished', '?')}: {st.get('result')}"
                  + "".join(f", {r['name']} {r['new']}" for r in st.get("runtime", []) if st.get("result") == "updated")
                  + (f", {len(st['packages'])} package(s), {len(st['models'])} model(s) changed"
                     if st.get("result") in ("updated", "rolled-back") else ""))
            if st.get("error"):
                print("  error: " + st["error"].splitlines()[0][:200])
        else:
            print("last run: never")
    return 0


# --- argument parsing ---------------------------------------------------------------------

def _common(top: bool) -> argparse.ArgumentParser:
    """Global options, accepted before or after the command. On subcommands they default to
    SUPPRESS so they do not overwrite a value given before the command."""
    p = argparse.ArgumentParser(add_help=False)
    d = (lambda v: v) if top else (lambda v: argparse.SUPPRESS)
    p.add_argument("--url", default=d(None), help="server address, e.g. http://127.0.0.1:8120 (default: from the config)")
    p.add_argument("--token", default=d(None), help="API token (default: $IMAGE_SERVER_TOKEN, else imagectl's own)")
    p.add_argument("--config", default=d(None), help="config file (default: config.toml in the project)")
    p.add_argument("--timeout", type=float, default=d(1200.0), help="seconds to wait for the server (default 1200)")
    p.add_argument("-v", "--verbose", action="store_true", default=d(False), help="also print model, size and seed")
    return p


def _json_option(top: bool) -> argparse.ArgumentParser:
    """--json, on the commands that have it. Under `tokens` it is accepted before or after the
    action, so it defaults to SUPPRESS there, like the global options."""
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("--json", action="store_true", default=False if top else argparse.SUPPRESS,
                   help="print one JSON object on standard output (for programs)")
    return p


def build_parser() -> argparse.ArgumentParser:
    common = _common(top=False)
    ap = argparse.ArgumentParser(
        prog="imagectl", parents=[_common(top=True)], formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Control and use the local image-server (make and edit images).",
        epilog="""examples:
  imagectl create "A lighthouse at dusk, oil painting" --size landscape --open
  imagectl create "Logo sketch of a paper boat" --count 4 --seed 7
  imagectl edit garden.jpg "Make it winter, keep the house the same" -o winter.jpg
  imagectl edit person.png jacket.png "The person wears the jacket"
  imagectl upscale old-photo.jpg --scale 2 -o large.png
  imagectl tokens add my-agent
  imagectl update --check
  imagectl autoupdate enable --weekday sun --time 03:30""")
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="command")
    as_json = _json_option(top=True)
    sub.add_parser("version", parents=[common, as_json], help="this version, and the tool contract it follows"
                   ).set_defaults(func=cmd_version)
    sub.add_parser("status", parents=[common, as_json], help="is the service running, is a model in memory (exit 0 "
                   "when stopped too)").set_defaults(func=cmd_status)
    for name, func, text in (("create", cmd_create, "make an image from a description"),
                             ("edit", cmd_edit, "change one image, or combine up to four")):
        p = sub.add_parser(name, parents=[common], help=text)
        if name == "edit":
            p.add_argument("images", nargs="+", help="source image(s)")
        p.add_argument("prompt", help="what to draw or change ('-' reads it from standard input)")
        p.add_argument("-o", "--output", help="also save here (.png, .jpg or .webp)")
        p.add_argument("--overwrite", action="store_true", help="replace the -o file if it exists")
        p.add_argument("--model", help="model name (default: the configured one)")
        p.add_argument("--size", help="square, landscape, portrait, wide, tall, an aspect ratio such as 16:9, or WIDTHxHEIGHT")
        p.add_argument("--count", type=int, default=1, help="number of variants, 1 to 4")
        p.add_argument("--seed", type=int, help="same seed and prompt, same image")
        p.add_argument("--open", action="store_true", help="show the result")
        p.set_defaults(func=func)
    p = sub.add_parser("upscale", parents=[common], help="enlarge an image (twice, unless told otherwise)")
    p.add_argument("image", help="source image")
    p.add_argument("--scale", type=float, help="how many times the width and height (default 2)")
    p.add_argument("-o", "--output", help="also save here (.png, .jpg or .webp)")
    p.add_argument("--overwrite", action="store_true", help="replace the -o file if it exists")
    p.add_argument("--open", action="store_true", help="show the result")
    p.set_defaults(func=cmd_upscale)
    sub.add_parser("unload", parents=[common], help="give the model's memory back now").set_defaults(func=cmd_unload)
    p = sub.add_parser("models", parents=[common, as_json], help="list, discover, add, remove, rename, unload or clean up models, or set the default",
                       description="Without an action: list the configured models.")
    p.set_defaults(func=cmd_models, models_cmd="list")
    msub = p.add_subparsers(dest="models_cmd", metavar="action")
    after = _json_option(top=False)
    msub.add_parser("list", parents=[common, after], help="configured models: size, memory, pinned version")
    q = msub.add_parser("discover", parents=[common, after], help="models on Hugging Face this server can run")
    q.add_argument("--kind", choices=["image"], help="there is only one")
    q.add_argument("--days", type=float, help="updated within this many days (default: any time)")
    q.add_argument("--search", help="text in the repo name, e.g. klein, q6")
    q.add_argument("--author", default="mflux-community", help="Hugging Face account (default mflux-community)")
    q.add_argument("--all", action="store_true", help="also those this server cannot run, as with --search")
    q = msub.add_parser("add", parents=[common, after], help="add a model to config.local.toml, download and pin it",
                        description="Download a model and make it available by name after a restart.")
    q.add_argument("name", help="short name to request it by, e.g. klein-small")
    q.add_argument("repo", nargs="?", help="Hugging Face repo, e.g. mflux-community/flux2-klein-4b-mflux-q6 (not "
                   "needed for a model that came with imagectl and is off)")
    q.add_argument("--family", help="how to run it, when its page on Hugging Face does not tell")
    q.add_argument("--memory-gb", type=float, help="most memory it uses (default: estimated from its size)")
    q = msub.add_parser("remove", parents=[common], help="remove a model and its files (never a default one)")
    q.add_argument("name")
    q.add_argument("--keep-files", action="store_true", help="keep the downloaded files")
    q.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    q = msub.add_parser("unload", parents=[common], help="give a model's memory back now; its next request loads it again")
    q.add_argument("name")
    q = msub.add_parser("default", parents=[common], help="use this model when none is named")
    q.add_argument("name")
    q.add_argument("--for", dest="use", choices=["create", "edit"], default="create",
                   help="for new images (create, the default), or for edits")
    q = msub.add_parser("rename", parents=[common], help="give a model you added another name")
    q.add_argument("name")
    q.add_argument("new_name")
    q = msub.add_parser("clean", parents=[common], help="delete every downloaded model that is not in use")
    q.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")

    p = sub.add_parser("tokens", parents=[common, as_json], help="manage consumer tokens (one per program)",
                       description="Tokens are stored hashed; a new token is shown once. Changes apply at once.")
    tsub = p.add_subparsers(dest="tokens_cmd", required=True, metavar="action")
    json_after = _json_option(top=False)
    tsub.add_parser("add", parents=[common, json_after], help="create a token for a consumer, print it once"
                    ).add_argument("name")
    tsub.add_parser("list", parents=[common, json_after], help="consumer names and creation dates (never the tokens)")
    tsub.add_parser("revoke", parents=[common], help="delete a consumer's token").add_argument("name")
    p.set_defaults(func=cmd_tokens)

    p = sub.add_parser("connect", parents=[common], help="give an agent the image tools (MCP)",
                       description="Register the MCP tools with Claude Code for this user, with a token of their own.")
    p.add_argument("client", choices=["claude-code"])
    p.add_argument("--server-name", default="image-gen", help="name in Claude Code (default image-gen)")
    p.add_argument("--token-name", default="claude-code", help="consumer name of its token (default claude-code)")
    p.add_argument("--replace-token", action="store_true", help="replace an existing registration and token")
    p.set_defaults(func=cmd_connect)

    p = sub.add_parser("config", parents=[common, as_json], help="show the effective configuration")
    p.set_defaults(func=cmd_config)

    p = sub.add_parser("selftest", parents=[common], help="live check: health, tokens, one image, one edit")
    p.set_defaults(func=cmd_selftest)

    p = sub.add_parser("update", parents=[common], help="update packages and models, test, roll back on failure",
                       description="Move Python packages (uv.lock) and models (models.lock.json) to their newest "
                                   "versions released at least --cooldown-days ago, run the tests, restart, "
                                   "self-test; restore the previous versions if anything fails.")
    what = p.add_mutually_exclusive_group()
    what.add_argument("--check", action="store_true", help="only show what would change")
    what.add_argument("--back", action="store_true",
                      help="return to the version before the last update, and turn automatic updates off")
    what.add_argument("--cleanup", action="store_true",
                      help="only remove old downloads; this version and the previous one stay")
    p.add_argument("--cooldown-days", type=float, default=7, help="ignore releases younger than this (default 7)")
    p.add_argument("--no-restart", action="store_true", help="update files but do not restart or self-test")
    p.add_argument("--json", action="store_true", default=False,
                   help="with --check: one JSON object on standard output (for programs)")
    p.set_defaults(func=cmd_update)

    p = sub.add_parser("autoupdate", parents=[common], help="weekly automatic update: enable, disable, status")
    p.add_argument("action", choices=["enable", "disable", "status"])
    p.add_argument("--weekday", default="sun", choices=["sun", "mon", "tue", "wed", "thu", "fri", "sat"],
                   help="day of the week (default sun)")
    p.add_argument("--time", default="02:30", help="HH:MM, local time (default 02:30)")
    p.add_argument("--cooldown-days", type=float, default=7, help="ignore releases younger than this (default 7)")
    p.add_argument("--json", action="store_true", default=False,
                   help="with status: one JSON object on standard output (for programs)")
    p.set_defaults(func=cmd_autoupdate)

    for name, text in (("start", "start the launchd agent"), ("stop", "stop it"),
                       ("restart", "restart it (after a config change)"),
                       ("check", "health 200 and 401 without a token; exit code for monitoring")):
        sub.add_parser(name, parents=[common], help=text).set_defaults(func=cmd_script)
    p = sub.add_parser("logs", parents=[common], help="follow the service log (Ctrl-C to stop)")
    p.add_argument("-n", "--lines", type=int, default=50)
    p.set_defaults(func=cmd_script)
    p = sub.add_parser("install", parents=[common], help="set up the environment and launchd agent (scripts/install.sh)")
    p.add_argument("--no-start", action="store_true")
    p.set_defaults(func=cmd_script)
    p = sub.add_parser("upgrade", parents=[common], help="apply uv.lock, fetch models, restart (scripts/upgrade.sh)")
    p.add_argument("--check", action="store_true", help="only list newer versions of the pinned packages")
    p.set_defaults(func=cmd_script)
    p = sub.add_parser("uninstall", parents=[common], help="remove the launchd agent (scripts/uninstall.sh)")
    p.add_argument("--purge", action="store_true", help="also remove environment, logs, tokens and models")
    p.set_defaults(func=cmd_script)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    as_json = getattr(args, "json", False)
    try:
        return args.func(args) or 0
    except CliError as e:
        if as_json:
            message = str(e)
            emit({"error": {"code": e.code, "message": message[:1].upper() + message[1:]}})
        print(f"error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    except Exception as e:
        if not as_json:
            raise
        emit({"error": {"code": "failed", "message": f"imagectl {args.cmd} failed: {type(e).__name__}: {e}"}})
        return 1


if __name__ == "__main__":
    sys.exit(main())
