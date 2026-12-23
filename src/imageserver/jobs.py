"""Image requests: which source images a client may use, the jobs, and where results are saved.

A source image reaches the server as an upload (a one-time link), as a path in a folder that client
may name, or in the request itself. Whatever it is, the worker only ever sees a PNG this module made
from it. Results are saved in the client's own output folder and never deleted or overwritten here;
jobs and links are forgotten after [images].keep_minutes.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import io
import logging
import math
import os
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageOps, PngImagePlugin

from . import __version__
from .config import Folders, ImagesConfig, ModelConfig
from .runtime import Busy, EngineError, MemoryShort, QueueTimeout, Runtime

log = logging.getLogger("imageserver")
UPLOAD_PREFIX = "upload:"
MAX_OPEN_UPLOADS = 8   # per consumer
MAX_ACTIVE_JOBS = 4    # per consumer
MAX_COUNT = 4          # images per request
READABLE = ("PNG", "JPEG", "WEBP", "GIF", "BMP", "TIFF")
MAX_SOURCE_PIXELS = 100_000_000   # a 100-megapixel photo; more is refused before it is decoded
SOURCE_PIXELS = 1_048_576         # what models are given: more costs memory and gains nothing
SHAPES = {"square": (1024, 1024), "landscape": (1280, 832), "portrait": (832, 1280), "wide": (1344, 768),
          "tall": (768, 1344)}
MIN_SIDE, MAX_SIDE = 256, 2048


class ImageError(Exception):
    """A problem the caller can act on; agents see `code` in brackets in front of the message."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass
class Upload:
    id: str
    consumer: str
    path: Path
    expires: float
    state: str = "waiting"             # waiting -> receiving -> ready


@dataclass
class Result:
    path: Path                         # on this Mac
    shown: str                         # the path under the client's own name for the folder
    seed: int
    seconds: float


@dataclass
class Job:
    id: str
    secret: str                        # names its download links
    consumer: str
    model: str
    width: int
    height: int
    count: int
    status: str = "queued"             # queued -> running -> done | failed
    stage: str = ""
    step: int = 0
    steps: int = 0
    results: list[Result] = field(default_factory=list)
    error: ImageError | None = None
    expires: float = float("inf")
    finished: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None


def ratio_size(a: int, b: int) -> tuple[float, float]:
    """About one megapixel in the proportions a:b: exactly those when a size near that has them."""
    a, b = a // (g := math.gcd(a, b)), b // g
    k = max(1, round((SOURCE_PIXELS / (256 * a * b)) ** 0.5))   # sides are multiples of 16
    if 0.6 < 256 * a * b * k * k / SOURCE_PIXELS < 1.5 and 16 * max(a, b) * k <= MAX_SIDE:
        return 16 * a * k, 16 * b * k
    return (SOURCE_PIXELS * a / b) ** 0.5, (SOURCE_PIXELS * b / a) ** 0.5


def parse_size(size: str | None, max_pixels: int, like: tuple[int, int] | None = None) -> tuple[int, int]:
    """Width and height from "1024x1024", "16:9", a shape name, or nothing (the proportions of `like`)."""
    size = (size or "auto").strip().lower()
    if size == "auto":
        if like is None:
            return SHAPES["square"]
        ratio = min(max(like[0] / like[1], 0.4), 2.5)
        w, h = (SOURCE_PIXELS * ratio) ** 0.5, (SOURCE_PIXELS / ratio) ** 0.5
    elif size in SHAPES:
        w, h = SHAPES[size]
    elif m := re.fullmatch(r"(\d{2,5})\s*[x×]\s*(\d{2,5})", size):
        w, h = int(m[1]), int(m[2])
    elif m := re.fullmatch(r"([1-9]\d?)\s*:\s*([1-9]\d?)", size):
        w, h = ratio_size(int(m[1]), int(m[2]))
        if not 1 / 4 <= w / h <= 4:
            raise ImageError("bad_size", "an aspect ratio must be between 1:4 and 4:1")
    else:
        raise ImageError("bad_size", f"size must be WIDTHxHEIGHT, an aspect ratio such as 16:9, auto or one of {', '.join(SHAPES)}")
    w, h = round(w / 16) * 16, round(h / 16) * 16
    if not (MIN_SIDE <= min(w, h) and max(w, h) <= MAX_SIDE) or w * h > max_pixels:
        raise ImageError("bad_size", f"each side must be {MIN_SIDE} to {MAX_SIDE} pixels and the whole image at "
                                     f"most {max_pixels / 1e6:.1f} megapixels")
    return w, h


