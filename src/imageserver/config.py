"""Configuration: config.toml in the project folder, overlaid by config.local.toml if there is one
(this machine's settings, never committed). Either may name one more file to overlay with
`include = "~/somewhere/private.toml"`, for settings that should live outside the project.
IMAGE_SERVER_CONFIG points at another base file. No secrets live in any of them."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .engines import FAMILIES, Family
from .hosts import check_names

PROJECT_DIR = Path(__file__).resolve().parents[2]


@dataclass
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 8120
    tokens_file: Path = Path("~/.config/image-server/tokens.json")
    log_dir: Path = Path("~/Library/Logs/image-server")
    log_content: bool = False          # debug only: log prompts
    tls_cert: str = ""                 # PEM certificate and key: serve HTTPS (required off loopback)
    tls_key: str = ""
    allow_plain_http_remote: bool = False  # explicit opt-in to plain HTTP on a non-loopback address
    allowed_hosts: list[str] = field(default_factory=list)  # more names a request may use (see hosts.py)

UPSCALE_BASE_MP = 4.2      # 2048x2048
UPSCALE_GB_PER_MP = 0.6    # measured 0.55, from 1 to 9.4 megapixels


@dataclass
class Folders:
    """Where one client's images go, and which of its files it may name by path."""
    output_dir: Path = Path("~/Pictures/image-gen")
    client_dir: str = ""               # what the client calls output_dir, if it runs in a container
    image_dirs: list[Path] = field(default_factory=list)      # more folders it may edit images from
    path_map: dict[str, Path] = field(default_factory=dict)   # the client's folder -> the same one here


@dataclass
class ImagesConfig:
    default: str = ""
    edit_default: str = ""             # for edits, when the default cannot edit; "" = first that can
    folders: Folders = field(default_factory=Folders)
    consumers: dict[str, Folders] = field(default_factory=dict)  # token name -> its own, instead of the above
    min_free_gb: float = 3             # must stay free next to a model, or it is not started
    stop_below_gb: float = 1.5         # free memory under which a running model is ended
    idle_unload_s: float = 300
    max_queue: int = 12                # requests waiting or running, all clients together
    queue_timeout_s: float = 900
    request_timeout_s: float = 600     # one image, without loading
    max_pixels: int = 2_360_000        # e.g. 1536x1536
    max_prompt_chars: int = 8000
    max_upload_mb: float = 30          # one source image
    keep_minutes: float = 60           # jobs, links and uploads (saved images stay for good)
    preview_px: int = 768              # longest side of the preview an agent sees
    save_prompt: bool = False          # write the prompt into the PNG's metadata

    def folders_for(self, consumer: str) -> Folders:
        return self.consumers.get(consumer, self.folders)


@dataclass
class ModelConfig:
    name: str
    repo: str
    family: str
    memory_gb: float                   # most memory it was measured to use
    steps: int = 0                     # 0 = what the family needs
    notes: str = ""
    extra_repos: list[str] = field(default_factory=list)
    only_by_name: bool = False         # the server never picks or suggests it, e.g. because of its licence

    @property
    def spec(self) -> Family:
        return FAMILIES[self.family]

    def memory_for(self, width: int, height: int) -> float:
        """memory_gb covers drawing at any size, and enlarging to UPSCALE_BASE_MP; beyond, it grows."""
        extra = width * height / 1e6 - UPSCALE_BASE_MP if self.spec.upscales else 0
        return self.memory_gb + max(0.0, extra) * UPSCALE_GB_PER_MP


@dataclass
class Config:
    server: ServerConfig
    images: ImagesConfig
    models: dict[str, ModelConfig]
    aliases: dict[str, str]
    source: list[Path]
    unknown: list[str] = field(default_factory=list)   # settings nothing reads: probably typos
    off: dict[str, tuple[str, str]] = field(default_factory=dict)  # models with enabled = false: (table, repo)
    off_about: dict[str, dict] = field(default_factory=dict)  # what their tables say of them

    def resolve(self, name: str | None) -> ModelConfig | None:
        name = name or self.images.default
        name = self.aliases.get(name, name)
        return self.models.get(name) or next((m for m in self.models.values() if m.repo == name), None)

    def upscaler(self) -> ModelConfig | None:
        return next((m for m in self.models.values() if m.spec.upscales), None)

    def resolve_for_edit(self, name: str | None) -> ModelConfig | None:
        """Like resolve(), but no name or a general one (an alias) never ends at a model that cannot
        edit. Only asking for such a model by its own name does, and is then refused."""
        m = self.resolve(name)
        if m and not m.spec.edits and (not name or name in self.aliases):
            m = self.models.get(self.images.edit_default) or next(
                (x for x in self.models.values() if x.spec.edits and not x.only_by_name), m)
        return m


LOOPBACK = {"127.0.0.1", "::1", "localhost"}


def is_loopback(host: str) -> bool:
    return host in LOOPBACK or host.startswith("127.")


def base_url(server: ServerConfig) -> str:
    """URL a local client uses to reach this server (loopback when it listens everywhere)."""
    scheme = "https" if server.tls_cert and server.tls_key else "http"
    host = "127.0.0.1" if server.host in ("0.0.0.0", "::", "") else server.host
    return f"{scheme}://{host}:{server.port}"


def _folder(value: Any, setting: str) -> Path:
    path = Path(str(value)).expanduser()
    if not path.is_absolute() or path == Path("/"):
        raise ValueError(f"[images] {setting}: {value!r} must be an absolute folder (or start with ~), not /")
    return path


