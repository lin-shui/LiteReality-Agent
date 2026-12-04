#!/usr/bin/env python3
"""build_from_room.py — rebuild a Room/ definition into Room_preview/ (the build artifacts).

(en) Compile a Room/<scan>/ definition into Room_preview/<scan>/. For EVERY object (static or procedural)
it runs that object's `object.py` to materialize <name>.glb (procedural objects also materialize textures),
then assembles SHELL + objects into Room.glb (+ Room.blend). Cached object glbs are reused unless --regenerate.

This is what proves the definition is self-contained: for EVERY object, static or procedural
alike, it runs that object's `object.py` to produce a glb at Object/<name>.glb. A procedural
object's textures are materialized into Object/<name>_textures/ as well. The shell and the
objects are then assembled into Room.glb (and Room.blend alongside it).

    Room/<scan>/  (definition)  ---->  Room_preview/<scan>/

    python -m litereality_agent.room_ops.compile.build_from_room --room Room/office-elliott
    python -m litereality_agent.room_ops.compile.build_from_room --room Room/tea_room --regenerate

By default a cached object glb is reused; --regenerate forces every object.py to run again.
Cameras are included when the original scan frames are present, otherwise geometry only.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

from litereality_agent import console

from .. import paths as config

HERE = Path(__file__).resolve().parent


def find_blender() -> str:
    """Delegates to the canonical room-ops Blender resolver; see the note about the six
    copies that disagreed about macOS."""
    from litereality_agent.room_ops.paths import find_blender as _canonical

    return _canonical()


def find_forma() -> list[str] | None:
    """The Forma command, when this machine has one.

    `LR_FORMA` wins (point it at the native binary — 1.7 MB, ~8 ms per part), otherwise the
    npm/WASM package is used through npx (same engine, ~2 s of Node start-up per object).
    """
    import os

    explicit = os.environ.get("LR_FORMA")
    if explicit:
        return [explicit] if Path(explicit).exists() else explicit.split()
    binary = shutil.which("forma") or shutil.which("forma-3d")
    if binary:
        return [binary]
    if shutil.which("npx"):
        return ["npx", "-y", "forma-3d"]
    return None


def run_recipe_forma(obj_dir: Path, out_glb: Path, forma: list[str]) -> bool:
    """Build <obj_dir>/recipe.forma with Forma instead of running object.py.

    Forma is a 1.7 MB polyhedral modeller aimed at agents: the recipe is a dozen declarative
    lines instead of a few hundred of bpy, the build is milliseconds, and the output is a
    watertight GLB. It cannot do scene assembly, image textures or photometric renders — those
    stay in Blender — so this is a per-object alternative, not a replacement for the build.
    """
    recipe = obj_dir / "recipe.forma"
    try:
        r = subprocess.run([*forma, "eval", "--strict", "--scene", "--out", str(out_glb), str(recipe)],
                           capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(console.row("warn", obj_dir.name, f"forma failed: {exc}", "cyan"))
        return False
    if r.returncode != 0 or not out_glb.is_file():
        detail = (r.stdout + r.stderr).strip().splitlines()[-2:]
        print(console.row("warn", obj_dir.name, "forma: " + " / ".join(detail)[:140], "cyan"))
        return False
    return out_glb.stat().st_size > 20


def run_object_py(
    obj_dir: Path,
    name: str,
    is_proc: bool,
    out_glb: Path,
    texdir: Path,
    blender: str,
    regenerate: bool,
) -> bool:
    """The uniform interface: run obj_dir/object.py -- <texdir> <out_glb> to emit its glb."""
    if out_glb.exists() and not regenerate:
        print(console.row("reused", name, "cached  (--regenerate to rebuild)", "cyan"))
        return True
    script = obj_dir / "object.py"
    recipe = obj_dir / "recipe.forma"
    out_glb.parent.mkdir(parents=True, exist_ok=True)
    if recipe.is_file():
        forma = find_forma()
        if forma:
            import tempfile

            staging = tempfile.TemporaryDirectory(prefix=f".{name}-forma-", dir=out_glb.parent)
            candidate = Path(staging.name) / out_glb.name
            t0 = time.time()
            if run_recipe_forma(obj_dir, candidate, forma):
                candidate.replace(out_glb)
                print(console.row("ok", name, f"forma {time.time() - t0:.2f}s", "cyan"))
                return True
            print(console.row("warn", name, "recipe.forma failed — falling back to object.py", "cyan"))
    if not script.exists():
        print(console.row("error", name, "no object.py and no usable recipe.forma", "cyan"))
        return False
    # Blender can exit zero after a Python error. Build away from the cache so an
    # old GLB cannot impersonate the result of a failed regeneration.
    import tempfile

    staging = tempfile.TemporaryDirectory(prefix=f".{name}-build-", dir=out_glb.parent)
    candidate = Path(staging.name) / out_glb.name
    cmd = [blender, "-b", "--python-exit-code", "1", "--python", str(script),
           "--", str(texdir), str(candidate)]
    t0 = time.time()
    try:
        r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        valid = (r.returncode == 0 and candidate.is_file() and candidate.stat().st_size >= 20)
        if valid:
            with candidate.open("rb") as stream:
                valid = stream.read(4) == b"glTF"
        if valid:
            candidate.replace(out_glb)
    finally:
        staging.cleanup()
    took = f"{console.colour('dim')}{time.time() - t0:5.1f}s{console.colour('off')}"
    if not valid:
        tail = r.stderr.decode(errors="replace").strip().splitlines()[-1:] or ["(no stderr)"]
        print(console.row("error", name, f"{'regen' if is_proc else 'wrap'} FAILED — {tail[0][:60]}",
                          "cyan"))
        return False
    size = console.human_bytes(out_glb.stat().st_size)
    kind = "regen" if is_proc else "wrap "
    print(f"{console.row('done', name, f'{kind}  {size:<9}', 'cyan')}{took}")
    return True


def materialize_textures(obj_dir: Path, texdir: Path) -> int:
    """Rebuild the textures into texdir from the textures.json recipe (download from Poly Haven,
    then recolour). Bundled fallback files are copied across too. Returns the texture count."""
    recipe_p = obj_dir / "textures.json"
    if not recipe_p.exists():
        return 0
    try:
        from .fetch_textures import materialize
    except ImportError:
        from fetch_textures import materialize  # type: ignore
    made = materialize(json.loads(recipe_p.read_text()), texdir)
    bundled = obj_dir / "textures"
    if bundled.is_dir():
        texdir.mkdir(parents=True, exist_ok=True)
        for bf in bundled.glob("*"):
            target = texdir / bf.name
            # In-place refinement may already materialize into the bundled directory.
            # A texture does not need copying onto itself (including hardlink aliases).
            if target.exists() and bf.samefile(target):
                continue
            shutil.copy2(bf, target)
    return len(made)


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--room", required=True, help="the Room/<scan> definition directory")
    ap.add_argument("--out", help="output dir (default Room_preview/<scan>)")
    ap.add_argument("--regenerate", action="store_true", help="force every object.py to run again")
    args = ap.parse_args()

    roomdir = Path(args.room).resolve()
    # the room/ dir can be the baseline (…/<scan>/scene_init/scene_stage/room_init/room) or a harness
    # iteration (…/<scan>/scene_init/scene_stage/stage_N/iteration_M/room) — derive <scan> as the
    # folder directly under the output root.
    out_root = config.output_root()
    scan = None
    p = roomdir
    while p.parent != p:
        if p.parent == out_root:
            scan = p.name
            break
        p = p.parent
    if scan is None:  # fallback (Week3 layout Room/<scan> or loose dir)
        scan = roomdir.parent.name if roomdir.name == "room" else roomdir.name
    manifest = json.loads((roomdir / "manifest.json").read_text())
    blender = find_blender()

    # the preview is a SIBLING of the room/ it's built from (so each iteration owns its own).
    preview = Path(args.out) if args.out else (roomdir.parent / "room_preview")
    obj_out = preview / "Object"
    obj_out.mkdir(parents=True, exist_ok=True)

    # 1. Run each object's object.py, materializing its glb (+ procedural textures) into Object/
    print(console.rule(f"build · {scan} · {len(manifest['assets'])} objects"))
    built, failed = 0, []
    textures_note: dict[str, int] = {}
    pv_manifest = {"scene": scan, "glb_dir": "Object", "assets": []}
    for a in manifest["assets"]:
        name = a["object"]
        is_proc = a["source"] == "procedural"
        sub = "Procedural" if is_proc else "Static"
        obj_dir = roomdir / "Objects" / sub / name
        out_glb = obj_out / f"{name}.glb"
        if is_proc:  # rebuild the textures into the preview from the textures.json recipe
            texdir = obj_out / f"{name}_textures"
            n = materialize_textures(obj_dir, texdir)
            if n:
                textures_note[name] = n
        else:
            texdir = obj_dir  # static: texdir is a placeholder (object.py loads its bundled glb)
        ok = run_object_py(obj_dir, name, is_proc, out_glb, texdir, blender, args.regenerate)
        built += ok
        if not ok:
            failed.append(name)
        e = dict(a)
        e["glb"] = f"Object/{name}.glb"
        pv_manifest["assets"].append(e)

    if failed:
        print(console.row("error", "objects", f"failed to build: {', '.join(failed)}", "yellow"))
        return 1

    # 1b. ROOM-LEVEL materials (walls/floor/ceiling PBR the authoring fetched): re-materialize from
    # the room's textures.json recipe into <roomdir>/materials, so a COMPACT room definition that
    # ships the RECIPE only (no image binaries) still rebuilds. Room.py's MAT_DIR = <roomdir>/materials.
    room_recipe = roomdir / "textures.json"
    if room_recipe.exists():
        matdir = roomdir / "materials"
        recipe = json.loads(room_recipe.read_text())
        # skip the download when the images are already present (normal in-place builds), unless forced
        if args.regenerate or any(not (matdir / fn).exists() for fn in recipe):
            try:
                from .fetch_textures import materialize
            except ImportError:
                from fetch_textures import materialize  # type: ignore
            made = materialize(recipe, matdir)
            print(f"  room materials: rebuilt {len(made)} textures -> {matdir}")

    # 2. Write the preview manifest (each glb points at Object/<name>.glb)
    (preview / "manifest.json").write_text(json.dumps(pv_manifest, indent=2), encoding="utf-8")

    # 3. Shell + cameras: include cameras when the original frames exist, otherwise build
    #    geometry only — the SHELL in the definition is enough for the shell itself.
    scan_frames = config.resolve_scan_dir(scan)
    scan_dir = scan_frames if (scan_frames / "room.usdz").exists() else roomdir

    out_glb = preview / "Room.glb"
    out_glb.unlink(missing_ok=True)
    # Run Room/<scan>/Room.py (its own copy of the SHELL); the shell rebuilds from SHELL, no usdz
    cmd = [
        blender,
        "-b",
        "--python-exit-code",
        "1",
        "--python",
        str(roomdir / "Room.py"),
        "--",
        str(scan_dir),
        str(preview),
        str(out_glb),
    ]
    log = preview / "build.log"
    t0 = time.time()
    r = console.run_logged(cmd, log, "assembling", "yellow")
    took = f"{console.colour('dim')}{time.time() - t0:5.1f}s{console.colour('off')}"
    # Whether the capture's ARKit cameras were found is worth stating: without them the room
    # still assembles, just without the viewpoints everything downstream compares against.
    detail = "with cameras" if scan_dir is scan_frames else "NO frames — geometry only"
    if r.returncode != 0:
        print(console.row("error", "assemble", f"Blender exited {r.returncode}", "yellow"))
        for line in log.read_text(encoding="utf-8", errors="replace").splitlines()[-15:]:
            print(f"     {console.colour('dim')}{line}{console.colour('off')}")
        print(f"     {console.colour('dim')}… full log: {console.short(log)}{console.colour('off')}")
        return r.returncode

    if not out_glb.is_file():
        print(console.row("error", "Room.glb", f"missing   {detail}", "yellow"))
        return 1

    size = console.human_bytes(out_glb.stat().st_size)
    print(f"{console.row('done' if not failed else 'error', 'Room.glb', f'{size:<9} {detail}', 'yellow')}{took}")
    mark = "done" if built == len(manifest["assets"]) else "error"
    summary = f"{built}/{len(manifest['assets'])} objects" + (f"  ✗ {', '.join(failed)}" if failed else "")
    print(console.row(mark, "objects", summary, "yellow"))
    print(f"   {console.colour('dim')}preview → {console.short(preview)}{console.colour('off')}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
