"""`render_object` as a command, for harnesses with no MCP at all.

The refine pass needs one thing from its harness: a way to see its own build. Claude hosts that as
an in-process tool, Codex gets it over stdio MCP (`object_server.py`). The `dsh` harness has
neither, but it does have a shell — so the same renderer is exposed as a command the session can
run, and the printed JSON carries the montage path it should read next.

    python -m litereality_agent.pipeline.realism_authoring.author.render_object_cli \
        --obj-dir <room>/Objects/Procedural/<Name> --blender <blender binary> \
        --tag <Name> --targets '["<frame>.jpg", …]'

Prints one JSON object: `{"montage": "…", "note": "…"}` or `{"error": "…"}`.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from litereality_agent.pipeline.realism_authoring.author import refine_objects


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="render_object", description=__doc__)
    parser.add_argument("--obj-dir", required=True, type=Path,
                        help="the object's directory (holds object.py, textures/, object.md)")
    parser.add_argument("--blender", required=True, help="the Blender binary the agent already uses")
    parser.add_argument("--tag", required=True, help="object name; names the montage and the round")
    parser.add_argument("--targets", default="[]",
                        help="JSON array of real capture frames to compare against")
    parser.add_argument("--results", default=None,
                        help="where the montage is written (default: the refine RESULTS dir)")
    args = parser.parse_args(argv)

    if args.results:
        refine_objects.RESULTS = Path(args.results)
    obj_dir = Path(args.obj_dir).resolve()
    if not (obj_dir / "object.py").is_file():
        print(json.dumps({"error": f"no object.py in {obj_dir}"}))
        return 2
    targets = [Path(p) for p in json.loads(args.targets)]
    counter: dict = {}
    result = refine_objects._render_object_sync(obj_dir, targets, args.blender, args.tag, counter)
    print(json.dumps(result, default=str))
    return 0 if "error" not in result else 1


if __name__ == "__main__":
    raise SystemExit(main())
