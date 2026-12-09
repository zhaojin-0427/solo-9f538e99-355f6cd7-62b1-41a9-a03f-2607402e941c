#!/usr/bin/env bash
# Generate the 64 MiB table + 20 sample batches if missing.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
if [ ! -s data/color_table.bin ] || [ "$(stat -c%s data/color_table.bin 2>/dev/null || echo 0)" != "67108864" ]; then
  echo "[gen_data] generating table and samples with the project Python..."
  PYTHONPATH="$ROOT/src" python3 -m colorlab.tablegen "$@"
else
  echo "[gen_data] data/color_table.bin already 64 MiB; regenerating sample metadata only"
  PYTHONPATH="$ROOT/src" python3 -m colorlab.tablegen
fi
