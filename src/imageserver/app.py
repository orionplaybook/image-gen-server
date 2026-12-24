"""The HTTP server: OpenAI-style image endpoints, one-time links, and the MCP tools at /mcp."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel
from starlette.datastructures import UploadFile
from starlette.types import ASGIApp, Receive, Scope, Send

from . import __version__
from .config import Config, ModelConfig, base_url, is_loopback
from .jobs import MAX_COUNT, ImageError, ImageJobs, Job, encode
from .hosts import HostCheck, check_names
from .runtime import Runtime
from .tokens import TokenStore

log = logging.getLogger("imageserver")

LINK_PATHS = ("/v1/uploads/", "/v1/files/")  # an unguessable link, no token
FORMATS = {"png": "image/png", "jpeg": "image/jpeg", "webp": "image/webp"}
STATUS = {"busy": 429, "queue_timeout": 503, "memory_short": 503, "generation_failed": 500, "internal": 500,
          "cancelled": 503, "folder_unavailable": 500, "unknown_job": 404, "unknown_upload": 404,
          "upload_used": 409, "file_too_large": 413, "image_too_large": 413}


def _error(status: int, message: str, code: str | None = None, headers: dict | None = None) -> JSONResponse:
    etype = "rate_limit_error" if status == 429 else "server_error" if status >= 500 else "invalid_request_error"
    return JSONResponse({"error": {"message": message, "type": etype, "param": None, "code": code}},
                        status_code=status, headers=headers)


def _image_error(e: ImageError) -> JSONResponse:
    status = STATUS.get(e.code, 400)
    return _error(status, str(e), e.code, {"Retry-After": "30"} if status in (429, 503) else None)


class BodyLimit:
    """Reject request bodies over a limit while they stream in (Content-Length can be absent)."""

    def __init__(self, app: ASGIApp, limit: int):
        self.app, self.limit = app, limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"].startswith("/v1/uploads/"):  # has its own limit
            return await self.app(scope, receive, send)
        # Only edits carry images; everything else is a little JSON.
        limit = self.limit if scope["path"] in ("/v1/images/edits", "/v1/images/upscales") else 2**20
        declared = dict(scope.get("headers") or []).get(b"content-length")
        if declared and declared.isdigit() and int(declared) > limit:
            return await _error(413, f"request body larger than {limit // 2**20} MB")(scope, receive, send)
        seen = 0

        async def counted() -> dict:
            nonlocal seen
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > limit:
                    raise _TooLarge()
            return message

        try:
            await self.app(scope, counted, send)
        except _TooLarge:
            await _error(413, f"request body larger than {limit // 2**20} MB")(scope, receive, send)


class _TooLarge(Exception):
    pass


class ImageRequest(BaseModel):
    """What OpenAI's images API takes. quality, style, moderation and user are accepted and ignored."""
    prompt: str
    model: str | None = None
    n: int | None = 1
    size: str | None = None
    response_format: str | None = None      # "b64_json" (default) or "url"
    output_format: str | None = None        # png (default), jpeg, webp
    output_compression: int | None = None   # quality of jpeg and webp, 1 to 100
    stream: bool | None = False
    seed: int | None = None                 # extension: the same seed and prompt give the same image

    model_config = {"extra": "ignore"}


