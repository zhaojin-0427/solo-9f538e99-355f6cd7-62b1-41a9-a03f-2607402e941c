#!/usr/bin/env python3
"""ColorLab resident query station — one long-lived Linux process per path.

A station owns the 64 MiB table and serves JSON over HTTP:

* ``full`` mode  — the original reading method: at startup / mode switch it
                   issues 64 ``pread64`` calls of 1 MiB each and keeps the
                   whole table in a private ``bytearray``.  Lookups then touch
                   no table syscall.
* ``paged`` mode — the memory-saving method: no whole-table buffer; each
                   queried color triggers one ``pread64`` of the 4 KiB page
                   that contains its slot and the 4 CMYK bytes are extracted.

The process (and therefore its PID) is never restarted when the reader mode
changes: ``Engine.set_mode`` atomically swaps the reader object.  Batch jobs
run in their own threads so a paused batch stays blocked while other batches
keep being served.
"""
from __future__ import annotations

import argparse
import gc
import json
import os
import platform
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from .common import (
    TABLE_SIZE, PAGE_SIZE, CHUNK_SIZE, FULL_LOAD_CHUNK, MODES, MODE_LABELS,
    rgb_index,
)

# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


class ReadStats:
    """Thread-safe accumulator of table-read syscalls."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.calls = 0
        self.bytes_read = 0
        self.read_ns = 0

    def add(self, calls: int = 0, nbytes: int = 0, ns: int = 0) -> None:
        with self.lock:
            self.calls += calls
            self.bytes_read += nbytes
            self.read_ns += ns

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "read_calls": self.calls,
                "read_bytes": self.bytes_read,
                "read_mib": round(self.bytes_read / (1 << 20), 3),
                "read_ms": round(self.read_ns / 1e6, 3),
            }


def read_pss_kb() -> int | None:
    """Pss (proportional set size) of this process from smaps_rollup."""
    try:
        with open("/proc/self/smaps_rollup", "r", encoding="ascii") as f:
            for line in f:
                if line.startswith("Pss:"):
                    return int(line.split()[1])
    except OSError:
        pass
    try:
        with open("/proc/self/status", "r", encoding="ascii") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
    except OSError:
        pass
    return None


# ---------------------------------------------------------------------------
# Table readers
# ---------------------------------------------------------------------------


class FullReader:
    """Original method: read the entire 64 MiB table into private RAM."""

    mode = "full"

    def __init__(self, path: str, global_stats: ReadStats) -> None:
        self.path = path
        self.global_stats = global_stats
        self.session = ReadStats()
        self.fd = os.open(path, os.O_RDONLY)
        self.buf = bytearray(TABLE_SIZE)
        self.load_wall_s = 0.0
        self._load()

    def _load(self) -> None:
        t_wall = time.perf_counter()
        off = 0
        while off < TABLE_SIZE:
            n = min(FULL_LOAD_CHUNK, TABLE_SIZE - off)
            t0 = time.perf_counter_ns()
            chunk = os.pread(self.fd, n, off)
            dt = time.perf_counter_ns() - t0
            if len(chunk) != n:
                raise IOError(f"short table read at offset {off}: {len(chunk)}/{n}")
            self.buf[off:off + n] = chunk
            self.session.add(1, n, dt)
            self.global_stats.add(1, n, dt)
            off += n
        self.load_wall_s = time.perf_counter() - t_wall

    def lookup_many(self, colors: list[list[int]]) -> tuple[bytearray, int, int, int]:
        """Return packed CMYK bytes plus (syscall calls, bytes, ns) for lookups."""
        out = bytearray(len(colors) * 4)
        for i, (r, g, b) in enumerate(colors):
            idx = rgb_index(r, g, b)
            p = idx * 4
            out[i * 4:i * 4 + 4] = self.buf[p:p + 4]
        # Memory-resident lookups issue no table read syscalls.
        return out, 0, 0, 0

    def info(self) -> dict[str, Any]:
        s = self.session.snapshot()
        return {
            "mode": self.mode,
            "load_wall_s": round(self.load_wall_s, 4),
            "load_read_calls": s["read_calls"],
            "load_bytes": s["read_bytes"],
            "load_read_ms": s["read_ms"],
            "resident_bytes": TABLE_SIZE,
        }

    def close(self) -> None:
        try:
            os.close(self.fd)
        except OSError:
            pass


class PagedReader:
    """Memory-saving method: one 4 KiB page pread per queried color."""

    mode = "paged"

    def __init__(self, path: str, global_stats: ReadStats) -> None:
        self.path = path
        self.global_stats = global_stats
        self.session = ReadStats()
        self.fd = os.open(path, os.O_RDONLY)
        self.touched_pages: set[int] = set()

    def lookup_many(self, colors: list[list[int]]) -> tuple[bytearray, int, int, int]:
        out = bytearray(len(colors) * 4)
        calls = 0
        nbytes = 0
        ns_total = 0
        for i, (r, g, b) in enumerate(colors):
            idx = rgb_index(r, g, b)
            page = idx // (PAGE_SIZE // 4)          # 1024 entries per 4 KiB page
            in_page = (idx % (PAGE_SIZE // 4)) * 4
            off = page * PAGE_SIZE
            t0 = time.perf_counter_ns()
            page_bytes = os.pread(self.fd, PAGE_SIZE, off)
            dt = time.perf_counter_ns() - t0
            if len(page_bytes) != PAGE_SIZE:
                raise IOError(f"short page read at offset {off}: {len(page_bytes)}/{PAGE_SIZE}")
            out[i * 4:i * 4 + 4] = page_bytes[in_page:in_page + 4]
            calls += 1
            nbytes += PAGE_SIZE
            ns_total += dt
            self.touched_pages.add(page)
            self.session.add(1, PAGE_SIZE, dt)
            self.global_stats.add(1, PAGE_SIZE, dt)
        return out, calls, nbytes, ns_total

    def info(self) -> dict[str, Any]:
        s = self.session.snapshot()
        return {
            "mode": self.mode,
            "lookup_read_calls": s["read_calls"],
            "lookup_read_bytes": s["read_bytes"],
            "lookup_read_ms": s["read_ms"],
            "distinct_pages_touched": len(self.touched_pages),
            "page_count": TABLE_SIZE // PAGE_SIZE,
            "resident_table_bytes": 0,
        }

    def close(self) -> None:
        try:
            os.close(self.fd)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Engine + jobs
# ---------------------------------------------------------------------------


class Engine:
    def __init__(self, table_path: str, initial_mode: str) -> None:
        self.table_path = table_path
        self.global_stats = ReadStats()
        self._lock = threading.Lock()
        self.reader: FullReader | PagedReader = self._make_reader(initial_mode)
        self.mode = initial_mode
        self.pid = os.getpid()
        self.started_at = time.time()

    def _make_reader(self, mode: str) -> FullReader | PagedReader:
        if mode == "full":
            return FullReader(self.table_path, self.global_stats)
        if mode == "paged":
            return PagedReader(self.table_path, self.global_stats)
        raise ValueError(f"unknown mode {mode!r}")

    def set_mode(self, mode: str) -> dict[str, Any]:
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        # Build the new reader FIRST (a full load can take a while) while the
        # old reader keeps serving lookups; swap atomically afterwards so the
        # PID and the serving path never change and queries never fail.
        new_reader = self._make_reader(mode)
        with self._lock:
            old = self.reader
            self.reader = new_reader
            self.mode = mode
            old.close()
        del old
        gc.collect()
        return {
            "mode": mode,
            "label": MODE_LABELS[mode],
            "pid": os.getpid(),
            "reader": new_reader.info(),
            "pss_kb": read_pss_kb(),
            "stats": self.global_stats.snapshot(),
        }

    def lookup_chunk(self, colors: list[list[int]]):
        # Hold the engine lock for the whole chunk lookup: set_mode() swaps the
        # reader and closes the OLD reader's fd inside the same critical
        # section.  Without this, a chunk that grabbed the old PagedReader
        # just before a paged->full switch could issue pread() on a closed fd.
        with self._lock:
            reader = self.reader
            return reader.lookup_many(colors)

    def status(self) -> dict[str, Any]:
        with self._lock:
            mode = self.mode
            reader_info = self.reader.info()
        return {
            "mode": mode,
            "mode_label": MODE_LABELS[mode],
            "pid": os.getpid(),
            "table_path": self.table_path,
            "table_size_bytes": TABLE_SIZE,
            "uptime_s": round(time.time() - self.started_at, 1),
            "pss_kb": read_pss_kb(),
            "stats": self.global_stats.snapshot(),
            "reader": reader_info,
        }


class Job:
    def __init__(self, job_id: str, name: str, colors: list[list[int]],
                 pause_at: float | None) -> None:
        self.id = job_id
        self.name = name or job_id
        self.colors = colors
        self.total = len(colors)
        self.pause_at = pause_at
        self.status = "queued"          # queued|running|paused|done|error
        self.processed = 0
        self.results = bytearray(self.total * 7)   # r,g,b,c,m,y,k per color
        self.resume_event = threading.Event()
        self.resume_event.set()
        self.auto_paused = False
        self.error: str | None = None
        self.created_epoch = time.time()
        self.started_epoch: float | None = None
        self.finished_epoch: float | None = None
        self.read_calls = 0
        self.read_bytes = 0
        self.read_ns = 0
        self.chunks = 0
        self.thread: threading.Thread | None = None

    def snapshot(self) -> dict[str, Any]:
        dur = None
        if self.started_epoch is not None:
            end = self.finished_epoch or time.time()
            dur = round(end - self.started_epoch, 4)
        return {
            "job_id": self.id,
            "name": self.name,
            "status": self.status,
            "total": self.total,
            "processed": self.processed,
            "progress": round(self.processed / self.total, 4) if self.total else 1.0,
            "pause_at": self.pause_at,
            "auto_paused": self.auto_paused,
            "read_calls": self.read_calls,
            "read_bytes": self.read_bytes,
            "read_mib": round(self.read_bytes / (1 << 20), 3),
            "read_ms": round(self.read_ns / 1e6, 3),
            "chunks": self.chunks,
            "duration_s": dur,
            "error": self.error,
            "created_epoch": self.created_epoch,
            "started_epoch": self.started_epoch,
            "finished_epoch": self.finished_epoch,
        }

    def rows(self) -> list[list[int]]:
        return [list(self.results[i * 7:(i + 1) * 7]) for i in range(self.total)]


class JobManager:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.jobs: dict[str, Job] = {}
        self._lock = threading.Lock()
        self._counter = 0

    def submit(self, name: str, colors: list[list[int]],
               pause_at: float | None) -> Job:
        with self._lock:
            self._counter += 1
            jid = f"job-{os.getpid()}-{int(time.time() * 1000)}-{self._counter}"
            job = Job(jid, name, colors, pause_at)
            self.jobs[jid] = job
        job.thread = threading.Thread(target=self._run, args=(job,),
                                      name=f"job-{jid}", daemon=True)
        job.thread.start()
        return job

    def get(self, jid: str) -> Job | None:
        return self.jobs.get(jid)

    def delete(self, jid: str) -> bool:
        with self._lock:
            return self.jobs.pop(jid, None) is not None

    def list_snapshots(self) -> list[dict[str, Any]]:
        return [j.snapshot() for j in sorted(self.jobs.values(),
                                             key=lambda j: j.created_epoch)]

    def pause(self, job: Job) -> None:
        job.resume_event.clear()

    def resume(self, job: Job) -> None:
        job.resume_event.set()
        if job.status == "paused":
            job.status = "running"

    def _run(self, job: Job) -> None:
        job.status = "running"
        job.started_epoch = time.time()
        try:
            for start in range(0, job.total, CHUNK_SIZE):
                # Manual pause gate at chunk boundaries.
                if not job.resume_event.is_set():
                    job.status = "paused"
                    job.resume_event.wait()
                    job.status = "running"
                chunk = job.colors[start:start + CHUNK_SIZE]
                cmyk, calls, nbytes, ns = self.engine.lookup_chunk(chunk)
                for i, (r, g, b) in enumerate(chunk):
                    o = (start + i) * 7
                    job.results[o] = r & 0xFF
                    job.results[o + 1] = g & 0xFF
                    job.results[o + 2] = b & 0xFF
                    job.results[o + 3] = cmyk[i * 4]
                    job.results[o + 4] = cmyk[i * 4 + 1]
                    job.results[o + 5] = cmyk[i * 4 + 2]
                    job.results[o + 6] = cmyk[i * 4 + 3]
                job.processed = min(start + len(chunk), job.total)
                job.chunks += 1
                job.read_calls += calls
                job.read_bytes += nbytes
                job.read_ns += ns

                # Deterministic half-way auto pause (used by the acceptance).
                if (job.pause_at is not None and not job.auto_paused
                        and job.processed >= job.total * job.pause_at):
                    job.auto_paused = True
                    job.status = "paused"
                    job.resume_event.clear()
                    job.resume_event.wait()
                    job.status = "running"
            job.status = "done"
            job.finished_epoch = time.time()
        except Exception as exc:  # noqa: BLE001 - report any failure to the API
            # Set the diagnostic before the status so a concurrent snapshot can
            # never observe status="error" with error=None.
            job.error = f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}"
            job.status = "error"
            job.finished_epoch = time.time()


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------


def make_handler(engine: Engine, manager: JobManager, station_name: str):
    class Handler(BaseHTTPRequestHandler):
        server_version = "ColorLabStation/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:
            print(f"[{station_name}] {self.address_string()} {fmt % args}", flush=True)

        # -- helpers --------------------------------------------------------
        def _send_json(self, code: int, payload: Any) -> None:
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            if length > 64 << 20:
                raise ValueError("request body too large")
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("JSON object required")
            return data

        def _validate_colors(self, colors: Any) -> list[list[int]]:
            if not isinstance(colors, list) or not colors:
                raise ValueError("'colors' must be a non-empty list of [r,g,b]")
            if len(colors) > 200_000:
                raise ValueError("batch too large (max 200000 colors)")
            out: list[list[int]] = []
            for c in colors:
                if not isinstance(c, (list, tuple)) or len(c) != 3:
                    raise ValueError(f"bad color: {c!r}")
                triple = [int(x) for x in c]
                if any(x < 0 or x > 255 for x in triple):
                    raise ValueError(f"RGB components must be 0..255: {c!r}")
                out.append(triple)
            return out

        # -- GET ------------------------------------------------------------
        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path.rstrip("/") or "/"
            try:
                if path == "/health" or path == "/api/stats":
                    st = engine.status()
                    st.update({"ok": True, "service": "colorlab-station",
                               "station": station_name,
                               "platform": platform.platform(),
                               "python": platform.python_version()})
                    self._send_json(200, st)
                    return
                if path == "/api/jobs":
                    self._send_json(200, {"jobs": manager.list_snapshots()})
                    return
                parts = path.split("/")
                # /api/jobs/<jid>[/results]
                if len(parts) >= 4 and parts[1] == "api" and parts[2] == "jobs":
                    jid = parts[3]
                    job = manager.get(jid)
                    if job is None:
                        self._send_json(404, {"ok": False, "error": f"unknown job {jid}"})
                        return
                    if len(parts) == 5 and parts[4] == "results":
                        self._send_json(200, {
                            "job_id": job.id, "name": job.name, "total": job.total,
                            "status": job.status, "rows": job.rows(),
                        })
                        return
                    if len(parts) == 4:
                        self._send_json(200, job.snapshot())
                        return
                self._send_json(404, {"ok": False, "error": f"unknown path {path}"})
            except Exception as exc:  # noqa: BLE001
                self._send_json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

        # -- POST ------------------------------------------------------------
        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path.rstrip("/") or "/"
            try:
                body = self._read_json()
                if path == "/api/mode":
                    mode = str(body.get("mode", ""))
                    info = engine.set_mode(mode)
                    info["ok"] = True
                    info["station"] = station_name
                    self._send_json(200, info)
                    return
                if path == "/api/batches":
                    colors = self._validate_colors(body.get("colors"))
                    pause_at = body.get("pause_at")
                    if pause_at is not None:
                        pause_at = float(pause_at)
                        if not (0.0 < pause_at < 1.0):
                            raise ValueError("pause_at must be in (0,1)")
                    job = manager.submit(str(body.get("name") or body.get("batch_id") or "batch"),
                                         colors, pause_at)
                    self._send_json(202, {"ok": True, "station": station_name,
                                          "job_id": job.id, "total": job.total,
                                          "status": job.status})
                    return
                parts = path.split("/")
                if len(parts) == 5 and parts[1] == "api" and parts[2] == "jobs":
                    jid, action = parts[3], parts[4]
                    job = manager.get(jid)
                    if job is None:
                        self._send_json(404, {"ok": False, "error": f"unknown job {jid}"})
                        return
                    if action == "pause":
                        manager.pause(job)
                        self._send_json(200, {"ok": True, "job_id": jid, "status": job.status})
                        return
                    if action == "resume":
                        manager.resume(job)
                        self._send_json(200, {"ok": True, "job_id": jid, "status": job.status})
                        return
                self._send_json(404, {"ok": False, "error": f"unknown path {path}"})
            except (ValueError, json.JSONDecodeError) as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            except Exception as exc:  # noqa: BLE001
                self._send_json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

        # -- DELETE ----------------------------------------------------------
        def do_DELETE(self) -> None:  # noqa: N802
            path = urlparse(self.path).path.rstrip("/") or "/"
            parts = path.split("/")
            try:
                if len(parts) == 4 and parts[1] == "api" and parts[2] == "jobs":
                    ok = manager.delete(parts[3])
                    self._send_json(200 if ok else 404, {"ok": ok})
                    return
                self._send_json(404, {"ok": False, "error": f"unknown path {path}"})
            except Exception as exc:  # noqa: BLE001
                self._send_json(500, {"ok": False, "error": str(exc)})

    return Handler


def main() -> int:
    ap = argparse.ArgumentParser(description="ColorLab resident query station")
    ap.add_argument("--name", default=os.environ.get("STATION_NAME", "A"))
    ap.add_argument("--table", default=os.environ.get("COLORLAB_TABLE", ""))
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--mode", default=os.environ.get("INITIAL_MODE", "full"),
                    choices=MODES)
    args = ap.parse_args()

    from .common import TABLE_PATH
    table_path = args.table or str(TABLE_PATH)
    if not os.path.exists(table_path):
        print(f"[station {args.name}] FATAL: table not found: {table_path}", flush=True)
        return 2

    engine = Engine(table_path, args.mode)
    manager = JobManager(engine)
    server = ThreadingHTTPServer((args.host, args.port),
                                 make_handler(engine, manager, args.name))
    print(f"[station {args.name}] resident pid={os.getpid()} mode={args.mode} "
          f"table={table_path} size={TABLE_SIZE} listen={args.host}:{args.port} "
          f"pss_kb={read_pss_kb()}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