def _folders(raw: dict[str, Any], where: str, output_required: bool) -> Folders:
    """One table's folder settings: `where` is "" for [images], or "consumers.<name>."."""
    if not isinstance(raw, dict):
        raise ValueError(f"[images] {where.rstrip('.')}: must be a table")
    if output_required and "output_dir" not in raw:
        # Falling back to the shared folder would mix this client's images with everybody's.
        raise ValueError(f"[images] {where}output_dir is missing")
    dirs, mapped, client = raw.get("image_dirs", []), raw.get("path_map", {}), raw.get("client_dir", "")
    if not isinstance(dirs, list) or not isinstance(mapped, dict):
        raise ValueError(f"[images] {where}image_dirs must be a list of folders, {where}path_map a table")
    for name in [*mapped, *([client] if client else [])]:
        if not str(name).startswith("/") or name == "/":
            raise ValueError(f"[images] {where}{name!r}: the client's folder must be an absolute path, not /")
    return Folders(_folder(raw.get("output_dir", Folders.output_dir), where + "output_dir"), client.rstrip("/"),
                   [_folder(d, where + "image_dirs") for d in dirs],
                   {k: _folder(v, where + "path_map") for k, v in mapped.items()})


def warnings(cfg: Config, tokens: set[str]) -> list[str]:
    """Settings that are valid but probably not what was meant. A consumer entry under a wrong name
    matters: the real consumer then shares the common folder."""
    out = [f"{u}: unknown setting, ignored" for u in cfg.unknown]
    for where, f in [("[images]", cfg.images.folders)] + [(f"[images.consumers.{n!r}]", f)
                                                         for n, f in cfg.images.consumers.items()]:
        if not f.output_dir.is_dir() and not f.output_dir.parent.is_dir():
            out.append(f"{where}: neither {f.output_dir} nor the folder above it exists")
        out += [f"{where}: no such folder: {d}" for d in (*f.image_dirs, *f.path_map.values()) if not d.is_dir()]
    return out + [f"[images.consumers.{n!r}]: no token has this name (see imagectl tokens list)"
                  for n in cfg.images.consumers if n not in tokens]


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def _read(path: Path, sources: list[Path], text: str | None = None) -> dict:
    data = tomllib.loads(path.read_text() if text is None else text)
    sources.append(path)
    if include := data.pop("include", None):
        extra = Path(include).expanduser()
        # Missing is an error: without it every client would silently share one folder.
        data = _merge(data, tomllib.loads(extra.read_text()))
        sources.append(extra)
    return data


def load_config(path: str | os.PathLike | None = None, local_text: str | None = None) -> Config:
    """`local_text` stands in for config.local.toml: a change can be tried before it is written."""
    base = Path(path or os.environ.get("IMAGE_SERVER_CONFIG") or PROJECT_DIR / "config.toml")
    sources: list[Path] = []
    data = _read(base, sources)
    local = base.with_name("config.local.toml")
    if local_text is not None or local.exists():
        data = _merge(data, _read(local, sources, local_text))

    unknown = [f"[{k}]" for k in data if k not in ("server", "images", "models", "aliases")]
    s = data.get("server", {})
    unknown += [f"[server] {k}" for k in s if k not in ServerConfig.__dataclass_fields__]
    server = ServerConfig(**{k: v for k, v in s.items() if k in ServerConfig.__dataclass_fields__})
    server.tokens_file = Path(str(server.tokens_file)).expanduser()
    server.log_dir = Path(str(server.log_dir)).expanduser()
    for attr in ("tls_cert", "tls_key"):
        if getattr(server, attr):
            setattr(server, attr, str(Path(getattr(server, attr)).expanduser()))
    server.allowed_hosts = check_names(server.allowed_hosts)

    raw = data.get("images", {})
    plain = set(ImagesConfig.__dataclass_fields__) - {"folders", "consumers"}
    images = ImagesConfig(**{k: v for k, v in raw.items() if k in plain})
    images.folders = _folders(raw, "", output_required=False)
    consumers = raw.get("consumers", {})
    if not isinstance(consumers, dict):
        raise ValueError("[images] consumers: must hold one table per token name")
    images.consumers = {n: _folders(c, f"consumers.{n}.", output_required=True) for n, c in consumers.items()}
    unknown += [f"[images] {k}" for k in raw if k not in plain | set(Folders.__dataclass_fields__) | {"consumers"}]
    unknown += [f"[images.consumers.{n!r}] {k}" for n, c in consumers.items() for k in c
                if k not in Folders.__dataclass_fields__]

    models, off, off_about = {}, {}, {}
    for name, m in data.get("models", {}).items():
        if m.get("enabled", True) is False:
            if m.get("repo"):
                off[name] = (f"models.{name}", m["repo"])
                off_about[name] = m
            continue
        if m.get("family") not in FAMILIES:
            raise ValueError(f"[models.{name}] family must be one of {', '.join(FAMILIES)}")
        models[name] = ModelConfig(name=name, repo=m["repo"], family=m["family"], memory_gb=float(m["memory_gb"]),
                                   steps=int(m.get("steps", 0)) or FAMILIES[m["family"]].steps,
                                   notes=m.get("notes", ""), extra_repos=list(m.get("extra_repos", [])),
                                   only_by_name=bool(m.get("only_by_name", False)))
    aliases = dict(data.get("aliases", {}))
    for alias, target in aliases.items():
        if target not in models:
            raise ValueError(f"alias {alias!r} points at unknown model {target!r}")
    if images.default not in models:
        raise ValueError(f"[images] default {images.default!r} is not a configured model")
    if not models[images.default].spec.makes:
        raise ValueError(f"[images] default {images.default!r} only enlarges images")
    if images.edit_default and not (images.edit_default in models and models[images.edit_default].spec.edits):
        raise ValueError(f"[images] edit_default {images.edit_default!r} is not a configured model that can edit")
    return Config(server, images, models, aliases, sources, unknown, off, off_about)
