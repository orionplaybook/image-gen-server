"""MCP tools for agents, served at /mcp: make images, change images, collect slow ones.

An agent gets the path of the saved image plus a small preview it can look at. The text part is
JSON; nothing is sent as structured content, because clients that see it may drop the preview.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shlex
from contextvars import ContextVar
from typing import Annotated, Any

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import ToolAnnotations
from pydantic import Field

from . import __version__
from .config import Config, ModelConfig
from .jobs import MAX_COUNT, SHAPES, UPLOAD_PREFIX, ImageError, ImageJobs, Job, encode

log = logging.getLogger("imageserver")
consumer_var: ContextVar[str] = ContextVar("consumer", default="")
origin_var: ContextVar[str] = ContextVar("origin", default="")

INSTRUCTIONS = """\
Local image generation and editing. Everything runs on the user's own machine; prompts and pictures
are not sent to any cloud service.

- create_image draws a new image from a description. edit_image changes existing ones.
  upscale_image, if there is one, enlarges an image without changing it.
- Both save the full image and return its path (`file`) with a small preview. Give the user the
  path, or the image itself if your client can show files; the preview is only for you to check.
- An image takes from several seconds to a few minutes. If the status is "running", call get_image
  with the job_id until it is "done". Do not start the same request again: it is still being made.
- To edit a file the server cannot read ([path_not_allowed], [file_unreadable]), call
  prepare_upload, run the curl command it returns, then pass the "upload:..." value.
- [memory_short] means the machine is busy with other programs. If the message names a model that
  fits, you may use that one and say so; otherwise tell the user. Do not retry in a loop.

Write the prompt as a full description: subject, setting, light, style. Put words that must appear
in the picture in double quotes. For an edit, say what changes and what stays the same."""

PROMPT_DESC = "What the image shows, in full sentences; any language, English works best."
SIZE_DESC = (f"{', '.join(SHAPES)}, an aspect ratio such as 16:9 or 9:16, or WIDTHxHEIGHT in pixels "
             "(256 to 2048 per side). Larger is slower.")
SEED_DESC = "The same seed and prompt give the same image. Omit for a new one each time."
MODEL_DESC = "One of the models named in this tool's description. Omit for the default."
# Clients often give up on a call after 120 s: the "running" answer has to be there before that.
MAX_WAIT_S = 90
WAIT_DESC = (f"Seconds to wait for the result before answering with status running; more than {MAX_WAIT_S} "
             f"counts as {MAX_WAIT_S}.")


def build_server(cfg: Config, jobs: ImageJobs) -> MCPServer:
    mcp = MCPServer(name="image-server", version=__version__, instructions=INSTRUCTIONS)
    makes = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
    reads = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)

    def failed(tool: str, e: ImageError) -> ToolError:
        log.info("mcp consumer=%s tool=%s outcome=%s", consumer_var.get(), tool, e.code)
        return ToolError(f"[{e.code}] {e}")

    def pick(name: str | None, edit: bool) -> ModelConfig:
        m = cfg.resolve_for_edit(name) if edit else cfg.resolve(name)
        if m is None:
            raise ImageError("unknown_model", "no such model; call list_models")
        return m

    async def answer(job: Job, wait_s: float, preview: bool) -> list[Any]:
        try:
            await asyncio.wait_for(job.finished.wait(), timeout=min(max(wait_s, 0.01), MAX_WAIT_S))
        except asyncio.TimeoutError:
            pass
        if job.error:
            raise job.error
        out: dict[str, Any] = {"job_id": job.id, "status": job.status, "model": job.model,
                               "size": f"{job.width}x{job.height}"}
        if job.status != "done":
            if job.stage:
                out["progress"] = ("loading the model" if job.stage == "loading" else
                                   f"image {len(job.results) + 1} of {job.count}, step {job.step} of {job.steps}")
            out["next"] = "Still being made. Call get_image with this job_id; do not start it again."
            return [json.dumps(out, ensure_ascii=False)]
        out["images"] = [{"file": r.shown, "seed": r.seed, "seconds": r.seconds,
                          "download_url": f"{origin_var.get()}/v1/files/{job.secret}/{i}.png"}
                         for i, r in enumerate(job.results)]
        out["note"] = (f"download_url works for {cfg.images.keep_minutes:g} minutes, for when you cannot read `file`.")
        parts: list[Any] = [json.dumps(out, ensure_ascii=False)]
        if preview:
            for r in job.results:
                try:
                    data = await asyncio.to_thread(encode, r.path, "jpeg", 82, cfg.images.preview_px)
                except OSError:
                    continue  # moved or deleted since
                parts.append(Image(data=data, format="jpeg"))
        return parts

    # In the description, because agents rarely call list_models before drawing.
    choice = "".join(f"\n- {m.name}{' (default)' if m.name == cfg.images.default else ''}: {m.notes}"
                     for m in cfg.models.values() if m.spec.makes)

    @mcp.tool(annotations=makes, structured_output=False, description="""\
