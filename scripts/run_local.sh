#!/usr/bin/env bash
# Native (non-Docker) end-to-end run used in sandboxes without a Docker
# daemon.  It reproduces the Compose topology exactly:
#
#   browser/curl -> Flask web (127.0.0.1:8080)
#                      ├─ station A (python -m colorlab.station_server :8011)
#                      └─ station B (python -m colorlab.station_server :8012)
#
# Both station processes are launched UNDER STRACE from the first instruction,
# so results/strace-{a,b}.trace.log contain the startup whole-table reads and
# every later mode switch / paged read.  Then scripts/acceptance.py drives the
# required scenario and scripts/analyze_strace.py verifies coverage.
#
# Environment overrides: WEB_PORT=8080 PORT_A=8011 PORT_B=8012
#                        STRACE_BIN=/path/to/strace
set -u
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

WEB_PORT="${WEB_PORT:-8080}"
PORT_A="${PORT_A:-8011}"
PORT_B="${PORT_B:-8012}"
WEB_URL="http://127.0.0.1:${WEB_PORT}"
RES="$ROOT/results"
mkdir -p "$RES"

# --- locate strace (prefer a locally extracted one with its libunwind) ------
if [ -z "${STRACE_BIN:-}" ]; then
  if [ -x "$ROOT/.tooling/ext-strace/usr/bin/strace" ]; then
    STRACE_BIN="$ROOT/.tooling/ext-strace/usr/bin/strace"
    export LD_LIBRARY_PATH="$ROOT/.tooling/ext-unwind/usr/lib/x86_64-linux-gnu${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
  elif command -v strace >/dev/null 2>&1; then
    STRACE_BIN="$(command -v strace)"
  else
    echo "ERROR: strace not found. Run scripts/setup_host.sh first, or set STRACE_BIN." >&2
    exit 3
  fi
fi
echo "[run_local] strace: $STRACE_BIN"

# --- python path: project src + optional local Flask target ----------------
PYPATH="$ROOT/src"
if [ -d "$ROOT/.localpylibs" ]; then PYPATH="$PYPATH:$ROOT/.localpylibs"; fi
export PYTHONPATH="$PYPATH"
export PYTHONUNBUFFERED=1

# --- data ------------------------------------------------------------------
if [ ! -s "$ROOT/data/color_table.bin" ] || [ "$(stat -c%s "$ROOT/data/color_table.bin" 2>/dev/null || echo 0)" != "67108864" ]; then
  echo "[run_local] generating data..."
  python3 -m colorlab.tablegen
fi

# --- clean stale processes -------------------------------------------------
pkill -f 'colorlab.station_server' 2>/dev/null || true
pkill -f 'colorlab.web_server' 2>/dev/null || true
pkill -f 'ext-strace/usr/bin/strace' 2>/dev/null || true
sleep 1

cleanup() {
  echo "[run_local] stopping stack..."
  pkill -f 'colorlab.web_server' 2>/dev/null || true
  pkill -f 'colorlab.station_server' 2>/dev/null || true
  sleep 1
  pkill -f 'ext-strace/usr/bin/strace' 2>/dev/null || true
}
trap cleanup EXIT

# --- start the two traced resident stations --------------------------------
TRACE_OPTS=(-f -tt -s 16 -e trace=openat,pread64,read,close)

nohup "$STRACE_BIN" "${TRACE_OPTS[@]}" -o "$RES/strace-a.trace.log" \
  env PYTHONPATH="$PYPATH" python3 -m colorlab.station_server \
  --name A --table "$ROOT/data/color_table.bin" --host 127.0.0.1 --port "$PORT_A" --mode full \
  > "$RES/station-a.out.log" 2>&1 &
echo $! > "$RES/strace-a.pid"

nohup "$STRACE_BIN" "${TRACE_OPTS[@]}" -o "$RES/strace-b.trace.log" \
  env PYTHONPATH="$PYPATH" python3 -m colorlab.station_server \
  --name B --table "$ROOT/data/color_table.bin" --host 127.0.0.1 --port "$PORT_B" --mode full \
  > "$RES/station-b.out.log" 2>&1 &
echo $! > "$RES/strace-b.pid"

# --- start Flask web -------------------------------------------------------
nohup env PYTHONPATH="$PYPATH" WEB_PORT="$WEB_PORT" \
  STATION_A_URL="http://127.0.0.1:${PORT_A}" STATION_B_URL="http://127.0.0.1:${PORT_B}" \
  COLORLAB_SAMPLES_DIR="$ROOT/data/samples" \
  python3 -m colorlab.web_server > "$RES/web.out.log" 2>&1 &
echo $! > "$RES/web.pid"

# --- wait for web ----------------------------------------------------------
echo "[run_local] waiting for Flask at $WEB_URL ..."
for i in $(seq 1 90); do
  if python3 - <<PY 2>/dev/null
import urllib.request,sys
try:
    r=urllib.request.urlopen("$WEB_URL/api/config", timeout=2)
    sys.exit(0 if r.status==200 else 1)
except Exception:
    sys.exit(1)
PY
  then echo "[run_local] web up after ${i}s"; break; fi
  sleep 1
  [ "$i" = "90" ] && { echo "web failed to start; tail of web log:"; tail -50 "$RES/web.out.log"; exit 4; }
done

# --- run acceptance --------------------------------------------------------
set +e
python3 "$ROOT/scripts/acceptance.py" --web "$WEB_URL" --results "$RES" --data "$ROOT/data" "$@"
ACC_RC=$?
set -e

# --- stop stack (trap also runs, but stop now so strace logs flush) -------
cleanup
trap - EXIT
sleep 2

# --- analyze strace ---------------------------------------------------------
set +e
python3 "$ROOT/scripts/analyze_strace.py" --results "$RES"
STRACE_RC=$?
set -e

echo "[run_local] acceptance_rc=$ACC_RC strace_analysis_rc=$STRACE_RC"
if [ "$ACC_RC" -ne 0 ]; then exit "$ACC_RC"; fi
exit "$STRACE_RC"
