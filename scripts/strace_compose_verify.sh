#!/usr/bin/env bash
# Docker Compose-path strace verification (run on a host with a Docker daemon).
#
# Starts the stack with Compose, attaches strace INSIDE each station container
# to the resident PID 1 (the station process; SYS_PTRACE + seccomp=unconfined
# are granted in docker-compose.yml), runs the full acceptance scenario against
# the published Flask port, copies the traces out and runs the same analyzer
# used by the native run.
#
#   bash scripts/strace_compose_verify.sh
#
# Artifacts: results/compose-strace/acceptance_report.json, pss_series.csv,
#            strace-a.trace.log, strace-b.trace.log, strace_analysis.json
set -u
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
RES="$ROOT/results/compose-strace"
mkdir -p "$RES"
WEB="${WEB_URL:-http://127.0.0.1:8080}"
DOCKER="${DOCKER_BIN:-docker}"

if ! "$DOCKER" info >/dev/null 2>&1; then
  echo "ERROR: docker daemon not available ('$DOCKER' info failed)." >&2
  echo "Native equivalent (no daemon needed): bash scripts/run_local.sh" >&2
  exit 3
fi

echo "[compose-strace] building/starting stack..."
"$DOCKER" compose up -d --build

echo "[compose-strace] waiting for web at $WEB ..."
for i in $(seq 1 120); do
  if curl -fsS "$WEB/api/config" >/dev/null 2>&1; then echo "web up after ${i}s"; break; fi
  sleep 1
done

stop_strace_in_container() {
  local svc="$1"
  # Pure /proc + shell builtins (python:slim has no pkill/pgrep). SIGTERM lets
  # strace detach and flush its -o file.
  "$DOCKER" compose exec -T "$svc" sh -c '
    for p in /proc/[0-9]*; do
      if tr "\0" " " < "$p/cmdline" 2>/dev/null | grep -q "strace -f"; then
        kill -TERM "${p#/proc/}" 2>/dev/null || true
      fi
    done' || true
  sleep 2
}

# Attach strace to each station's PID 1, detached inside the container.
for k in a b; do
  svc="station-$k"
  "$DOCKER" compose exec -d "$svc" \
    strace -f -tt -s 16 -e trace=openat,pread64,read,close \
    -o "/tmp/strace-$k.log" -p 1
  echo "[compose-strace] strace attached in $svc"
done
sleep 3

echo "[compose-strace] running acceptance against $WEB ..."
python3 "$ROOT/scripts/acceptance.py" --web "$WEB" --results "$RES" --data "$ROOT/data"
ACC_RC=$?

for k in a b; do
  svc="station-$k"
  stop_strace_in_container "$svc"
  "$DOCKER" compose cp "$svc:/tmp/strace-$k.log" "$RES/strace-$k.trace.log" || true
done

python3 "$ROOT/scripts/analyze_strace.py" --results "$RES"
STRACE_RC=$?

echo "[compose-strace] acceptance_rc=$ACC_RC strace_analysis_rc=$STRACE_RC"
echo "[compose-strace] stack left running; stop with: docker compose down"
if [ "$ACC_RC" -ne 0 ]; then exit "$ACC_RC"; fi
exit "$STRACE_RC"
