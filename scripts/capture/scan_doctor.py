#!/usr/bin/env python3
"""Preflight one RoomPlan capture before spending a pipeline run on it.

    uv run python scripts/capture/scan_doctor.py ~/scans/living-room
    uv run python scripts/capture/scan_doctor.py ~/scans/living-room --env-only
    uv run python scripts/capture/scan_doctor.py ~/scans/living-room --json

Every check below mirrors a read `ingest` actually performs, so a failure here is
a failure the first pipeline stage would hit minutes (and, with reference-image
generation, a little money) later:

    room.usdz        extract_scene.copy_scan_files  -> "Missing room.usdz under <scan>"
    frame_*.jpg      scanner_capture.load_scan_frames_no_video
    depth_*.png      scanner_capture.load_scan_frames_no_video
    frame_*.json     scanner_capture.load_frame_info (intrinsics, cameraPoseARFrame)
    pointcloud.pcd   extract_scene._pcd_to_vertex_obj  (ascii / binary, never compressed)
    depth fallback   extract_scene._depth_frames_to_vertex_obj

It also reports the machine-side prerequisites the later stages need (Blender,
Modal, an image-generation key, agent CLIs) so one pass says whether the whole
chain can run, not just the capture.

Exit codes: 0 = no hard failure (warnings allowed), 1 = at least one hard failure.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import struct
import sys
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCAN_MARKERS = ("room.usdz", "roomplan/room.usdz")

PASS, WARN, FAIL = "pass", "warn", "fail"
_MARK = {PASS: "+", WARN: "~", FAIL: "!"}


class Report:
    def __init__(self) -> None:
        self.rows: list[dict[str, str]] = []

    def _add(self, status: str, group: str, message: str, hint: str = "") -> None:
        self.rows.append({"status": status, "group": group, "message": message, "hint": hint})

    def ok(self, group: str, message: str, hint: str = "") -> None:
        self._add(PASS, group, message, hint)

    def warn(self, group: str, message: str, hint: str = "") -> None:
        self._add(WARN, group, message, hint)

    def fail(self, group: str, message: str, hint: str = "") -> None:
        self._add(FAIL, group, message, hint)

    @property
    def counts(self) -> Counter:
        return Counter(row["status"] for row in self.rows)

    def render(self) -> str:
        lines: list[str] = []
        group = None
        for row in self.rows:
            if row["group"] != group:
                group = row["group"]
                lines.append(f"\n{group}")
            lines.append(f"  {_MARK[row['status']]} {row['message']}")
            if row["hint"]:
                lines.append(f"      -> {row['hint']}")
        counts = self.counts
        verdict = "READY" if not counts[FAIL] else "NOT READY"
        lines.append(
            f"\n{verdict}: {counts[PASS]} passed, {counts[WARN]} warning(s), "
            f"{counts[FAIL]} failure(s)"
        )
        return "\n".join(lines)


# ── tiny readers: enough to answer the questions the pipeline asks ──────────


def png_header(path: Path) -> tuple[int, int, int, int] | None:
    """(width, height, bit depth, colour type) from a PNG IHDR, or None."""
    try:
        with path.open("rb") as handle:
            head = handle.read(29)
    except OSError:
        return None
    if not head.startswith(b"\x89PNG\r\n\x1a\n") or head[12:16] != b"IHDR":
        return None
    width, height = struct.unpack(">II", head[16:24])
    return width, height, head[24], head[25]


def jpeg_size(path: Path) -> tuple[int, int] | None:
    """(width, height) from the first SOF marker of a JPEG, or None."""
    try:
        with path.open("rb") as handle:
            if handle.read(2) != b"\xff\xd8":
                return None
            while True:
                byte = handle.read(1)
                if not byte:
                    return None
                if byte != b"\xff":
                    continue
                marker = handle.read(1)
                while marker == b"\xff":
                    marker = handle.read(1)
                if not marker:
                    return None
                code = marker[0]
                if code in (0xD8, 0xD9) or 0xD0 <= code <= 0xD7:
                    continue
                length = struct.unpack(">H", handle.read(2))[0]
                if 0xC0 <= code <= 0xCF and code not in (0xC4, 0xC8, 0xCC):
                    handle.read(1)  # precision
                    height, width = struct.unpack(">HH", handle.read(4))
                    return width, height
                handle.seek(length - 2, 1)
    except (OSError, struct.error):
        return None


def pcd_header(path: Path) -> dict[str, str]:
    """ASCII header of a PCD file (everything before the DATA line)."""
    header: dict[str, str] = {}
    try:
        with path.open("rb") as handle:
            for raw in handle.read(8192).split(b"\n"):
                text = raw.decode("ascii", "replace").strip()
                if not text or text.startswith("#"):
                    continue
                key, _, rest = text.partition(" ")
                header[key.upper()] = rest.strip()
                if key.upper() == "DATA":
                    break
    except OSError:
        return {}
    return header


def _indices(folder: Path, pattern: str, prefix: str) -> dict[int, Path]:
    found: dict[int, Path] = {}
    for path in folder.glob(pattern):
        stem = path.stem
        if not stem.startswith(prefix):
            continue
        tail = stem[len(prefix) :]
        if tail.isdigit():
            found[int(tail)] = path
    return found


def _short(indexes: list[int], limit: int = 8) -> str:
    text = ", ".join(str(i) for i in indexes[:limit])
    return text + (f", ... ({len(indexes)} total)" if len(indexes) > limit else "")


# ── the capture side ────────────────────────────────────────────────────────


def check_capture(capture: Path, r: Report) -> None:
    group = f"capture  {capture}"
    if not capture.is_dir():
        r.fail(group, f"{capture} is not a directory")
        return

    usdz = next((capture / marker for marker in SCAN_MARKERS if (capture / marker).is_file()), None)
    if usdz is None:
        r.fail(
            group,
            "no room.usdz (RoomPlan export)",
            "the app writes room.usdz at the scan root (older exports nest it under roomplan/); "
            "without it ingest cannot build walls, objects or openings",
        )
    elif usdz.stat().st_size < 1024:
        r.warn(
            group,
            f"{usdz.relative_to(capture)} is only {usdz.stat().st_size} B",
            "an empty RoomPlan export usually means the room was never 'flushed' — rescan",
        )
    else:
        r.ok(group, f"room.usdz ({usdz.stat().st_size / 1024:.0f} KB)")

    frames = _indices(capture, "frame_*.jpg", "frame_")
    poses = _indices(capture, "frame_*.json", "frame_")
    depths = _indices(capture, "depth_*.png", "depth_")
    confs = _indices(capture, "conf_*.png", "conf_")

    if not frames:
        r.fail(group, "no frame_*.jpg", "the capture ships RGB frames; check the export folder")
    elif len(frames) < 20:
        r.warn(
            group,
            f"{len(frames)} RGB frames",
            "fewer than ~20 frames gives thin coverage; "
            "rescanning with a slower walk is cheaper than fixing a thin room later",
        )
    else:
        r.ok(group, f"{len(frames)} RGB frames")

    if not depths:
        r.fail(group, "no depth_*.png", "depth is unprojected into the scene point cloud")
    else:
        sample = png_header(depths[min(depths)])
        if sample is None:
            r.fail(group, f"{depths[min(depths)].name} is not a readable PNG")
        else:
            width, height, bits, colour = sample
            note = f"{width}x{height}, {bits}-bit"
            if bits == 16:
                r.ok(group, f"depth {note}")
            else:
                r.warn(
                    group,
                    f"depth {note}",
                    "ARKit depth is uint16 millimetres; an 8-bit depth leaves ~4 m of usable range",
                )
            if height and width and abs(width / height - 4 / 3) > 0.02:
                r.warn(group, f"depth aspect {width}:{height}", "expected 4:3 (e.g. 256x192)")

    if not poses:
        r.fail(group, "no frame_*.json", "poses + intrinsics live in the per-frame JSON")
    else:
        missing_json = sorted(set(frames) - set(poses))
        missing_depth = sorted(set(frames) - set(depths))
        if missing_json:
            r.fail(
                group,
                f"{len(missing_json)} frame(s) without a JSON pose",
                f"missing indices: {_short(missing_json)}",
            )
        if missing_depth:
            r.fail(
                group,
                f"{len(missing_depth)} frame(s) without a depth PNG",
                f"missing indices: {_short(missing_depth)}",
            )
        if not missing_json and not missing_depth:
            r.ok(group, "every RGB frame has a pose JSON and a depth PNG")
        sample = poses[min(poses)]
        try:
            meta = json.loads(sample.read_text())
        except (OSError, ValueError) as exc:
            r.fail(group, f"{sample.name} is unreadable ({exc})")
            meta = {}
        keys = ("intrinsics", "cameraPoseARFrame")
        missing = [key for key in keys if key not in meta]
        if missing:
            r.fail(
                group,
                f"{sample.name} lacks {', '.join(missing)}",
                "load_frame_info reads exactly these two arrays",
            )
        elif meta:
            r.ok(group, "pose JSON carries intrinsics (3x3) and cameraPoseARFrame (4x4)")

    if frames:
        first = frames[min(frames)]
        size = jpeg_size(first)
        if size is None:
            r.fail(group, f"{first.name} is not a readable JPEG")
        else:
            width, height = size
            r.ok(group, f"RGB {width}x{height}")
            if width < 1280:
                r.warn(
                    group,
                    f"RGB is only {width} px wide",
                    "crops for small objects get soft below ~1280 px",
                )

    if confs:
        r.ok(group, f"{len(confs)} confidence maps (optional, used to filter depth edges)")
    else:
        r.warn(group, "no conf_*.png", "optional — the pipeline runs without confidence maps")

    obj = capture / "textured_output.obj"
    pcd = capture / "pointcloud.pcd"
    if obj.is_file():
        r.ok(group, f"textured_output.obj ({obj.stat().st_size / 1e6:.1f} MB)")
    elif pcd.is_file():
        header = pcd_header(pcd)
        mode = (header.get("DATA") or "ascii").lower()
        points = header.get("POINTS") or "?"
        if mode == "binary_compressed":
            r.fail(
                group,
                "pointcloud.pcd is DATA binary_compressed",
                "extract_scene refuses LZF; re-export ascii or binary",
            )
        else:
            r.ok(
                group,
                f"pointcloud.pcd ({mode}, {points} points, {pcd.stat().st_size / 1e6:.1f} MB)",
            )
    elif depths and poses:
        r.warn(
            group,
            "no pointcloud.pcd / textured_output.obj",
            "ingest will unproject the depth frames instead — slower and noisier, but it runs",
        )
    else:
        r.fail(
            group,
            "no geometry source",
            "need pointcloud.pcd, textured_output.obj, or depth frames to unproject",
        )

    for name in ("scan_label.json", "scan_thumbnail.jpg"):
        if (capture / name).is_file():
            r.ok(group, f"{name} (optional, nice for finding the scan later)")
    size = sum(p.stat().st_size for p in capture.rglob("*") if p.is_file())
    r.ok(group, f"capture is {size / 1e6:.0f} MB on disk")


# ── the machine side ────────────────────────────────────────────────────────


def _env_file() -> Path:
    return REPO_ROOT / ".env"


def _dotenv_keys() -> dict[str, str]:
    """KEY -> value from .env (values are never printed, only presence checked)."""
    values: dict[str, str] = {}
    path = _env_file()
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip().removeprefix("export ").strip()] = value.strip().strip("\"'")
    return values


def check_env(r: Report) -> None:
    group = "machine"
    settings = _dotenv_keys()

    def value(key: str) -> str:
        return os.environ.get(key) or settings.get(key, "")

    if _env_file().is_file():
        r.ok(group, ".env found")
    else:
        r.warn(group, "no .env in the repo", "cp .env.example .env, then fill it in")

    image_key = value("OPENAI_API_KEY") or value("GEMINI_API_KEY")
    if image_key:
        r.ok(group, "image-generation key present (object reference images)")
    else:
        r.warn(
            group,
            "no OPENAI_API_KEY / GEMINI_API_KEY",
            "ingest still finishes: every object logs `[error_fallback]` and uses its raw crop "
            "as the reference, so reconstructed furniture is cruder — the same trade as "
            "`--skip-image-generation`",
        )

    blender = value("BLENDER_PATH")
    if not blender:
        r.fail(
            group,
            "BLENDER_PATH is unset",
            "point it at the install DIRECTORY (e.g. /Applications/Blender.app/Contents/MacOS)",
        )
    else:
        candidates = [Path(blender) / "blender", Path(blender) / "blender.exe"]
        found = next((path for path in candidates if path.is_file()), None)
        if found is None:
            r.fail(
                group,
                f"BLENDER_PATH={blender} holds no blender binary",
                "it is the directory containing `blender`, not the binary itself",
            )
        else:
            r.ok(group, f"Blender at {found}")

    modal = value("MODAL_TOKEN_ID") or value("MODAL_PROFILE") or value("TRELLIS_PYTHON")
    if modal:
        r.ok(group, "TRELLIS/GroundingDINO runtime configured (Modal or local GPU)")
    else:
        r.fail(
            group,
            "no Modal token and no TRELLIS_PYTHON",
            "reconstruct needs a GPU runtime: `uv run litereality setup` (Modal, recommended) "
            "or a local Linux GPU (deploy/local-gpu.md)",
        )

    for cli, role in (("claude", "reconstruction reasoning"), ("codex", "room authoring")):
        if shutil.which(cli):
            r.ok(group, f"`{cli}` on PATH ({role})")
        else:
            r.warn(
                group,
                f"`{cli}` not on PATH ({role})",
                "install and log in, or point LR_*_PROVIDER at a harness you do have",
            )

    if shutil.which("uv"):
        r.ok(group, "uv on PATH")
    else:
        r.fail(group, "uv not on PATH", "https://docs.astral.sh/uv/")

    venv = REPO_ROOT / ".venv"
    if venv.is_dir() and any((venv / "lib").glob("python*/site-packages/litereality_agent*")):
        r.ok(group, "project environment installed")
    else:
        r.warn(
            group, "project environment looks cold", "uv sync --frozen --extra modal --group dev"
        )

    free = shutil.disk_usage(REPO_ROOT).free / 1e9
    if free < 20:
        r.warn(group, f"only {free:.0f} GB free", "a scene's run tree runs into the GBs")
    else:
        r.ok(group, f"{free:.0f} GB free")


def next_command(capture: Path, r: Report) -> str:
    name = capture.name
    scans_dir = os.environ.get("LR_SCANS_DIR") or str(REPO_ROOT / "scans_uploaded")
    inside = capture.parent == Path(scans_dir).expanduser().resolve()
    target = name if inside else str(capture)
    if r.counts[FAIL]:
        return f"# fix the failures above, then:  uv run litereality run {target}"
    return f"uv run litereality run {target}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="scan_doctor", description="Preflight a RoomPlan capture for LiteReality-Agent"
    )
    parser.add_argument("scan", type=Path, help="capture folder (or a run/<scan> package)")
    parser.add_argument("--env-only", action="store_true", help="skip capture checks")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)

    capture = args.scan.expanduser()
    if (capture / "scene.json").is_file():
        try:
            package = json.loads((capture / "scene.json").read_text())
            named = package.get("capture") or package.get("scan")
        except (OSError, ValueError):
            named = None
        if named:
            capture = Path(named).expanduser()
    capture = capture.resolve()

    report = Report()
    if not args.env_only:
        check_capture(capture, report)
    check_env(report)

    counts = report.counts
    if args.json:
        print(
            json.dumps(
                {
                    "capture": str(capture),
                    "rows": report.rows,
                    "passed": counts[PASS],
                    "warnings": counts[WARN],
                    "failures": counts[FAIL],
                },
                indent=2,
            )
        )
    else:
        print(report.render())
        print(f"\nnext: {next_command(capture, report)}\n")
    return int(bool(counts[FAIL]))


if __name__ == "__main__":
    sys.exit(main())
