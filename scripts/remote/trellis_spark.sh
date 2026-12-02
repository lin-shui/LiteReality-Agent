#!/usr/bin/env bash
# TRELLIS_PYTHON stand-in: run TRELLIS.2 on a remote GPU host (DGX Spark / GB10) over ssh.
#
# `LocalTrellisService` invokes  <TRELLIS_PYTHON> <launcher.py> -i DIR -o DIR …, expecting
# `<out>/<asset_id>.glb` per input PNG. This script drops the launcher, ships the reference
# folder to the GPU host, runs `spark_trellis_batch.py` there inside the TRELLIS.2 conda env,
# and brings the GLBs back — so the Mac end never loads torch and needs no NVIDIA hardware.
#
#   .env:  TRELLIS_PYTHON=/abs/path/scripts/remote/trellis_spark.sh
#
# Knobs (all optional):
#   LR_SPARK_HOST      ssh host alias            (default: spark)
#   LR_SPARK_CONDA     conda env on that host    (default: trellis2)
#   LR_SPARK_DRIVER    driver path on that host  (default: ~/lr_trellis_batch.py)
#
# The driver is pushed from this repo on every run, so the local copy is the source of truth.
set -euo pipefail

host="${LR_SPARK_HOST:-spark}"
conda_env="${LR_SPARK_CONDA:-trellis2}"
driver="${LR_SPARK_DRIVER:-lr_trellis_batch.py}"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ $# -lt 1 ]]; then
  echo "usage: $0 <launcher.py> -i DIR -o DIR [--decimation N] [--seed N] …" >&2
  exit 2
fi
shift  # the repo's launcher path only means something to a local torch environment

input=""
output=""
passthru=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    -i | --image)
      input="$2"
      shift 2
      ;;
    -o | --output)
      output="$2"
      shift 2
      ;;
    --decimation | --seed | --texture-size)
      passthru+=("$1" "$2")
      shift 2
      ;;
    --parallel | --model | --pipeline-type | --_shard)
      shift 2  # one pipeline on the GPU host; model/weights come from the driver's defaults
      ;;
    *)
      shift
      ;;
  esac
done

if [[ -z "$input" || -z "$output" ]]; then
  echo "trellis_spark: both -i and -o are required" >&2
  exit 2
fi
if [[ ! -e "$input" ]]; then
  echo "trellis_spark: input not found: $input" >&2
  exit 2
fi

echo "[trellis_spark] $host:$conda_env <- $(basename "$input")" >&2
scp -q "$here/spark_trellis_batch.py" "$host:~/$driver"

work="$(ssh -o BatchMode=yes "$host" 'mktemp -d /tmp/lr_trellis.XXXXXX')"
cleanup() { ssh -o BatchMode=yes "$host" "rm -rf '$work'" >/dev/null 2>&1 || true; }
trap cleanup EXIT

if [[ -d "$input" ]]; then
  ssh -o BatchMode=yes "$host" "mkdir -p '$work/in' '$work/out'"
  # COPYFILE_DISABLE keeps macOS from adding "._name" resource-fork sidecars, which would
  # arrive as unreadable ".png" files and make the batch report failures that are not real.
  COPYFILE_DISABLE=1 tar --exclude '._*' --exclude '.DS_Store' -C "$input" -cf - . \
    | ssh -o BatchMode=yes "$host" "tar -C '$work/in' -xf -"
else
  ssh -o BatchMode=yes "$host" "mkdir -p '$work/in' '$work/out'"
  scp -q "$input" "$host:$work/in/"
fi

set +e
# Forward the driver's tuning knobs (texture size, remesh projection, …) so a per-asset fix does
# not need a second copy of the driver on the GPU host.
forward=""
for var in LR_TRELLIS_REMESH_PROJECT LR_TRELLIS_TEXTURE_SIZE LR_TRELLIS_BAND; do
  value="${!var:-}"
  [ -n "$value" ] && forward="$forward $var=$value"
done
ssh -o BatchMode=yes "$host" \
  "source \$HOME/miniconda3/etc/profile.d/conda.sh && conda activate '$conda_env' && \
   $forward python \$HOME/$driver -i '$work/in' -o '$work/out' ${passthru[*]:-}"
rc=$?
set -e

if [[ $rc -eq 0 ]]; then
  mkdir -p "$output"
  ssh -o BatchMode=yes "$host" "tar -C '$work/out' -cf - ." | tar -C "$output" -xf -
  echo "[trellis_spark] $(find "$output" -name '*.glb' | wc -l | tr -d ' ') GLB(s) -> $output" >&2
else
  echo "[trellis_spark] remote generation failed (exit $rc)" >&2
fi
exit "$rc"
