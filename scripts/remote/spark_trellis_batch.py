#!/usr/bin/env python3
"""TRELLIS.2 image → GLB batch runner for a remote GPU box (NVIDIA DGX Spark / GB10).

The Mac side never loads torch: `trellis_spark.sh` ships a folder of object-only
reference PNGs here, this process turns them into `<stem>.glb` beside each other,
and the results come back over the same channel.

It speaks the subset of `litereality_agent.models.trellis.inference`'s CLI that
`LocalTrellisService` drives (`-i DIR -o DIR --decimation N --skip-existing`), so
`TRELLIS_PYTHON` can point at the wrapper script instead of a local interpreter.

Run on the GPU host, inside the TRELLIS.2 environment:

    python spark_trellis_batch.py -i refs/ -o out/ --decimation 50000

The two constants below are the only host-specific part; override them with
$LITEREALITY_TRELLIS2_REPO / $LITEREALITY_TRELLIS2_WEIGHTS.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

# The host's own smoke script uses these: sdpa attention, flex_gemm sparse conv, offline
# HF (the 4B checkpoint is already on disk), and expandable segments so a long batch does
# not fragment a unified-memory pool shared with other users.
os.environ.setdefault("ATTN_BACKEND", "sdpa")
os.environ.setdefault("SPARSE_CONV_BACKEND", "flex_gemm")
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")

DEFAULT_REPO = "/home/liaoheng/code/AgentGarten/worldrecon_lite/third_party/TRELLIS.2"
DEFAULT_WEIGHTS = "/home/liaoheng/code/AgentGarten/worldrecon_lite/weights/trellis2-4b"


def load_pipeline(repo: str, weights: str):
    """Load TRELLIS.2 once; a batch then reuses the same 4B pipeline."""
    sys.path.insert(0, repo)
    from trellis2.pipelines import Trellis2ImageTo3DPipeline

    pipe = Trellis2ImageTo3DPipeline.from_pretrained(weights)
    # Some TRELLIS.2 checkpoints nest the conditioner's `layer` one level down; the
    # host's working script patches it the same way.
    model = pipe.image_cond_model.model
    if not hasattr(model, "layer") and hasattr(model, "model"):
        model.layer = model.model.layer
    pipe.cuda()
    return pipe


def _keyed_rgba(path: Path):
    """Reference PNG → RGBA with the object's alpha keyed off the black background.

    Upstream `models/trellis/inference.py` installs a no-op RMBG whose whole job is this: TRELLIS
    wants a silhouette, and a hosted reference arrives on solid black. Without a matte a *dark*
    object (a black office chair on black) has no silhouette at all and the model invents a
    crumpled shell — which is exactly what this batch produced before.
    """
    import numpy as np
    from PIL import Image

    image = Image.open(path).convert("RGBA")
    arr = np.array(image)
    if arr[:, :, 3].min() < 250:  # already has real alpha
        return image
    rgb = arr[:, :, :3]
    mask = (rgb[:, :, 0] > 12) | (rgb[:, :, 1] > 12) | (rgb[:, :, 2] > 12)
    arr[:, :, 3] = mask.astype(np.uint8) * 255
    return Image.fromarray(arr)


def run_one(pipe, image_path: Path, out_path: Path, decimation: int,
            texture_size: int = 4096, seed: int = 42,
            remesh_project: float | None = None) -> tuple[int, int]:
    """Generate one object exactly the way upstream `inference.generate` does.

    The postprocess matters more than the sampling: `o_voxel.postprocess.to_glb` remeshes the
    implicit surface (remesh=True closes holes and drops floaters) and bakes a real texture while
    decimating. The earlier version of this driver decimated with trimesh and carried vertex
    colours across by nearest neighbour, which turned every concave mesh into a crumpled shell.
    """
    import numpy as np
    import torch
    from o_voxel.postprocess import to_glb

    image = _keyed_rgba(image_path)
    torch.manual_seed(seed)
    mesh = pipe.run(image, seed=seed)[0]
    mesh.simplify(16777216)  # nvdiffrast limit
    faces_before = int(mesh.faces.shape[0])

    glb = to_glb(
        vertices=mesh.vertices,
        faces=mesh.faces,
        attr_volume=mesh.attrs,
        coords=mesh.coords,
        attr_layout=mesh.layout,
        aabb=[[-0.5, -0.5, -0.5], [0.5, 0.5, 0.5]],
        voxel_size=mesh.voxel_size,
        decimation_target=int(decimation) if decimation else 1000000,
        texture_size=texture_size,
        remesh=True,
        remesh_band=1,
        # remesh_project=0 never re-projects the baked texture onto the remeshed surface, which
        # leaves blotches where the decimated triangles no longer match the UV atlas. Exposed as a
        # knob because the fix is per-asset, not universal.
        remesh_project=(
            float(os.environ.get("LR_TRELLIS_REMESH_PROJECT", "0"))
            if remesh_project is None
            else remesh_project
        ),
        verbose=False,
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # The spark image ships pillow-simd without webp animation support; asking o-voxel for
    # EXT_texture_webp crashes after generation completes.
    glb.export(str(out_path), extension_webp=False)
    faces_after = int(np.asarray(glb.faces).shape[0]) if hasattr(glb, "faces") else 0
    return faces_before, faces_after


def collect_pairs(source: Path, destination: Path) -> list[tuple[Path, Path]]:
    if source.is_dir():
        destination.mkdir(parents=True, exist_ok=True)
        return [
            (png, destination / f"{png.stem}.glb")
            for png in sorted(source.glob("*.png"))
            if not png.name.startswith("._")  # macOS resource-fork sidecars travel with tar
        ]
    if destination.suffix.lower() != ".glb":
        destination.mkdir(parents=True, exist_ok=True)
        destination = destination / f"{source.stem}.glb"
    else:
        destination.parent.mkdir(parents=True, exist_ok=True)
    return [(source, destination)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TRELLIS.2 image -> GLB batch runner")
    parser.add_argument("-i", "--image", type=Path, required=True, help="PNG, or a directory")
    parser.add_argument("-o", "--output", type=Path, required=True, help="GLB, or a directory")
    parser.add_argument("--decimation", type=int, default=50000, help="Target face count")
    parser.add_argument("--seed", type=int, default=42, help="Accepted for parity; unused")
    parser.add_argument("--texture-size", type=int, default=4096, help="Accepted for parity")
    parser.add_argument("--skip-existing", action="store_true")
    parser.add_argument(
        "--repo", default=os.environ.get("LITEREALITY_TRELLIS2_REPO", DEFAULT_REPO)
    )
    parser.add_argument(
        "--weights", default=os.environ.get("LITEREALITY_TRELLIS2_WEIGHTS", DEFAULT_WEIGHTS)
    )
    args = parser.parse_args(argv)

    pairs = collect_pairs(args.image.expanduser(), args.output.expanduser())
    if args.skip_existing:
        pairs = [(src, dst) for src, dst in pairs if not dst.exists()]
    if not pairs:
        print("[trellis2] nothing to do", flush=True)
        return 0

    print(f"[trellis2] {len(pairs)} image(s); loading the pipeline once", flush=True)
    started = time.time()
    pipe = load_pipeline(args.repo, args.weights)
    print(f"[trellis2] pipeline ready in {time.time() - started:.1f}s", flush=True)

    failures = 0
    for index, (image_path, out_path) in enumerate(pairs, 1):
        begin = time.time()
        print(f"[{index}/{len(pairs)}] {image_path.name} -> {out_path.name}", flush=True)
        try:
            before, after = run_one(
                pipe, image_path, out_path, args.decimation,
                texture_size=args.texture_size, seed=args.seed,
            )
            print(
                f"  done in {time.time() - begin:.1f}s  faces {before} -> {after}  "
                f"{out_path.stat().st_size / 1e6:.1f} MB",
                flush=True,
            )
        except Exception as exc:  # noqa: BLE001 — one bad reference must not lose the batch
            failures += 1
            print(f"  ERROR: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)

    print(f"[trellis2] {len(pairs) - failures}/{len(pairs)} ok in {time.time() - started:.1f}s")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
