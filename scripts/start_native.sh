#!/usr/bin/env bash
# Bring up the ColorLab stack natively (same code/topology/startup args as
# docker-compose.yml) WITHOUT strace, for the large-batch result-retrieval
# verification (scripts/verify_large_batch.py).
#
#   browser/verifier -> Flask web 127.0.0.1:8080
#                        ├─ station A 127.0.0.1:8011
#                        └─ station B 127.0.0.1:8012
#
# The script starts the three resident processes and waits on them; stop with
# `pkill -f colorlab.station_server; pkill -f colorlab.web_server` (or kill
# this task).  Environment overrides: WEB_PORT / PORT_A / PORT_B.
set -u
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

WEB_PORT="${WEB_PORT:-8080}"
PORT_A="${PORT_A:-8011}"
PORT_B="${PORT_B:-8012}"
RES="$ROOT/results/native-large"
mkdir -p "$RES"

PYPATH="$ROOT/src"
if [ -d "$ROOT/.localpylibs" ]; then PYPATH="$PYPATH:$ROOT/.localpylibs"; fi
export PYTHONPATH="$PYPATH"
export PYTHONUNBUFFERED=1

pkill -f 'colorlab.station_server' 2>/dev/null || true
pkill -f 'colorlab.web_server' 2>/dev/null || true
sleep 1

if [ ! -s "$ROOT/data/color_table.bin" ] || [ "$(stat -c%s "$ROOT/data/color_table.bin" 2>/dev/null || echo 0)" != "67108864" ]; then
  echo "[start-native] generating data..."
  python3 -m colorlab.tablegen
fi

echo "[start-native] station A on $PORT_A (pid log $RES/station-a.out.log)"
nohup python3 -m colorlab.station_server \
  --name A --table "$ROOT/data/color_table.bin" --host 127.0.0.1 --port "$PORT_A" --mode full \
  > "$RES/station-a.out.log" 2>&1 &
echo $! > "$RES/station-a.pid"

echo "[start-native] station B on $PORT_B"
nohup python3 -m colorlab.station_server \
  --name B --table "$ROOT/data/color_table.bin" --host 127.0.0.1 --port "$PORT_B" --mode full \
  > "$RES/station-b.out.log" 2>&1 &
echo $! > "$RES/station-b.pid"

echo "[start-native] web on $WEB_PORT"
nohup env WEB_PORT="$WEB_PORT" \
  STATION_A_URL="http://127.0.0.1:${PORT_A}" STATION_B_URL="http://127.0.0.1:${PORT_B}" \
  COLORLAB_SAMPLES_DIR="$ROOT/data/samples" \
  python3 -m colorlab.web_server > "$RES/web.out.log" 2>&1 &
echo $! > "$RES/web.pid"

for i in $(seq 1 90); do
  if python3 - <<PY 2>/dev/null
import urllib.request,sys
try:
    r=urllib.request.urlopen("http://127.0.0.1:${WEB_PORT}/api/config", timeout=2)
    sys.exit(0 if r.status==200 else 1)
except Exception:
    sys.exit(1)
PY
  then echo "[start-native] web up after ${i}s"; break; fi
  sleep 1
  [ "$i" = "90" ] && { echo "web failed; tail:"; tail -50 "$RES/web.out.log"; exit 4; }
done

echo "[start-native] stack ready. PIDs: web=$(cat "$RES/web.pid") A=$(cat "$RES/station-a.pid") B=$(cat "$RES/station-b.pid")"
wait
