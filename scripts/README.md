# scripts/

Standalone capture tooling. Nothing here is imported by the package — these are entry points you
run directly. All of them resolve the repo root themselves, so they work from any working
directory.

The supported entrypoint is `uv run litereality`. Files here are maintenance and batch wrappers,
not importable application code. Use `uv run litereality stage <name> <scene>` for one stage.

## Capture utilities

Check a capture before spending a run on it, then fuse it into geometry:

- `capture/scan_doctor.py` — preflight one scan folder (files, frame/depth/pose pairing,
  point-cloud mode) plus the machine prerequisites. Exit code 1 on a hard failure, so it
  works as a gate: `uv run python scripts/capture/scan_doctor.py ~/scans/<room>`.

Fuse the raw RoomPlan capture into geometry for render-vs-real comparison.

- `capture/build_meshes.py` — per-scene TSDF mesh from RGB + depth + poses
- `capture/build_pointclouds.py` — per-scene fused colored point cloud
- `capture/colorize_pcd.py` — colorize the scanner's point cloud from RGB frames
- `capture/shrink_scan.py` — reduce capture size without changing pipeline semantics

## Remote model offload

The GPU models can run on another machine while this one only orchestrates.

- `remote/trellis_spark.sh` — a `TRELLIS_PYTHON` stand-in: ships a folder of reference PNGs
  to a remote GPU host over ssh, runs the batch there, brings the GLBs back. Knobs:
  `LR_SPARK_HOST` (default `spark`), `LR_SPARK_CONDA` (default `trellis2`).
- `remote/spark_trellis_batch.py` — the GPU-side runner it pushes and executes inside the
  TRELLIS.2 environment: loads the 4B pipeline once, generates every PNG, decimates to
  ~50k faces, carries per-vertex PBR attributes across, writes `<stem>.glb`.