def create_app(cfg: Config, runtime: Runtime | None = None, tokens: TokenStore | None = None) -> FastAPI:
    from . import mcp_server
    runtime = runtime or Runtime(cfg)
    tokens = tokens or TokenStore(cfg.server.tokens_file)
    jobs = ImageJobs(cfg.images, runtime)
    mcp = mcp_server.build_server(cfg, jobs)

    # On another address the names clients use are not known: refusing them would lock them out.
    check_hosts = is_loopback(cfg.server.host) or bool(cfg.server.allowed_hosts)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if warning := tokens.check_permissions():
            log.warning(warning)
        if tokens.count() == 0:
            log.warning("no tokens in %s: every request will get 401 (add one with imagectl tokens add)", tokens.path)
        await runtime.start()
        await jobs.start()
        if not check_hosts:
            log.warning("listening on %s: any Host and Origin is accepted; set [server] allowed_hosts to the "
                        "names clients use to turn that check on", cfg.server.host)
        log.info("image-server %s ready on %s:%s", __version__, cfg.server.host, cfg.server.port)
        try:
            async with mcp.session_manager.run():
                yield
        finally:
            await jobs.stop()
            await runtime.stop()

    app = FastAPI(title="image-server", version=__version__, lifespan=lifespan, docs_url=None,
                  redoc_url=None, openapi_url=None)
    app.add_middleware(BodyLimit, limit=int(4 * cfg.images.max_upload_mb * 2**20) + 2**20)
    app.state.runtime, app.state.jobs = runtime, jobs

    # --- plumbing ---------------------------------------------------------------------------

    @app.middleware("http")
    async def authenticate(request: Request, call_next):
        started = time.perf_counter()
        request.state.consumer = None
        path = request.url.path
        link = next((p for p in LINK_PATHS if path.startswith(p)), None)
        if path != "/health" and not link:
            auth = request.headers.get("authorization") or ""
            consumer = tokens.consumer(auth[7:].strip()) if auth.lower().startswith("bearer ") else None
            if consumer is None:
                log.info("401 %s %s from %s", request.method, path, request.client.host if request.client else "?")
                return _error(401, "missing or invalid API token", "invalid_api_key", {"WWW-Authenticate": "Bearer"})
            request.state.consumer = consumer
            mcp_server.consumer_var.set(consumer)
            mcp_server.origin_var.set(_origin(request, cfg))
        response = await call_next(request)
        if path != "/health":
            log.info("%s %s %s consumer=%s %.2fs", response.status_code, request.method,
                     f"{link}..." if link else path, request.state.consumer, time.perf_counter() - started)
        return response

    @app.exception_handler(RequestValidationError)
    async def validation(_request: Request, exc: RequestValidationError):
        first = exc.errors()[0] if exc.errors() else {}
        where = ".".join(str(p) for p in first.get("loc", []) if p != "body")
        return _error(400, f"{where}: {first.get('msg', 'invalid request')}".strip(": "))

    @app.exception_handler(HTTPException)
    async def http_error(_request: Request, exc: HTTPException):
        return _error(exc.status_code, str(exc.detail))

    @app.exception_handler(ImageError)
    async def image_error(_request: Request, exc: ImageError):
        return _image_error(exc)

    def model_or_400(name: str | None, edit: bool) -> ModelConfig:
        m = cfg.resolve_for_edit(name) if edit else cfg.resolve(name)
        if m is None:
            raise HTTPException(400, f"unknown model {name!r}; available: {', '.join([*cfg.models, *cfg.aliases])}")
        return m

    def _output(kind: str | None, fmt: str | None, quality: int | None, n: int | None) -> tuple[str, str, int, int]:
        kind, fmt = kind or "b64_json", (fmt or "png").lower()
        if kind not in ("b64_json", "url"):
            raise HTTPException(400, "response_format must be b64_json or url")
        if fmt not in FORMATS:
            raise HTTPException(400, f"output_format must be one of {', '.join(FORMATS)}")
        quality = 90 if quality is None else quality
        if not 1 <= quality <= 100:
            raise HTTPException(400, "output_compression must be 1 to 100")
        n = 1 if n is None else n
        if not 1 <= n <= MAX_COUNT:
            raise HTTPException(400, f"n must be 1 to {MAX_COUNT}")
        return kind, fmt, quality, n

    async def answer(request: Request, body: ImageRequest, sources: list[bytes] | None = None):
        if body.stream:
            raise HTTPException(400, "streaming is not supported")
        kind, fmt, quality, n = _output(body.response_format, body.output_format, body.output_compression, body.n)
        model = model_or_400(body.model, bool(sources))
        if not model.spec.makes:
            raise HTTPException(400, f"{model.name} only enlarges images: POST them to /v1/images/upscales")
        if sources and not model.spec.edits:
            raise HTTPException(400, f"{model.name} cannot edit images; use one of "
                                     f"{', '.join(m.name for m in cfg.models.values() if m.spec.edits)}")
        if cfg.server.log_content:
            log.debug("prompt consumer=%s: %s", request.state.consumer, body.prompt)
        job = await jobs.submit(request.state.consumer, model, body.prompt, size=body.size, count=n,
                                seed=body.seed, sources=sources)
        await job.finished.wait()  # a client that hangs up loses the answer, not the image
        if job.error:
            raise job.error
        return await _reply(job, kind, fmt, quality, _origin(request, cfg))

    async def _reply(job: Job, kind: str, fmt: str, quality: int, origin: str) -> dict:
        data = []
        for i, r in enumerate(job.results):
            item: dict[str, Any] = {"file": r.shown, "seed": r.seed}
            if kind == "url":
                item["url"] = f"{origin}/v1/files/{job.secret}/{i}.{fmt}"
            else:
                item["b64_json"] = base64.b64encode(await asyncio.to_thread(encode, r.path, fmt, quality)).decode()
            data.append(item)
        return {"created": int(time.time()), "data": data, "model": job.model, "output_format": fmt,
                "size": f"{job.width}x{job.height}"}

    # --- routes ---------------------------------------------------------------------------

    versions = _versions(cfg)
    version = _version_string(versions)

    @app.get("/health")
    async def health():
        # "models" is what is in memory right now, usually nothing; "version" changes only when an
        # update is applied, so a nightly check can compare it. "pid" and "worker_pid" let
        # `imagectl status` name the processes (the worker's is null when no model is in memory).
        return {"status": "ok", "models": runtime.loaded(), "queued": runtime.queued(), "version": version,
                "versions": versions, "pid": os.getpid(), "worker_pid": runtime.worker_pid()}

    @app.get("/v1/models")
    async def list_models():
        data = [{"id": m.name, "object": "model", "created": 0, "owned_by": "image-server", "repo": m.repo,
                 "edits": m.spec.edits, "upscales": m.spec.upscales, "default": m.name == cfg.images.default, "loaded": m.name in runtime.loaded(),
                 "aliases": sorted(a for a, t in cfg.aliases.items() if t == m.name), "notes": m.notes}
                for m in cfg.models.values()]
        data += [{"id": a, "object": "model", "created": 0, "owned_by": "image-server", "alias_of": t}
                 for a, t in cfg.aliases.items()]
        return {"object": "list", "data": data}

    @app.post("/v1/images/generations")
    async def generations(request: Request, body: ImageRequest):
        return await answer(request, body)

    @app.post("/v1/images/edits")
    async def edits(request: Request):
        """Multipart, as OpenAI's clients send it: `image` or `image[]`, one or more times."""
        fields, sources = await _form(request)
        try:
            body = ImageRequest(**fields)
        except ValueError as e:
            first = e.errors()[0]
            raise HTTPException(400, f"{'.'.join(map(str, first['loc']))}: {first['msg']}") from None
        return await answer(request, body, sources)

    @app.post("/v1/images/upscales")
    async def upscales(request: Request):
        """Not an OpenAI route. Multipart: one `image`, and optionally `scale`, `response_format`,
        `output_format`."""
        fields, sources = await _form(request)
        kind, fmt, quality, _ = _output(fields.get("response_format"), fields.get("output_format"), None, 1)
        try:
            scale = float(fields["scale"]) if "scale" in fields else None
        except ValueError:
            raise HTTPException(400, "scale must be a number") from None
        if len(sources) != 1:
            raise HTTPException(400, "image: send exactly one image file")
        if (model := cfg.upscaler()) is None:
            raise HTTPException(400, "no upscaling model is configured")
        job = await jobs.submit(request.state.consumer, model, "upscaled", sources=sources, scale=scale, seed=0)
        await job.finished.wait()
        if job.error:
            raise job.error
        return await _reply(job, kind, fmt, quality, _origin(request, cfg))

    async def _form(request: Request) -> tuple[dict[str, str], list[bytes]]:
        form = await request.form(max_files=8, max_fields=40)
        if form.get("mask"):
            raise HTTPException(400, "mask is not supported; say in the prompt what should change")
        files = [f for key in ("image", "image[]") for f in form.getlist(key)]
        if not files or not all(isinstance(f, UploadFile) for f in files):
            raise HTTPException(400, "image: send one or more image files")
        sources = []
        for f in files:
            data = await f.read()
            if len(data) > cfg.images.max_upload_mb * 2**20:
                raise ImageError("file_too_large", f"image larger than {cfg.images.max_upload_mb:g} MB")
            sources.append(data)
        fields = {k: v for k, v in form.items() if isinstance(v, str) and v != ""}
        await form.close()
        return fields, sources

    @app.post("/v1/unload")
    async def unload(model: str | None = None):
        """Give the model's memory back now. It waits for a running image; with ?model=NAME it takes
        only that model out, and is refused while an image is being made."""
        if model and runtime.queued():
            raise HTTPException(409, "An image is being made now. Unload the model when it is done.")
        return {"unloaded": await runtime.unload(model)}

    @app.put("/v1/uploads/{uid}")
    async def upload(uid: str, request: Request):
        return {"status": "ok", "bytes": await jobs.receive(uid, request.stream())}

    @app.get("/v1/files/{secret}/{name}")
    async def download(secret: str, name: str):
        m = re.fullmatch(r"(\d)\.(png|jpeg|webp)", name)
        path = jobs.by_secret(secret, int(m[1])) if m else None
        if path is None:
            return _error(404, "unknown or expired link")
        try:
            data = await asyncio.to_thread(encode, path, m[2])
        except OSError:
            return _error(404, "the image was moved or deleted")
        return Response(data, media_type=FORMATS[m[2]], headers={
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f'inline; filename="{path.stem}.{m[2]}"'})

    app.router.routes.extend(mcp_server.http_app(mcp).routes)
    if check_hosts:  # added last, so it comes first
        app.add_middleware(HostCheck, names=[*cfg.server.allowed_hosts, *check_names([cfg.server.host or "localhost"])], error=_error, log=log)
    return app