Make a new image from a description, on the user's machine. Saves it and returns {"status", "images":
[{"file", "seed", "download_url"}]} with a small preview. If the status is "running", call get_image.
Models:""" + choice)
    async def create_image(
        prompt: Annotated[str, Field(description=PROMPT_DESC)],
        size: Annotated[str, Field(description=SIZE_DESC)] = "square",
        count: Annotated[int, Field(description="How many variants.", ge=1, le=MAX_COUNT)] = 1,
        model: Annotated[str | None, Field(description=MODEL_DESC)] = None,
        seed: Annotated[int | None, Field(description=SEED_DESC, ge=0, lt=2**32)] = None,
        preview: Annotated[bool, Field(description="false: no preview, only the path.")] = True,
        wait_s: Annotated[float, Field(description=WAIT_DESC, ge=0)] = 45,
    ) -> list[Any]:
        try:
            job = await jobs.submit(consumer_var.get(), pick(model, False), prompt, size=size, count=count, seed=seed)
            return await answer(job, wait_s, preview)
        except ImageError as e:
            raise failed("create_image", e) from None

    @mcp.tool(annotations=makes, structured_output=False, description="""\
Change an image, or combine several, following an instruction. The originals are not touched; the
result is a new file. `images` are absolute paths the server can read (such as a `file` it returned
earlier) or "upload:<id>" values from prepare_upload. Answers like create_image.""")
    async def edit_image(
        prompt: Annotated[str, Field(description="What to change, and what must stay the same.")],
        images: Annotated[list[str], Field(description="One to four source images.", min_length=1, max_length=4)],
        size: Annotated[str, Field(description="auto (the first image's proportions), or: " + SIZE_DESC)] = "auto",
        count: Annotated[int, Field(description="How many variants.", ge=1, le=MAX_COUNT)] = 1,
        model: Annotated[str | None, Field(description="Omit: the right one is chosen.")] = None,
        seed: Annotated[int | None, Field(description=SEED_DESC, ge=0, lt=2**32)] = None,
        preview: Annotated[bool, Field(description="false: no preview, only the path.")] = True,
        wait_s: Annotated[float, Field(description=WAIT_DESC, ge=0)] = 45,
    ) -> list[Any]:
        consumer = consumer_var.get()
        try:
            chosen = pick(model, True)
            sources = [await asyncio.to_thread(jobs.read, f, consumer) for f in images]
            job = await jobs.submit(consumer, chosen, prompt, size=size, count=count, seed=seed, sources=sources)
            return await answer(job, wait_s, preview)
        except ImageError as e:
            raise failed("edit_image", e) from None

    if upscaler := cfg.upscaler():
        @mcp.tool(annotations=makes, structured_output=False, description="""\
