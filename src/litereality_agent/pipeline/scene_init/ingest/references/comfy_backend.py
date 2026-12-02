"""Qwen-Image-Edit 2511 references through a ComfyUI server — the free, local alternative.

`image_gen` calls hosted image models (OpenAI / Gemini). This module does the same job on a GPU
the pipeline already reaches over ssh, with a ComfyUI instance serving Qwen-Image-Edit 2511:

    LoadImage → FluxKontextImageScale → TextEncodeQwenImageEditPlus(image1)
              → FluxKontextMultiReferenceLatentMethod → KSampler(ModelSamplingAuraFlow+CFGNorm)

Those four reference nodes are the whole point. Without them a LoadImage → VAEEncode → KSampler
graph still produces a plausible 1024 image — at the input's resolution, of a scene the model
invented — so it looks like it worked and is silently unrelated to the object. With them the
model keeps the object and replaces the background, which is what a reference sheet is for.

Enable with ``LR_IMAGE_PROVIDER=comfy`` (and a reachable ComfyUI: ``ssh -N -L 8188:127.0.0.1:8188``
from a Mac, or the server's own address).

Environment: ``LR_COMFY_URL`` (default http://127.0.0.1:8188), ``LR_COMFY_UNET`` /
``LR_COMFY_CLIP`` / ``LR_COMFY_VAE`` (filenames as ComfyUI lists them), ``LR_COMFY_STEPS`` (20),
``LR_COMFY_CFG`` (3.0), ``LR_COMFY_TIMEOUT`` (900s), ``LR_COMFY_SEED`` (42).
"""

from __future__ import annotations

import json
import mimetypes
import os
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

DEFAULT_URL = "http://127.0.0.1:8188"
# Defaults describe the spark (CUDA, fp8). On a Mac the same graph works with GGUF weights —
# ComfyUI has no fp8 kernels on MPS — so these are overridable per host via the LR_COMFY_* vars.
DEFAULT_UNET = "qwen_image_edit_2511_fp8mixed.safetensors"
DEFAULT_CLIP = "qwen_2.5_vl_7b_fp8_scaled.safetensors"
DEFAULT_VAE = "qwen_image_vae.safetensors"

# Qwen-Image-Edit follows a positive instruction better than it obeys a list of prohibitions, but
# the negative still keeps the frame from filling up with scene content.
NEGATIVE = (
    "multiple objects, other furniture, room background, floor, people, hands, text, watermark, "
    "logo, collage, split screen, border, frame, blurry, low quality, distorted geometry"
)


class ComfyError(RuntimeError):
    pass


def _base(url: str | None) -> str:
    return (url or os.environ.get("LR_COMFY_URL") or DEFAULT_URL).rstrip("/")


def _get(url: str, timeout: float = 120) -> bytes:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return response.read()


def available(url: str | None = None) -> bool:
    """True when a ComfyUI answers at the configured address."""
    try:
        return b"system" in _get(f"{_base(url)}/system_stats", timeout=8)
    except Exception:  # noqa: BLE001 — only used to pick a provider, not to gate a run
        return False