def _origin(request: Request, cfg: Config) -> str:
    """The address this client reached us at (a container uses another name than this Mac does),
    so the links handed to it work from where it runs."""
    host = request.headers.get("host", "")
    if re.fullmatch(r"[A-Za-z0-9._-]+(:\d+)?|\[[0-9A-Fa-f:]+\](:\d+)?", host):
        return f"{request.url.scheme}://{host}"
    return base_url(cfg.server)


def _versions(cfg: Config) -> dict:
    """Server and engine versions, and the pinned commit of every configured model."""
    from importlib.metadata import PackageNotFoundError, version

    from . import modellock

    def pkg(name: str) -> str:
        try:
            return version(name)
        except PackageNotFoundError:
            return "?"
    pins = modellock.load()
    return {"image-server": __version__, "mflux": pkg("mflux"), "mlx": pkg("mlx"),
            "models": {m.name: (pins.get(m.repo, {}).get("revision") or "unpinned")[:12] for m in cfg.models.values()}}


def _version_string(v: dict) -> str:
    """One stable line; the last part is a short hash of the model pins, so a model update changes it."""
    import hashlib
    pins = hashlib.sha256(json.dumps(v["models"], sort_keys=True).encode()).hexdigest()[:8]
    return f"{v['image-server']} mflux {v['mflux']} mlx {v['mlx']} models {pins}"