Enlarge an image and sharpen its detail, keeping what it shows. For prints, or a small or soft
picture. The original is not touched. Takes about 20 s per
megapixel of the result: if the status is "running", call
get_image. `image` is a path or "upload:<id>", as in edit_image. Answers like create_image.""")
        async def upscale_image(
            image: Annotated[str, Field(description="The image to enlarge.")],
            scale: Annotated[float, Field(description="How many times the width and height. Larger "
                                                      "is slower and needs more memory.", gt=1)] = 2,
            preview: Annotated[bool, Field(description="false: no preview, only the path.")] = True,
            wait_s: Annotated[float, Field(description=WAIT_DESC, ge=0)] = 45,
        ) -> list[Any]:
            consumer = consumer_var.get()
            try:
                source = await asyncio.to_thread(jobs.read, image, consumer)
                job = await jobs.submit(consumer, upscaler, "upscaled", sources=[source], scale=scale, seed=0)
                return await answer(job, wait_s, preview)
            except ImageError as e:
                raise failed("upscale_image", e) from None

    @mcp.tool(annotations=reads, structured_output=False, description="""\
The result of a job started by one of the other tools: waits for it if it is still being made.""")
    async def get_image(
        job_id: Annotated[str, Field(description="The job_id from the first answer.")],
        preview: Annotated[bool, Field(description="false: no preview, only the path.")] = True,
        wait_s: Annotated[float, Field(description=WAIT_DESC, ge=0)] = 45,
    ) -> list[Any]:
        try:
            return await answer(jobs.get(job_id, consumer_var.get()), wait_s, preview)
        except ImageError as e:
            raise failed("get_image", e) from None

    @mcp.tool(annotations=makes, description="""\
Get a one-time link to send an image the server cannot read by path (for example when you run in a
container). Run the returned curl command where the file is, then pass the returned `file` value to
edit_image or upscale_image. The link needs no token and expires; the copy is deleted afterwards.""")
    async def prepare_upload(
        path: Annotated[str, Field(description="Path or name of the image you will send.")],
    ) -> dict[str, Any]:
        try:
            u = jobs.new_upload(consumer_var.get())
        except ImageError as e:
            raise failed("prepare_upload", e) from None
        url = f"{origin_var.get()}/v1/uploads/{u.id}"
        return {"upload_url": url, "command": f"curl -fsS -T {shlex.quote(path)} {shlex.quote(url)}",
                "file": UPLOAD_PREFIX + u.id, "max_mb": cfg.images.max_upload_mb,
                "expires_minutes": cfg.images.keep_minutes}

    @mcp.tool(annotations=reads, description="""\
The image models this server has, which is the default, which can edit, and where images are saved.""")
    async def list_models() -> dict[str, Any]:
        f = cfg.images.folders_for(consumer_var.get())
        return {"models": [{"name": m.name, "full_name": full_name(m.notes), "repo": m.repo, "default": m.name == cfg.images.default, "edits": m.spec.edits,
                            "upscales": m.spec.upscales,
                            "loaded": m.name in jobs.runtime.loaded(), "notes": m.notes} for m in cfg.models.values()],
                "sizes": {k: f"{w}x{h}" for k, (w, h) in SHAPES.items()},
                "saved_in": f.client_dir or str(f.output_dir),
                "readable_folders": [f.client_dir or str(f.output_dir), *map(str, f.image_dirs), *sorted(f.path_map)]}

    return mcp


def full_name(notes: str) -> str | None:
    """The model's own name, which its notes end with, as in "... (Z-Image Turbo, Apache-2.0)"."""
    m = re.search(r"\(([^(),]+)(?:,[^()]*)?\)\s*$", notes)
    return m.group(1).strip() if m else None


def http_app(mcp: MCPServer):
    """The Starlette app holding the /mcp route. The HTTP layer has already checked the token,
    which a web page rebinding DNS to this address does not have."""
    return mcp.streamable_http_app(stateless_http=True, json_response=True,
                                   transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
