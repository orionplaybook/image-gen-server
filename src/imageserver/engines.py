"""The model families this server can run, on top of mflux. Only the worker process imports mflux;
the server itself reads FAMILIES, which costs nothing.

Adding a family: one entry in FAMILIES and one branch in load().
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


@dataclass(frozen=True)
class Family:
    steps: int            # what the model was distilled for
    max_steps: int
    edits: bool           # can change existing images
    max_images: int = 0   # source images per edit
    makes: bool = True    # can draw from a description
    upscales: bool = False


FAMILIES: dict[str, Family] = {
    "flux2-klein-4b": Family(steps=4, max_steps=12, edits=True, max_images=4),
    "z-image-turbo": Family(steps=9, max_steps=20, edits=False),
    "ernie-image-turbo": Family(steps=8, max_steps=20, edits=False),
    "flux3-image-klein": Family(steps=16, max_steps=32, edits=True, max_images=4),
    "seedvr2-3b": Family(steps=1, max_steps=1, edits=False, max_images=1, makes=False, upscales=True),
}


# The family of a repo on Hugging Face, by the model it was made from (its `base_model`), and what to call it.
BASE_MODELS = {
    "black-forest-labs/flux.2-klein-4b": ("flux2-klein-4b", "FLUX.2 klein 4B"),
    "tongyi-mai/z-image-turbo": ("z-image-turbo", "Z-Image Turbo"),
    "baidu/ernie-image-turbo": ("ernie-image-turbo", "ERNIE Image Turbo"),
    "black-forest-labs/flux-3-image-klein": ("flux3-image-klein", "FLUX.3 Image klein"),
}


def family_of(repo: str, tags: list[str]) -> tuple[str, str] | None:
    """(family, name) of a repo this server can run, or None. A ControlNet names the same base model
    but needs other code."""
    if "controlnet" in repo.lower():
        return None
    bases = [t.split(":")[-1].lower() for t in tags if t.startswith("base_model:")]
    return next((BASE_MODELS[b] for b in bases if b in BASE_MODELS), None)


def why_not(repo: str, tags: list[str]) -> str:
    """Why this server cannot run a repo that family_of does not know, in one line."""
    if "controlnet" in repo.lower():
        return "a ControlNet: it needs a guide picture, which this server cannot give it"
    base = next((t.split(":")[-1] for t in tags if t.startswith("base_model:")), None)
    if base is None:
        return "its page does not say which model it is made from, so this server cannot tell how to run it"
    name = base.split("/")[-1]
    try:  # light: names and settings only, no model code
        from mflux.models.common.config.model_config import AVAILABLE_MODELS
        known = any(m.model_name.lower() == base.lower() for m in AVAILABLE_MODELS.values())
    except Exception:  # noqa: BLE001 - only the wording depends on it
        known = False
    return f"mflux can run {name}, but this server does not support it yet" if known else f"this server does not support {name}"


class _Progress:
    def __init__(self, report: Callable[[int, int], None]):
        self.report = report

    def call_in_loop(self, t, seed, prompt, latents, config, time_steps, **_kw) -> None:
        self.report(t + 1, config.num_inference_steps)


def prepare(cache_limit_gb: float = 1.0) -> None:
    """Import the slow libraries once. Freed GPU buffers are given back beyond cache_limit_gb."""
    import mlx.core as mx
    import mflux.models.common.config.model_config  # noqa: F401
    mx.set_cache_limit(int(cache_limit_gb * 1e9))


def load(family: str, path: str, editing: bool, on_step: Callable[[int, int], None]) -> Any:
    """A model for one image. The files are read only when a part is first used, and each part is
    dropped as soon as it has done its work (text encoder, then image model, then decoder), so the
    parts are never in memory together. Reading them again for the next image costs a second or two."""
    from mflux.callbacks.instances.memory_saver import MemorySaver
    from mflux.models.common.config.model_config import ModelConfig
    from mflux.models.common.vae.tiling_config import TilingConfig

    if family == "flux2-klein-4b":
        from mflux.models.flux2.variants import Flux2Klein, Flux2KleinEdit
        model = (Flux2KleinEdit if editing else Flux2Klein)(model_path=path, model_config=ModelConfig.flux2_klein_4b())
    elif family == "z-image-turbo":
        from mflux.models.z_image import ZImageTurbo
        model = ZImageTurbo(model_path=path)
    elif family == "ernie-image-turbo":
        from mflux.models.ernie_image import ErnieImage
        model = ErnieImage(model_path=path, model_config=ModelConfig.ernie_image_turbo())
    elif family == "flux3-image-klein":
        from mflux.models.flux3 import Flux3Klein, Flux3KleinEdit
        model = (Flux3KleinEdit if editing else Flux3Klein)(model_path=path,
                                                            model_config=ModelConfig.flux3_image_klein())
    elif family == "seedvr2-3b":
        from mflux.models.seedvr2 import SeedVR2
        model = SeedVR2(model_path=path, quantize=8, model_config=ModelConfig.seedvr2_3b())
        # Small tiles: its encoder and decoder need most of the memory, 11 GB with the usual 512.
        model.tiling_config = TilingConfig(vae_decode_tile_size=256, vae_encode_tile_size=256,
                                           vae_encode_tile_overlap=32)
    else:
        raise ValueError(f"unknown model family {family!r}")
    if getattr(model, "tiling_config", None) is None and TilingConfig.may_tile_implicitly(model):
        model.tiling_config = TilingConfig()  # decode in strips: far less memory at the end
    model.callbacks.register(_Progress(on_step))
    model.callbacks.register(MemorySaver(model=model, keep_transformer=False, cache_limit_bytes=None))
    return model


def generate(family: str, model: Any, *, prompt: str, seed: int, steps: int, width: int, height: int, images: list[str]):
    """A PIL image."""
    if FAMILIES[family].upscales:
        image = model.generate_image(seed=seed, image_path=images[0], resolution=min(width, height)).image
        return image if image.size == (width, height) else image.resize((width, height))  # a pixel off, at most
    common = dict(seed=seed, prompt=prompt, num_inference_steps=steps, width=width, height=height)
    if images:
        common["image_paths"] = [Path(p) for p in images]
    return model.generate_image(**common).image