def _heic_to_png(data: bytes) -> bytes:
    """iPhone photos: macOS reads them, Pillow does not."""
    with tempfile.TemporaryDirectory(prefix="image-server-") as tmp:
        src, dst = Path(tmp) / "in.heic", Path(tmp) / "out.png"
        src.write_bytes(data)
        subprocess.run(["/usr/bin/sips", "-s", "format", "png", str(src), "--out", str(dst)],
                       capture_output=True, timeout=60, check=True)
        return dst.read_bytes()


def clean_source(data: bytes, target: Path, max_pixels: int = SOURCE_PIXELS) -> tuple[int, int]:
    """Decode an untrusted image and write it as a plain, upright RGB PNG of at most max_pixels.
    Returns its original (upright) size."""
    try:
        if data[4:8] == b"ftyp" and data[8:12] in (b"heic", b"heix", b"mif1", b"msf1", b"hevc"):
            data = _heic_to_png(data)
        with Image.open(io.BytesIO(data), formats=READABLE) as im:
            if im.width * im.height > MAX_SOURCE_PIXELS:
                raise ImageError("image_too_large", "the image has more than 100 megapixels")
            im = ImageOps.exif_transpose(im)
            size = im.size
            if im.mode in ("RGBA", "LA", "P"):  # see-through parts become white, not black
                im = im.convert("RGBA")
                im = Image.alpha_composite(Image.new("RGBA", im.size, "white"), im)
            im = im.convert("RGB")
            if (scale := (max_pixels / (im.width * im.height)) ** 0.5) < 1:
                im = im.resize((max(1, round(im.width * scale)), max(1, round(im.height * scale))), Image.LANCZOS)
            im.save(target, format="PNG", compress_level=1)
            return size
    except ImageError:
        raise
    except Exception:
        raise ImageError("not_an_image", "this is not an image the server can read (PNG, JPEG, WebP, GIF, BMP, "
                                         "TIFF or HEIC)") from None


def upscaled_size(size: tuple[int, int], scale: float | None) -> tuple[int, int]:
    """Any size may be asked for; whether it fits in memory is checked when its turn comes."""
    scale = 2.0 if scale is None else scale
    if not (math.isfinite(scale) and scale > 1):
        raise ImageError("bad_scale", "scale must be a number above 1, such as 2")
    w, h = int(size[0] * scale) // 2 * 2, int(size[1] * scale) // 2 * 2
    if min(w, h) < 64:
        raise ImageError("image_too_small", "the image is too small to enlarge")
    return w, h


def file_name(prompt: str, now: dt.datetime | None = None) -> str:
    """20261219-140533-a-red-fox-under-a-birch-3f9a.png: sorts by time, tells what it shows."""
    plain = unicodedata.normalize("NFKD", prompt).encode("ascii", "ignore").decode().lower()
    words = re.sub(r"[^a-z0-9]+", "-", plain).strip("-")[:48].rsplit("-", 1 if len(plain) > 48 else 0)[0]
    return f"{(now or dt.datetime.now()):%Y%m%d-%H%M%S}-{words or 'image'}-{secrets.token_hex(2)}.png"


