"""Runs images one at a time in a worker process (see worker.py).

The worker starts with the first request, holds the model only while it draws, and ends after [images].idle_unload_s without one, when
another model is asked for, or when the Mac runs short of memory. Before a model starts, free
memory must cover what it needs plus [images].min_free_gb; while it runs, a watchdog ends it if
free memory falls under [images].stop_below_gb. Losing an image is better than a Mac that swaps.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable

from . import memory
from .config import Config, ModelConfig, PROJECT_DIR, UPSCALE_BASE_MP, UPSCALE_GB_PER_MP

log = logging.getLogger("imageserver")
LOAD_TIMEOUT_S = 300


class Busy(Exception):
    """Too many requests are waiting."""


class QueueTimeout(Exception):
    """This request waited too long for its turn."""


class MemoryShort(Exception):
    """Not enough free memory on the Mac."""


class EngineError(Exception):
    """The model failed."""


class Worker:
    def __init__(self, model: ModelConfig, proc: asyncio.subprocess.Process):
        self.model, self.proc = model, proc

    @classmethod
    async def start(cls, model: ModelConfig, log_dir: Path) -> "Worker":
        folder = await asyncio.to_thread(model_folder, model.repo)
        log_dir.mkdir(parents=True, exist_ok=True)
        with open(log_dir / "worker.log", "w") as err:  # only the last worker's output is kept
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "imageserver.worker", model.family, str(folder),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=err, limit=2**20,
                cwd=PROJECT_DIR, env={**os.environ, "HF_HUB_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1",
                                      "TOKENIZERS_PARALLELISM": "false"})
        return cls(model, proc)

    @property
    def alive(self) -> bool:
        return self.proc.returncode is None

    async def send(self, job: dict[str, Any]) -> None:
        self.proc.stdin.write((json.dumps(job) + "\n").encode())
        await self.proc.stdin.drain()

    async def receive(self) -> dict[str, Any]:
        line = await self.proc.stdout.readline()
        if not line:
            raise EngineError("the image process ended unexpectedly (see worker.log)")
        return json.loads(line)

    async def stop(self) -> None:
        if self.alive:
            with contextlib.suppress(ProcessLookupError):
                self.proc.kill()  # it holds nothing that needs saving
        await self.proc.wait()


def model_folder(repo: str) -> Path:
    """The pinned commit in the local Hugging Face cache."""
    from huggingface_hub import snapshot_download

    from . import modellock
    try:
        return Path(snapshot_download(repo, revision=modellock.revision(repo), local_files_only=True,
                                      allow_patterns=modellock.files(repo)))
    except Exception:
        raise EngineError(f"{repo} is not downloaded; run: imagectl upgrade") from None


class Runtime:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._turn = asyncio.Lock()     # held while a worker starts, works or stops; first come, first served
        self._worker: Worker | None = None
        self._last_used = 0.0
        self._count = 0
        self._reaper: asyncio.Task | None = None

    async def start(self) -> None:
        self._reaper = asyncio.create_task(self._reap())

    async def stop(self) -> None:
        if self._reaper:
            self._reaper.cancel()
            await asyncio.gather(self._reaper, return_exceptions=True)
        await self._end_worker("the service stops")

    def loaded(self) -> list[str]:
        return [self._worker.model.name] if self._worker and self._worker.alive else []

    def worker_pid(self) -> int | None:
        """The process id of the worker that holds the model, while it runs."""
        return self._worker.proc.pid if self._worker and self._worker.alive else None

    def queued(self) -> int:
        return self._count

    async def unload(self, name: str | None = None) -> bool:
        """End the worker, after the image it makes; with a name, only when it holds that model."""
        async with self._turn:
            if name and name not in self.loaded():
                return False
            return await self._end_worker("asked to")

    async def _end_worker(self, why: str) -> bool:
        w, self._worker = self._worker, None
        if w is None:
            return False
        await w.stop()
        log.info("unloaded %s: %s", w.model.name, why)
        return True

    async def _reap(self) -> None:
        while True:
            await asyncio.sleep(5)
            if self._worker is None or self._turn.locked():
                continue
            idle = time.monotonic() - self._last_used
            short = await asyncio.to_thread(memory.available_gb) < self.cfg.images.min_free_gb
            if idle < self.cfg.images.idle_unload_s and not short and self._worker.alive:
                continue
            async with self._turn:
                if time.monotonic() - self._last_used >= min(idle, 5):  # nobody used it meanwhile
                    await self._end_worker("memory is short" if short else f"idle for {idle:.0f} s")

    # --- one image ----------------------------------------------------------------------

    async def run(self, model: ModelConfig, job: dict[str, Any],
                  progress: Callable[[str, int, int], None] = lambda *_: None) -> dict[str, Any]:
        """Make one image into job["out"]; returns {"seconds", "peak_gb"}. `progress` gets
        ("loading" | "drawing", step, steps)."""
        c = self.cfg.images
        if self._count >= c.max_queue:
            raise Busy(f"{self._count} image requests are already waiting; try again later")
        self._count += 1
        try:
            try:
                await asyncio.wait_for(self._turn.acquire(), c.queue_timeout_s)
            except asyncio.TimeoutError:
                raise QueueTimeout("waited too long for other images to finish") from None
            try:
                return await self._guarded(model, job, progress)
            except BaseException:
                # Cancelled, timed out or broken: the worker may still be busy with this image.
                if not (self._worker and self._worker.alive and getattr(self._worker, "clean", False)):
                    await self._end_worker("its last request did not finish")
                raise
            finally:
                self._last_used = time.monotonic()
                self._turn.release()
        finally:
            self._count -= 1

    async def _guarded(self, model: ModelConfig, job: dict, progress) -> dict[str, Any]:
        work = asyncio.create_task(self._work(model, job, progress))
        watch = asyncio.create_task(self._watch())
        try:
            await asyncio.wait({work, watch}, return_when=asyncio.FIRST_COMPLETED)
            if not work.done():
                self._mark(False)
                watch.result()  # raises MemoryShort
            return await work
        finally:
            for t in (work, watch):
                t.cancel()
            await asyncio.gather(work, watch, return_exceptions=True)

    async def _watch(self) -> None:
        while True:
            await asyncio.sleep(1)
            free = await asyncio.to_thread(memory.available_gb)
            if free < self.cfg.images.stop_below_gb:
                raise MemoryShort(f"stopped: only {free:.1f} GB of memory was left on the Mac. Close or unload "
                                  "another program (a language model, for example), or ask for a smaller image")

    def _mark(self, clean: bool) -> None:
        if self._worker:
            self._worker.clean = clean

    async def _work(self, model: ModelConfig, job: dict, progress) -> dict[str, Any]:
        if not (self._worker and self._worker.alive and self._worker.model is model):
            await self._end_worker("another model is needed")
            progress("loading", 0, 0)
        # Every time: a waiting worker has let go of the model and reads it again for each image.
        await self._room_for(model, "upscales" if model.spec.upscales else "edits" if job["images"] else "makes",
                             job["width"], job["height"])
        if self._worker is None:
            self._worker = await Worker.start(model, self.cfg.server.log_dir)
            self._mark(False)
            try:
                reply = await asyncio.wait_for(self._worker.receive(), LOAD_TIMEOUT_S)
            except asyncio.TimeoutError:
                raise EngineError("the model took too long to load") from None
            if reply["event"] != "ready":
                raise EngineError(reply.get("message", "the model could not be loaded"))
            log.info("loaded %s in %.1f s", model.name, reply["seconds"])
        self._mark(False)
        progress("drawing", 0, job["steps"])
        await self._worker.send(job)
        try:
            # Enlarging takes about 20 s per megapixel.
            extra = job["width"] * job["height"] / 1e6 * 60 if model.spec.upscales else 0
            async with asyncio.timeout(self.cfg.images.request_timeout_s + extra):
                while (reply := await self._worker.receive())["event"] == "step":
                    progress("drawing", reply["step"], reply["steps"])
        except TimeoutError:
            raise EngineError("the image took too long") from None
        self._mark(True)  # it answered, so it is ready for the next one
        if reply["event"] == "error":
            raise EngineError(reply["message"])
        return {"seconds": reply["seconds"], "peak_gb": reply["peak_gb"]}

    async def _room_for(self, model: ModelConfig, task: str, width: int, height: int) -> None:
        uses = model.memory_for(width, height)
        need = uses + self.cfg.images.min_free_gb
        if self._worker:  # what it holds while waiting is part of what it will use
            need -= (await asyncio.to_thread(memory.footprint_gb, self._worker.proc.pid))[0]
        for attempt in range(6):  # memory of a model that just ended takes a moment to come back
            free = await asyncio.to_thread(memory.available_gb)
            if free >= need:
                return
            await asyncio.sleep(1)
        fits = [m.name for m in self.cfg.models.values() if m.memory_gb + self.cfg.images.min_free_gb <= free
                and not m.only_by_name and getattr(m.spec, task)]
        spare = free - self.cfg.images.min_free_gb - model.memory_gb
        if task == "upscales" and spare >= 0:
            part = ((UPSCALE_BASE_MP + spare / UPSCALE_GB_PER_MP) * 1e6 / (width * height)) ** 0.5
            raise MemoryShort(f"{width}x{height} needs {need:.3g} GB of free memory and the Mac has {free:.1f} GB. Up to "
                              f"{int(width * part)}x{int(height * part)} fits now: use a smaller scale, or unload a "
                              "language model or close a program, then try again")
        raise MemoryShort(f"{model.name} needs {need:.3g} GB of free memory (it uses {uses:.3g} GB) and the "
                          f"Mac has {free:.1f} GB. " + (f"These models fit now: {', '.join(fits)}. Or unload"
                          if fits else "No other model fits now either. Unload") +
                          " a language model or close a program, then try again")
