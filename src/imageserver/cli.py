"""imagectl: one command for everything you can do with image-server.

  imagectl status                      is it running, is a model in memory
  imagectl create "a red fox"          make an image and print where it was saved
  imagectl edit photo.jpg "at night"   change an image
  imagectl models [list|clean]         configured models, their size and pinned version
  imagectl unload                      give the model's memory back now
  imagectl tokens add|list|revoke      manage consumer tokens
  imagectl connect claude-code         give Claude Code the image tools (MCP)
  imagectl config                      what is configured
  imagectl selftest                    live check, image included
  imagectl update [--check]            update packages and models (tested, rolled back on failure)
  imagectl autoupdate enable|disable|status   weekly automatic update
  imagectl start|stop|restart|logs|check|install|upgrade|uninstall

Run `imagectl <command> --help` for the options of each command.

Talking to the service needs a token. imagectl uses, in order: --token, $IMAGE_SERVER_TOKEN, or
its own token, which it creates on first use (consumer "imagectl") and keeps next to the token
store, readable by you only. The server address comes from the config, or --url /
$IMAGE_SERVER_URL (for example http://other-mac:8120).
"""

from __future__ import annotations

import argparse
import base64
import json
import mimetypes
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from .config import PROJECT_DIR, load_config, warnings
from .tokens import TokenStore

CLI_CONSUMER = "imagectl"
SCRIPTS = PROJECT_DIR / "scripts"


class CliError(Exception):
    pass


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
    return config_base_url(load_config(args.config).server)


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
    return load_config(args.config).server.tls_cert or None


def run_script(name: str, *extra: str) -> int:
    return subprocess.call(["/bin/bash", str(SCRIPTS / name), *extra])


# --- commands -----------------------------------------------------------------------------

def cmd_status(args) -> int:
    url = base_url(args)
    label = os.environ.get("IMAGE_SERVER_LABEL", "local.image-server")
    out = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{label}"], capture_output=True, text=True)
    if out.returncode == 0:
        info = {k.strip(): v.strip() for line in out.stdout.splitlines()
                if line.startswith("\t") and not line.startswith("\t\t") and " = " in line
                for k, v in [line.split(" = ", 1)]}
        print(f"launchd agent {label}: {info.get('state', '?')}"
              + (f", pid {info['pid']}" if "pid" in info else "")
              + (f", started {info.get('runs', '?')} time(s)" if "runs" in info else ""))
    else:
        print(f"launchd agent {label}: not loaded (imagectl install, or imagectl start)")
    try:
        status, _, data = Client(url, None, timeout=5, cafile=_cafile(args)).request("GET", "/health")
    except CliError:
        print(f"service: not answering on {url}")
        return 1
    health = json.loads(data) if status == 200 else {}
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


def cmd_models(args) -> int:
    from . import modellock
    cfg = load_config(args.config)
    sizes = modellock.cached_repos()
    unused = sorted(r for r in modellock.downloaded() & set(sizes) if r not in modellock.required_repos(cfg))
    if args.models_cmd == "clean":
        if not unused:
            print("nothing to clean: every model downloaded for image-server is in use")
            return 0
        for r in unused:
            print(f"  {sizes[r] / 1e9:5.1f} GB  {r}")
        if not args.yes and input(f"Delete these {len(unused)} unused models? [y/N] ").strip().lower() != "y":
            return 1
        for r in unused:
            modellock.delete_cached(r)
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
    store = TokenStore(load_config(args.config).server.tokens_file)
    if args.tokens_cmd == "add":
        try:
            token = store.add(args.name)
        except ValueError as e:
            raise CliError(str(e)) from None
        print(f"Token for {args.name!r} (shown once; store it with that program):", file=sys.stderr)
        print(token)
    elif args.tokens_cmd == "list":
        names = store.names()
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


def cmd_config(args) -> int:
    cfg = load_config(args.config)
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
    from .updater import Updater
    u = Updater(args.config, cooldown_days=args.cooldown_days,
                log=lambda m: print(m, flush=True))
    if args.check:
        changes = u.check()
        for r in changes["runtime"]:
            print(f"{r['name']}: {r['old']} -> {r['new']} (released {r['released']})")
        for p in changes["packages"]:
            print(f"package {p['name']}: {p['old'] or '-'} -> {p['new'] or 'removed'}"
                  + (f" (released {p['released']})" if p.get("released") else ""))
        for m in changes["models"]:
            print(f"model {m['repo']}: {(m['old'] or '-')[:10]} -> {m['new'][:10]} ({m['date']})")
        for w in changes["waiting"]:
            print(f"waiting (released {w['released']}; younger than {args.cooldown_days:g} days, or date unknown): "
                  f"{w['name']} {w['old']} -> {w['new']}")
        if not changes["runtime"] and not changes["packages"] and not changes["models"]:
            print(f"up to date (counting releases at least {args.cooldown_days:g} days old)")
        return 0
    status = u.apply(restart=not args.no_restart)
    return 0 if status["result"] in ("updated", "up-to-date") else 1