def upload_image(path: Path, url: str | None = None) -> str:
    """POST the file to /upload/image and return the name ComfyUI filed it under."""
    path = Path(path)
    boundary = f"----lr{uuid.uuid4().hex}"
    mime = mimetypes.guess_type(path.name)[0] or "image/png"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="image"; filename="{path.name}"\r\n'
        f"Content-Type: {mime}\r\n\r\n"
    ).encode() + path.read_bytes() + (
        f"\r\n--{boundary}\r\n"
        'Content-Disposition: form-data; name="overwrite"\r\n\r\ntrue\r\n'
        f"--{boundary}--\r\n"
    ).encode()
    request = urllib.request.Request(
        f"{_base(url)}/upload/image",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(request, timeout=300) as response:
        return json.loads(response.read())["name"]


def build_graph(
    *,
    unet: str,
    clip: str,
    vae: str,
    image_name: str,
    prompt: str,
    negative: str,
    steps: int,
    cfg: float,
    seed: int,
    prefix: str,
    shift: float = 3.1,
    lora_name: str = "",
    lora_strength: float = 1.0,
) -> dict:
    """The smallest graph that actually conditions on the reference image."""
    return {
        "1": (
            {"class_type": "UnetLoaderGGUF", "inputs": {"unet_name": unet}}
            if unet.lower().endswith(".gguf")
            else {"class_type": "UNETLoader",
                  "inputs": {"unet_name": unet, "weight_dtype": "default"}}
        ),
        "2": (
            {"class_type": "CLIPLoaderGGUF",
             "inputs": {"clip_name": clip, "type": "qwen_image"}}
            if clip.lower().endswith(".gguf")
            else {"class_type": "CLIPLoader",
                  "inputs": {"clip_name": clip, "type": "qwen_image"}}
        ),
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": vae}},
        "4": {"class_type": "LoadImage", "inputs": {"image": image_name}},
        "5": {"class_type": "FluxKontextImageScale", "inputs": {"image": ["4", 0]}},
        "6": {"class_type": "TextEncodeQwenImageEditPlus",
              "inputs": {"clip": ["2", 0], "prompt": prompt, "vae": ["3", 0],
                         "image1": ["5", 0]}},
        "7": {"class_type": "TextEncodeQwenImageEditPlus",
              "inputs": {"clip": ["2", 0], "prompt": negative, "vae": ["3", 0],
                         "image1": ["5", 0]}},
        # A 4-step distill LoRA (Lightning) is the difference between 45 s and 15 min on a Mac,
        # so it plugs in between the loader and the sampling-shift node when configured.
        **(
            {"1b": {"class_type": "LoraLoaderModelOnly",
                    "inputs": {"model": ["1", 0], "lora_name": lora_name,
                               "strength_model": lora_strength}}}
            if lora_name
            else {}
        ),
        "8": {"class_type": "ModelSamplingAuraFlow",
              "inputs": {"model": ["1b", 0] if lora_name else ["1", 0], "shift": shift}},
        "9": {"class_type": "CFGNorm", "inputs": {"model": ["8", 0], "strength": 1.0}},
        "10": {"class_type": "FluxKontextMultiReferenceLatentMethod",
               "inputs": {"conditioning": ["6", 0],
                          "reference_latents_method": "index_timestep_zero"}},
        "11": {"class_type": "FluxKontextMultiReferenceLatentMethod",
               "inputs": {"conditioning": ["7", 0],
                          "reference_latents_method": "index_timestep_zero"}},
        "12": {"class_type": "VAEEncode", "inputs": {"pixels": ["5", 0], "vae": ["3", 0]}},
        "13": {"class_type": "KSampler",
               "inputs": {"model": ["9", 0], "positive": ["10", 0], "negative": ["11", 0],
                          "latent_image": ["12", 0], "seed": seed, "steps": steps, "cfg": cfg,
                          "sampler_name": "euler", "scheduler": "simple", "denoise": 1.0}},
        "14": {"class_type": "VAEDecode", "inputs": {"samples": ["13", 0], "vae": ["3", 0]}},
        "15": {"class_type": "SaveImage",
               "inputs": {"images": ["14", 0], "filename_prefix": prefix}},
    }


def generate(
    image_path: Path,
    prompt: str,
    *,
    url: str | None = None,
    timeout: float | None = None,
    steps: int | None = None,
    cfg: float | None = None,
    seed: int | None = None,
    negative: str = NEGATIVE,
) -> tuple[bytes, dict]:
    """One reference image. Returns (png_bytes, usage_meta)."""
    base = _base(url)
    image_path = Path(image_path)
    started = time.time()
    steps = int(steps or os.environ.get("LR_COMFY_STEPS", 20))
    cfg = float(cfg if cfg is not None else os.environ.get("LR_COMFY_CFG", 3.0))
    seed = int(seed if seed is not None else os.environ.get("LR_COMFY_SEED", 42))
    timeout = float(timeout or os.environ.get("LR_COMFY_TIMEOUT", 900))

    name = upload_image(image_path, base)
    graph = build_graph(
        unet=os.environ.get("LR_COMFY_UNET", DEFAULT_UNET),
        clip=os.environ.get("LR_COMFY_CLIP", DEFAULT_CLIP),
        vae=os.environ.get("LR_COMFY_VAE", DEFAULT_VAE),
        image_name=name,
        prompt=prompt,
        negative=negative,
        steps=steps,
        cfg=cfg,
        seed=seed,
        prefix=f"lr_ref_{image_path.stem}",
        lora_name=os.environ.get("LR_COMFY_LORA", ""),
        lora_strength=float(os.environ.get("LR_COMFY_LORA_STRENGTH", 1.0)),
    )
    payload = json.dumps({"prompt": graph, "client_id": uuid.uuid4().hex}).encode()
    request = urllib.request.Request(
        f"{base}/prompt", data=payload, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=120) as response:
        prompt_id = json.loads(response.read())["prompt_id"]

    deadline = time.time() + timeout
    images: list[dict] = []
    while time.time() < deadline:
        history = json.loads(_get(f"{base}/history/{prompt_id}", timeout=60))
        entry = history.get(prompt_id) or {}
        if entry.get("status", {}).get("status_str") == "error":
            raise ComfyError(f"ComfyUI reported an error for {prompt_id}")
        for node in (entry.get("outputs") or {}).values():
            images.extend(node.get("images", []))
        if images:
            break
        time.sleep(3)
    if not images:
        raise ComfyError(f"ComfyUI produced no image within {timeout:.0f}s ({prompt_id})")

    first = images[0]
    query = urllib.parse.urlencode(
        {"filename": first["filename"], "subfolder": first.get("subfolder", ""),
         "type": first.get("type", "output")}
    )
    payload_bytes = _get(f"{base}/view?{query}", timeout=180)
    return payload_bytes, {
        "provider": "comfy",
        "workflow": "qwen-image-edit-2511",
        "steps": steps,
        "cfg": cfg,
        "seed": seed,
        "seconds": round(time.time() - started, 1),
        "images": [first["filename"]],
    }