class ImageJobs:
    def __init__(self, cfg: ImagesConfig, runtime: Runtime):
        self.cfg, self.runtime = cfg, runtime
        self.uploads: dict[str, Upload] = {}
        self.jobs: dict[str, Job] = {}
        self._spool: Path | None = None
        self._reaper: asyncio.Task | None = None

    async def start(self) -> None:
        self._spool = Path(tempfile.mkdtemp(prefix="image-server-"))  # mode 700
        self._reaper = asyncio.create_task(self._reap())

    async def stop(self) -> None:
        tasks = [t for t in (self._reaper, *(j.task for j in self.jobs.values())) if t and not t.done()]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._spool:
            shutil.rmtree(self._spool, ignore_errors=True)

    async def _reap(self) -> None:
        while True:
            await asyncio.sleep(30)
            self.expire()

    def expire(self, now: float | None = None) -> None:
        now = now or time.monotonic()
        for u in [u for u in self.uploads.values() if u.expires < now and u.state != "receiving"]:
            del self.uploads[u.id]
            u.path.unlink(missing_ok=True)
        for j in [j for j in self.jobs.values() if j.expires < now]:
            del self.jobs[j.id]  # its images stay where they were saved

    def _ttl(self) -> float:
        return time.monotonic() + self.cfg.keep_minutes * 60

    # --- uploads ------------------------------------------------------------------------

    def new_upload(self, consumer: str) -> Upload:
        self.expire()
        if sum(u.consumer == consumer for u in self.uploads.values()) >= MAX_OPEN_UPLOADS:
            raise ImageError("too_many_uploads", f"{MAX_OPEN_UPLOADS} uploads are already open; use one of "
                                                 f"them, or wait (they expire after {self.cfg.keep_minutes:g} minutes)")
        uid = secrets.token_urlsafe(24)
        assert self._spool is not None
        self.uploads[uid] = u = Upload(uid, consumer, self._spool / uid, self._ttl())
        return u

    async def receive(self, uid: str, chunks) -> int:
        """Store the body of one PUT. The link works once; a failed transfer can be retried."""
        self.expire()
        u = self.uploads.get(uid)
        if u is None:
            raise ImageError("unknown_upload", "unknown or expired upload link")
        if u.state != "waiting":
            raise ImageError("upload_used", "this upload link was already used")
        u.state, limit, body = "receiving", int(self.cfg.max_upload_mb * 2**20), bytearray()
        try:
            async for chunk in chunks:
                body += chunk
                if len(body) > limit:
                    raise ImageError("file_too_large", f"file larger than {self.cfg.max_upload_mb:g} MB")
            if not body:
                raise ImageError("empty_file", "the upload was empty")
            await asyncio.to_thread(u.path.write_bytes, body)
            u.state, u.expires = "ready", self._ttl()
            return len(body)
        finally:
            if u.state != "ready":
                u.state = "waiting"

    # --- source images ------------------------------------------------------------------

    def read(self, file: str, consumer: str) -> bytes:
        """The bytes of "upload:<id>" or of a path in one of the client's folders."""
        file = file.strip()
        if file.startswith(UPLOAD_PREFIX):
            u = self.uploads.get(file[len(UPLOAD_PREFIX):])
            if u is None or u.consumer != consumer:
                raise ImageError("unknown_upload", "unknown or expired upload; call prepare_upload again")
            if u.state != "ready":
                raise ImageError("upload_missing", "nothing was uploaded yet: send the file to the upload_url first")
            return u.path.read_bytes()
        real = self._allowed(file, consumer)
        try:
            # O_NONBLOCK: a named pipe must not hang the open; fstat below refuses it.
            fd = os.open(real, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        except FileNotFoundError:
            raise ImageError("file_not_found", f"no such file: {file}") from None
        except OSError as e:
            raise ImageError("file_unreadable", f"the server may not read {file} ({e.strerror}). macOS restricts some "
                             "folders for background services; use prepare_upload instead") from None
        with os.fdopen(fd, "rb") as f:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise ImageError("not_a_file", f"not a regular file: {file}")
            if st.st_size > self.cfg.max_upload_mb * 2**20:
                raise ImageError("file_too_large", f"file larger than {self.cfg.max_upload_mb:g} MB")
            return f.read()

    def _allowed(self, file: str, consumer: str) -> Path:
        folders = self.cfg.folders_for(consumer)
        mapped = dict(folders.path_map)
        if folders.client_dir:
            mapped[folders.client_dir] = folders.output_dir
        path = Path(file)
        for prefix in sorted(mapped, key=len, reverse=True):  # "/data/images" before "/data"
            if path.is_relative_to(prefix):
                path = mapped[prefix] / path.relative_to(prefix)
                break
        else:
            path = path.expanduser() if file.startswith("~/") else path
        roots = [Path(os.path.realpath(r)) for r in (folders.output_dir, *folders.image_dirs, *mapped.values())]
        real = Path(os.path.realpath(path))  # follows links and "..": what counts is where the file is
        if not path.is_absolute() or not any(real.is_relative_to(r) for r in roots):
            # Same answer whether or not the file exists: no probing of other folders.
            raise ImageError("path_not_allowed", "the server reads images by path only in its configured folders, and "
                             "this is not one of them. Call prepare_upload and send the file instead")
        return real

    # --- jobs ---------------------------------------------------------------------------

    async def submit(self, consumer: str, model: ModelConfig, prompt: str, *, size: str | None = None,
                     count: int = 1, seed: int | None = None, sources: list[bytes] | None = None,
                     scale: float | None = None) -> Job:
        """Check a request and start it; the job carries on if nobody waits for it."""
        self.expire()
        prompt, sources = prompt.strip(), sources or []
        if not prompt:
            raise ImageError("empty_prompt", "describe the image in the prompt")
        if len(prompt) > self.cfg.max_prompt_chars:
            raise ImageError("prompt_too_long", f"prompt longer than {self.cfg.max_prompt_chars} characters")
        if not 1 <= count <= MAX_COUNT:
            raise ImageError("bad_count", f"1 to {MAX_COUNT} images per request")
        if model.spec.upscales:
            if len(sources) != 1:
                raise ImageError("cannot_create", f"{model.name} only enlarges an existing image")
        elif sources and not model.spec.edits:
            raise ImageError("cannot_edit", f"{model.name} only makes new images; leave out the model to edit one")
        if len(sources) > model.spec.max_images:
            raise ImageError("too_many_images", f"{model.name} takes at most {model.spec.max_images} source images")
        if seed is not None and not 0 <= seed < 2**32:
            raise ImageError("bad_seed", "seed must be 0 to 4294967295")
        folders = self.cfg.folders_for(consumer)
        await asyncio.to_thread(self._writable, folders)  # before minutes of work, not after
        assert self._spool is not None
        work = Path(tempfile.mkdtemp(dir=self._spool))
        try:
            paths, sizes = [], []
            for i, data in enumerate(sources):
                paths.append(str(work / f"source-{i}.png"))
                sizes.append(await asyncio.to_thread(
                    clean_source, data, Path(paths[-1]),
                    MAX_SOURCE_PIXELS if model.spec.upscales else SOURCE_PIXELS))
            width, height = (upscaled_size(sizes[0], scale) if model.spec.upscales
                             else parse_size(size, self.cfg.max_pixels, sizes[0] if sizes else None))
            # Last, with nothing awaited until the job is listed: simultaneous requests count too.
            if sum(j.consumer == consumer and not j.finished.is_set() for j in self.jobs.values()) >= MAX_ACTIVE_JOBS:
                raise ImageError("busy", f"{MAX_ACTIVE_JOBS} of your image requests are still running; collect those first")
        except BaseException:
            shutil.rmtree(work, ignore_errors=True)
            raise
        job = Job(secrets.token_hex(6), secrets.token_urlsafe(24), consumer, model.name, width, height, count,
                  steps=model.steps)
        self.jobs[job.id] = job
        first = secrets.randbelow(2**31) if seed is None else seed
        job.task = asyncio.create_task(self._run(job, model, prompt, first, paths, work, folders))
        return job

    async def _run(self, job: Job, model: ModelConfig, prompt: str, first_seed: int, sources: list[str],
                   work: Path, folders: Folders) -> None:
        def progress(stage: str, step: int, steps: int) -> None:
            job.status, job.stage, job.step = "running", stage, step
        started = time.monotonic()
        try:
            for i in range(job.count):
                seed, out = (first_seed + i) % 2**32, work / f"out-{i}.png"
                done = await self.runtime.run(model, {
                    "prompt": prompt, "seed": seed, "steps": model.steps, "width": job.width, "height": job.height,
                    "images": sources, "out": str(out)}, progress)
                path = await asyncio.to_thread(self._save, out, folders, prompt, model, seed)
                shown = f"{folders.client_dir}/{path.name}" if folders.client_dir else str(path)
                job.results.append(Result(path, shown, seed, done["seconds"]))
            job.status = "done"
        except ImageError as e:
            job.error = e
        except MemoryShort as e:
            job.error = ImageError("memory_short", str(e))
        except Busy as e:
            job.error = ImageError("busy", str(e))
        except QueueTimeout as e:
            job.error = ImageError("queue_timeout", str(e))
        except EngineError as e:
            job.error = ImageError("generation_failed", str(e))
        except asyncio.CancelledError:
            job.error = ImageError("cancelled", "the service was stopped")
            raise
        except Exception as e:  # noqa: BLE001
            log.exception("job %s failed", job.id)
            job.error = ImageError("internal", type(e).__name__)
        finally:
            if job.error:
                job.status = "failed"
            job.expires = self._ttl()
            job.finished.set()
            shutil.rmtree(work, ignore_errors=True)
            log.info("job %s consumer=%s model=%s %dx%d sources=%d images=%d/%d %s %.1fs", job.id, job.consumer,
                     job.model, job.width, job.height, len(sources), len(job.results), job.count,
                     job.error.code if job.error else "done", time.monotonic() - started)

    @staticmethod
    def _writable(folders: Folders) -> None:
        out = folders.output_dir
        try:
            # Only the last folder is created: if the one above is gone (a synced folder that moved), say so.
            out.mkdir(exist_ok=True)
            with tempfile.TemporaryFile(dir=out):
                pass
        except OSError as e:
            raise ImageError("folder_unavailable", f"cannot save images in {folders.client_dir or out} "
                                                   f"({e.strerror}); nothing was generated") from None

    def _save(self, made: Path, folders: Folders, prompt: str, model: ModelConfig, seed: int) -> Path:
        info = PngImagePlugin.PngInfo()
        info.add_text("Software", f"image-server {__version__}")
        info.add_text("Source", f"AI-{'upscaled' if model.spec.upscales else 'generated'}; model {model.repo}, "
                      f"seed {seed}, {model.steps} steps")
        if self.cfg.save_prompt:
            info.add_itxt("Description", prompt)
        buf = io.BytesIO()
        with Image.open(made, formats=("PNG",)) as im:
            im.save(buf, format="PNG", pnginfo=info)
        path = folders.output_dir / file_name(prompt)
        try:
            with open(path, "xb") as f:  # never over an existing file
                f.write(buf.getbuffer())
        except OSError as e:
            raise ImageError("folder_unavailable", f"could not save the image ({e.strerror})") from None
        return path

    def get(self, job_id: str, consumer: str) -> Job:
        self.expire()
        job = self.jobs.get(job_id.strip())
        if job is None or job.consumer != consumer:
            raise ImageError("unknown_job", "unknown or expired job_id; finished images stay in the output folder")
        return job

    def by_secret(self, secret: str, index: int) -> Path | None:
        self.expire()
        job = next((j for j in self.jobs.values() if secrets.compare_digest(j.secret.encode(), secret.encode())), None)
        return job.results[index].path if job and 0 <= index < len(job.results) else None


def encode(path: Path, fmt: str = "png", quality: int = 90, longest: int | None = None) -> bytes:
    """A saved image as PNG, JPEG or WebP bytes, optionally scaled down to `longest` pixels."""
    if fmt == "png" and not longest:
        return path.read_bytes()
    with Image.open(path, formats=("PNG",)) as im:
        im = im.convert("RGB")
        if longest and max(im.size) > longest:
            im.thumbnail((longest, longest), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format=fmt.upper(), **({} if fmt == "png" else {"quality": quality}))
        return buf.getvalue()
