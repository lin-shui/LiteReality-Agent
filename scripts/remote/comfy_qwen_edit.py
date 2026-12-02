#!/usr/bin/env python3
"""Generate one reference image with Qwen-Image-Edit 2511 through a ComfyUI server.

Speaks the API ComfyUI exposes on 8188 (`/upload/image`, `/prompt`, `/history`, `/view`), so it
works against a local ComfyUI, an ssh tunnel to a GPU box, or anything else serving the same API:

    # with an ssh tunnel:  ssh -N -L 8188:127.0.0.1:8188 spark
    python comfy_qwen_edit.py -i sheet.jpg -o ref.png \
        --prompt "one round wooden table, black background, product photo"

Defaults match the models installed on the spark: `qwen_image_edit_2511_fp8mixed.safetensors`,
`qwen_2.5_vl_7b_fp8_scaled.safetensors` (CLIP type `qwen_image`), `qwen_image_vae.safetensors`.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import sys
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

DEFAULT_UNET = "qwen_image_edit_2511_fp8mixed.safetensors"
DEFAULT_CLIP = "qwen_2.5_vl_7b_fp8_scaled.safetensors"
DEFAULT_VAE = "qwen_image_vae.safetensors"

NEGATIVE = (
    "multiple objects, background clutter, people, text, watermark, logo, cropped object, "
    "blurry, low quality, distorted geometry"
)


def _post(url: str, payload: dict) -> dict:
    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read() or b"{}")


def _get(url: str, timeout: int = 60) -> bytes:
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return resp.read()


def upload_image(base: str, path: Path) -> str:
    """POST the file as multipart to /upload/image; ComfyUI keeps it under `input/`."""
    boundary = f"----lr{uuid.uuid4().hex}"
    mime = mimetypes.guess_type(path.name)[0] or "image/jpeg"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="image"; filename="{path.name}"\r\n'
        f"Content-Type: {mime}\r\n\r\n"
    ).encode() + path.read_bytes() + (
        f"\r\n--{boundary}\r\n"
        'Content-Disposition: form-data; name="overwrite"\r\n\r\ntrue\r\n'
        f"--{boundary}--\r\n"
    ).encode()
    req = urllib.request.Request(
        f"{base}/upload/image",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        payload = json.loads(resp.read())
    return payload["name"]


def build_graph(*, unet: str, clip: str, vae: str, image_name: str, prompt: str,
                negative: str, steps: int, cfg: float, seed: int, prefix: str,
                shift: float = 3.1) -> dict:
    """The Qwen-Image-Edit 2511 graph, mirroring ComfyUI's own template.

    Four nodes are what make the reference image actually influence the result — drop them and the
    sampler degenerates into text-to-image at the input's resolution (which is exactly what a naive
    LoadImage -> VAEEncode -> KSampler graph does):

      * ``TextEncodeQwenImageEditPlus`` — the reference goes in as ``image1``;
      * ``FluxKontextImageScale``       — snaps the reference to a size the model was trained on;
      * ``FluxKontextMultiReferenceLatentMethod`` — how the reference latent is indexed in time;
      * ``ModelSamplingAuraFlow`` + ``CFGNorm``   — Qwen-Image's sampling shift and cfg normalisation.
    """
    latent = {"pixels": ["5", 0], "vae": ["3", 0]}
    return {
        "1": {"class_type": "UNETLoader",
              "inputs": {"unet_name": unet, "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader",
              "inputs": {"clip_name": clip, "type": "qwen_image"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": vae}},
        "4": {"class_type": "LoadImage", "inputs": {"image": image_name}},
        "5": {"class_type": "FluxKontextImageScale", "inputs": {"image": ["4", 0]}},
        "6": {"class_type": "TextEncodeQwenImageEditPlus",
              "inputs": {"clip": ["2", 0], "prompt": prompt, "vae": ["3", 0],
                         "image1": ["5", 0]}},
        "7": {"class_type": "TextEncodeQwenImageEditPlus",
              "inputs": {"clip": ["2", 0], "prompt": negative, "vae": ["3", 0],
                         "image1": ["5", 0]}},
        "8": {"class_type": "ModelSamplingAuraFlow",
              "inputs": {"model": ["1", 0], "shift": shift}},
        "9": {"class_type": "CFGNorm", "inputs": {"model": ["8", 0], "strength": 1.0}},
        "10": {"class_type": "FluxKontextMultiReferenceLatentMethod",
               "inputs": {"conditioning": ["6", 0],
                          "reference_latents_method": "index_timestep_zero"}},
        "11": {"class_type": "FluxKontextMultiReferenceLatentMethod",
               "inputs": {"conditioning": ["7", 0],
                          "reference_latents_method": "index_timestep_zero"}},
        "12": {"class_type": "VAEEncode", "inputs": latent},
        "13": {"class_type": "KSampler",
               "inputs": {"model": ["9", 0], "positive": ["10", 0], "negative": ["11", 0],
                          "latent_image": ["12", 0], "seed": seed, "steps": steps, "cfg": cfg,
                          "sampler_name": "euler", "scheduler": "simple", "denoise": 1.0}},
        "14": {"class_type": "VAEDecode", "inputs": {"samples": ["13", 0], "vae": ["3", 0]}},
        "15": {"class_type": "SaveImage",
               "inputs": {"images": ["14", 0], "filename_prefix": prefix}},
    }


def run(args) -> int:
    base = args.url.rstrip("/")
    source = Path(args.image).expanduser()
    if not source.is_file():
        print(f"comfy_qwen_edit: no such image: {source}", file=sys.stderr)
        return 2

    started = time.time()
    name = upload_image(base, source)
    prefix = f"lr_ref_{source.stem}"
    graph = build_graph(
        unet=args.unet, clip=args.clip, vae=args.vae, image_name=name,
        prompt=args.prompt, negative=args.negative, steps=args.steps, cfg=args.cfg,
        seed=args.seed, prefix=prefix,
    )
    submitted = _post(f"{base}/prompt", {"prompt": graph, "client_id": uuid.uuid4().hex})
    prompt_id = submitted["prompt_id"]
    print(f"[comfy] queued {prompt_id} ({args.steps} steps, cfg {args.cfg})", flush=True)

    deadline = time.time() + args.timeout
    images: list[dict] = []
    while time.time() < deadline:
        history = json.loads(_get(f"{base}/history/{prompt_id}"))
        entry = history.get(prompt_id) or {}
        if entry.get("outputs"):
            images = [img for node in entry["outputs"].values()
                      for img in node.get("images", [])]
            if images:
                break
        time.sleep(3)
    if not images:
        print("[comfy] timed out with no image", file=sys.stderr)
        return 1

    first = images[0]
    query = urllib.parse.urlencode({"filename": first["filename"],
                                    "subfolder": first.get("subfolder", ""),
                                    "type": first.get("type", "output")})
    payload = _get(f"{base}/view?{query}", timeout=120)
    out = Path(args.output).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(payload)
    print(f"[comfy] {out} ({len(payload) / 1024:.0f} KB) in {time.time() - started:.1f}s")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Qwen-Image-Edit reference generator (ComfyUI API)")
    p.add_argument("-i", "--image", required=True, help="evidence sheet / crop to edit")
    p.add_argument("-o", "--output", required=True, help="where to write the reference PNG")
    p.add_argument("--prompt", required=True)
    p.add_argument("--negative", default=NEGATIVE)
    p.add_argument("--url", default="http://127.0.0.1:8188")
    p.add_argument("--unet", default=DEFAULT_UNET)
    p.add_argument("--clip", default=DEFAULT_CLIP)
    p.add_argument("--vae", default=DEFAULT_VAE)
    p.add_argument("--steps", type=int, default=20)
    p.add_argument("--cfg", type=float, default=2.5)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--timeout", type=float, default=900)
    return run(p.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