def cmd_autoupdate(args) -> int:
    from . import updater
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
    sub.add_parser("status", parents=[common], help="is the service running, is a model in memory").set_defaults(func=cmd_status)
    for name, func, text in (("create", cmd_create, "make an image from a description"),
                             ("edit", cmd_edit, "change one image, or combine up to four")):
        p = sub.add_parser(name, parents=[common], help=text)
        if name == "edit":
            p.add_argument("images", nargs="+", help="source image(s)")
        p.add_argument("prompt", help="what to draw or change ('-' reads it from standard input)")
        p.add_argument("-o", "--output", help="also save here (.png, .jpg or .webp)")
        p.add_argument("--overwrite", action="store_true", help="replace the -o file if it exists")
        p.add_argument("--model", help="model name (default: the configured one)")
        p.add_argument("--size", help="square, landscape, portrait, wide, tall or WIDTHxHEIGHT")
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
    p = sub.add_parser("models", parents=[common], help="list the models, or delete unused downloads")
    p.add_argument("models_cmd", nargs="?", choices=["list", "clean"], default="list")
    p.add_argument("--yes", action="store_true", help="clean without asking")
    p.set_defaults(func=cmd_models)

    p = sub.add_parser("tokens", parents=[common], help="manage consumer tokens (one per program)",
                       description="Tokens are stored hashed; a new token is shown once. Changes apply at once.")
    tsub = p.add_subparsers(dest="tokens_cmd", required=True, metavar="action")
    tsub.add_parser("add", parents=[common], help="create a token for a consumer, print it once").add_argument("name")
    tsub.add_parser("list", parents=[common], help="consumer names and creation dates (never the tokens)")
    tsub.add_parser("revoke", parents=[common], help="delete a consumer's token").add_argument("name")
    p.set_defaults(func=cmd_tokens)

    p = sub.add_parser("connect", parents=[common], help="give an agent the image tools (MCP)",
                       description="Register the MCP tools with Claude Code for this user, with a token of their own.")
    p.add_argument("client", choices=["claude-code"])
    p.add_argument("--server-name", default="image-gen", help="name in Claude Code (default image-gen)")
    p.add_argument("--token-name", default="claude-code", help="consumer name of its token (default claude-code)")
    p.add_argument("--replace-token", action="store_true", help="replace an existing registration and token")
    p.set_defaults(func=cmd_connect)

    p = sub.add_parser("config", parents=[common], help="show the effective configuration")
    p.set_defaults(func=cmd_config)

    p = sub.add_parser("selftest", parents=[common], help="live check: health, tokens, one image, one edit")
    p.set_defaults(func=cmd_selftest)

    p = sub.add_parser("update", parents=[common], help="update packages and models, test, roll back on failure",
                       description="Move Python packages (uv.lock) and models (models.lock.json) to their newest "
                                   "versions released at least --cooldown-days ago, run the tests, restart, "
                                   "self-test; restore the previous versions if anything fails.")
    p.add_argument("--check", action="store_true", help="only show what would change")
    p.add_argument("--cooldown-days", type=float, default=7, help="ignore releases younger than this (default 7)")
    p.add_argument("--no-restart", action="store_true", help="update files but do not restart or self-test")
    p.set_defaults(func=cmd_update)

    p = sub.add_parser("autoupdate", parents=[common], help="weekly automatic update: enable, disable, status")
    p.add_argument("action", choices=["enable", "disable", "status"])
    p.add_argument("--weekday", default="sun", choices=["sun", "mon", "tue", "wed", "thu", "fri", "sat"],
                   help="day of the week (default sun)")
    p.add_argument("--time", default="02:30", help="HH:MM, local time (default 02:30)")
    p.add_argument("--cooldown-days", type=float, default=7, help="ignore releases younger than this (default 7)")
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
    try:
        return args.func(args) or 0
    except CliError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
