#!/usr/bin/env bash
# Bootstrap the host-side tooling used by scripts/run_local.sh in a minimal
# Debian 12 sandbox (no root, no preinstalled strace/pip).  Everything is
# installed under the repo's .tooling/ and .localpylibs/ (gitignored).
# The supported deployment path remains Docker Compose (see docker-compose.yml).
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TOOLS="$ROOT/.tooling"
mkdir -p "$TOOLS/dl-strace" "$TOOLS/dl-unwind" "$TOOLS/ext-strace" "$TOOLS/ext-unwind" "$TOOLS/dl-pip" "$ROOT/.localpylibs"

# --- strace + libunwind (deb packages extracted locally, no root) ----------
if [ ! -x "$TOOLS/ext-strace/usr/bin/strace" ]; then
  cd "$TOOLS/dl-strace"
  curl -fsSL -o strace.deb http://deb.debian.org/debian/pool/main/s/strace/strace_6.1-0.1_amd64.deb
  dpkg-deb -x strace.deb "$TOOLS/ext-strace"
fi
if [ ! -f "$TOOLS/ext-unwind/usr/lib/x86_64-linux-gnu/libunwind-ptrace.so.0" ]; then
  cd "$TOOLS/dl-unwind"
  curl -fsSL -o unwind8.deb http://deb.debian.org/debian/pool/main/libu/libunwind/libunwind8_1.6.2-3_amd64.deb
  dpkg-deb -x unwind8.deb "$TOOLS/ext-unwind"
fi
"$TOOLS/ext-strace/usr/bin/strace" -V | head -1

# --- Flask into a local target (system python has no pip/Flask) ------------
if ! PYTHONPATH="$ROOT/.localpylibs" python3 -c "import flask" 2>/dev/null; then
  curl -fsSL -o "$TOOLS/dl-pip/get-pip.py" https://bootstrap.pypa.io/get-pip.py
  python3 "$TOOLS/dl-pip/get-pip.py" --quiet --target "$ROOT/.localpylibs" || true
  PYTHONPATH="$ROOT/.localpylibs" python3 -m pip install --quiet --target "$ROOT/.localpylibs" "Flask>=3.0,<4"
fi
PYTHONPATH="$ROOT/.localpylibs" python3 -c "import flask; print('Flask', flask.__version__)"

echo "[setup_host] done. Run: bash scripts/run_local.sh"
