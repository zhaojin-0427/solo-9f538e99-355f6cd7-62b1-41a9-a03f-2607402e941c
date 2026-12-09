#!/usr/bin/env python3
"""ColorLab end-to-end acceptance / measurement driver.

Drives the Flask query page's HTTP API exactly as a browser would:

  1. wait for the two resident stations (paths A/B) via Flask;
  2. submit the 8192-color 'original batch' to both paths with 50% auto-pause;
  3. while it is paused, switch both paths full -> paged (memory-saving),
     with a concurrent probe wave proving queries still succeed;
  4. each path completes all 20 attached sample batches (4096 colors each;
     union covers every 4 KiB table page), every result checked byte-by-byte
     against the raw table via an independent mmap oracle;
  5. release the suspended batch; its tail is looked up through the paged
     reader and all 8192 results are checked;
  6. switch both paths back to the original full reader (rollback) with a
     concurrent probe wave; assert PIDs never changed;
  7. sample combined PSS of the two station processes (host /proc when the
     script runs on the same PID namespace, else the stations' self-reported
     smaps_rollup via Flask) and enforce the 112 MiB gate on the paged round.

Outputs: results/acceptance_report.json, results/pss_series.csv
Exit code 0 only if every check passes.

Usage:
    python3 scripts/acceptance.py [--web http://127.0.0.1:8080]
"""
from __future__ import annotations

import argparse
import csv
import json
import mmap
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from colorlab.common import PAGE_COUNT, SAMPLE_BATCH_COUNT, splitmix64, CANONICAL_COLORS  # noqa: E402

PSS_LIMIT_KB = 112 * 1024


# ---------------------------------------------------------------------------
# HTTP client (stdlib only)
# ---------------------------------------------------------------------------

class WebClient:
    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")

    def request(self, method: str, path: str, body=None, timeout: float = 180.0):
        url = self.base + path
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                ctype = resp.headers.get("Content-Type", "")
                if "json" in ctype or raw[:1] in (b"{", b"["):
                    return resp.status, json.loads(raw.decode("utf-8"))
                return resp.status, raw
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                return exc.code, json.loads(raw.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return exc.code, {"ok": False, "error": raw.decode("utf-8", "replace")[:500]}
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return 0, {"ok": False, "error": f"request failed: {exc}"}


# ---------------------------------------------------------------------------
# Independent table oracle
# ---------------------------------------------------------------------------

class TableOracle:
    """Reads expected CMYK straight from the 64 MiB table (mmap, read-only)."""

    def __init__(self, path: Path) -> None:
        self.fd = os.open(str(path), os.O_RDONLY)
        self.mm = mmap.mmap(self.fd, 0, access=mmap.ACCESS_READ)

    def expected(self, r: int, g: int, b: int) -> tuple[int, int, int, int]:
        off = (((r << 16) | (g << 8) | b) * 4)
        return tuple(self.mm[off:off + 4])  # type: ignore[return-value]

    def check_rows(self, rows, limit: int = 10):
        mismatches = []
        for row in rows:
            r, g, b, c, m, y, k = [int(x) for x in row]
            exp = self.expected(r, g, b)
            got = (c, m, y, k)
            if got != exp:
                mismatches.append({"rgb": [r, g, b], "got": list(got),
                                   "expected": list(exp)})
                if len(mismatches) >= limit:
                    break
        return mismatches

    def close(self) -> None:
        self.mm.close()
        os.close(self.fd)


# ---------------------------------------------------------------------------
# PSS sampler
# ---------------------------------------------------------------------------

class PssSampler(threading.Thread):
    def __init__(self, web: WebClient, csv_path: Path) -> None:
        super().__init__(daemon=True, name="pss-sampler")
        self.web = web
        self.csv_path = csv_path
        self.stop_event = threading.Event()
        self.rows: list[dict] = []
        self.t0 = time.time()

    def stop(self) -> None:
        self.stop_event.set()
        self.join(timeout=5)
        self.write_csv()

    def write_csv(self) -> None:
        if not self.rows:
            return
        keys = sorted({k for r in self.rows for k in r.keys()})
        with open(self.csv_path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=keys)
            w.writeheader()
            w.writerows(self.rows)

    def run(self) -> None:
        while not self.stop_event.is_set():
            epoch = time.time()
            row: dict = {"epoch": round(epoch, 3), "rel_s": round(epoch - self.t0, 3)}
            code, data = self.web.request("GET", "/api/stations", timeout=8)
            if code == 200 and isinstance(data, dict):
                for key in ("A", "B"):
                    h = (data.get("stations") or {}).get(key) or {}
                    pss = h.get("pss_kb")
                    pid = h.get("pid")
                    row[f"api_pss_{key}_kb"] = pss
                    row[f"pid_{key}"] = pid
                    if isinstance(pid, int) and proc_cmdline_is_station(pid):
                        row[f"proc_pss_{key}_kb"] = read_proc_pss(pid)
                api_vals = [row.get(f"api_pss_{k}_kb") for k in ("A", "B")]
                proc_vals = [row.get(f"proc_pss_{k}_kb") for k in ("A", "B")]
                if all(isinstance(v, int) for v in api_vals):
                    row["api_sum_kb"] = sum(api_vals)
                if all(isinstance(v, int) for v in proc_vals):
                    row["proc_sum_kb"] = sum(proc_vals)
            self.rows.append(row)
            self.stop_event.wait(0.2)
        self.write_csv()


def read_proc_pss(pid: int):
    try:
        with open(f"/proc/{pid}/smaps_rollup", "r", encoding="ascii") as f:
            for line in f:
                if line.startswith("Pss:"):
                    return int(line.split()[1])
    except OSError:
        return None
    return None


def proc_cmdline_is_station(pid: int) -> bool:
    """True only if the host PID really is a station process.

    In Docker each station is PID 1 inside its own PID namespace; the API
    reports that in-namespace PID, so reading /proc/<pid> on the host would
    otherwise resolve to the host's PID 1 (or another process).  The cmdline
    check makes the host-/proc cross-check safe in both topologies; the
    gate then falls back to the stations' self-reported smaps_rollup PSS.
    """
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            cmd = f.read().replace(b"\0", b" ").decode("utf-8", "replace")
        return "colorlab.station_server" in cmd
    except OSError:
        return False


def peak(rows: list[dict], t0: float, t1: float, field: str):
    vals = [r[field] for r in rows
            if t0 <= r["epoch"] <= t1 and isinstance(r.get(field), int)]
    return max(vals) if vals else None


# ---------------------------------------------------------------------------
# Scenario helpers
# ---------------------------------------------------------------------------

class Acceptance:
    def __init__(self, args) -> None:
        self.args = args
        self.web = WebClient(args.web)
        self.results_dir = Path(args.results)
        self.data_dir = Path(args.data)
        self.samples_dir = self.data_dir / "samples"
        self.results_dir.mkdir(parents=True, exist_ok=True)
        self.report: dict = {"started_at": datetime.now(timezone.utc).isoformat(),
                             "web": args.web, "checks": [], "marks": {}}
        self.marks: dict[str, float] = {}
        self.oracle = TableOracle(self.data_dir / "color_table.bin")
        self.sampler = PssSampler(self.web, self.results_dir / "pss_series.csv")
        self.pids_initial: dict[str, int] = {}

    def mark(self, name: str) -> float:
        t = time.time()
        self.marks[name] = t
        self.report["marks"][name] = round(t - self.sampler.t0, 3)
        return t

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.report["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
        print(f"[{'PASS' if ok else 'FAIL'}] {name} {detail}")
        return bool(ok)

    # -- api wrappers -------------------------------------------------------
    def wait_stations(self, timeout: float = 90) -> dict:
        t0 = time.time()
        last = None
        while time.time() - t0 < timeout:
            code, data = self.web.request("GET", "/api/stations", timeout=8)
            last = data
            if code == 200 and isinstance(data, dict) and data.get("ok"):
                return data["stations"]
            time.sleep(0.5)
        raise RuntimeError(f"stations not ready within {timeout}s: {last}")

    def submit(self, colors, targets, name, pause_at=None):
        body = {"targets": targets, "colors": colors, "name": name, "batch_id": name}
        if pause_at is not None:
            body["pause_at"] = pause_at
        code, data = self.web.request("POST", "/api/batches", body, timeout=60)
        if code != 202 or not isinstance(data, dict) or not data.get("ok"):
            raise RuntimeError(f"submit failed code={code} data={json.dumps(data)[:500]}")
        return {k: data["jobs"][k]["payload"]["job_id"] for k in targets}

    def job_snapshot(self, key, jid):
        code, snap = self.web.request("GET", f"/api/jobs/{key}/{jid}", timeout=30)
        if code != 200:
            raise RuntimeError(f"job status {key}/{jid} code={code}: {snap}")
        return snap

    def wait_status(self, key, jid, statuses, timeout=300, interval=0.15):
        if isinstance(statuses, str):
            statuses = (statuses,)
        t0 = time.time()
        snap = None
        while time.time() - t0 < timeout:
            snap = self.job_snapshot(key, jid)
            if snap.get("status") in statuses:
                return snap
            time.sleep(interval)
        raise TimeoutError(f"job {key}/{jid} did not reach {statuses} within {timeout}s; last={snap}")

    def verify_job_results(self, key, jid):
        code, res = self.web.request("GET", f"/api/jobs/{key}/{jid}/results", timeout=180)
        if code != 200 or not isinstance(res, dict) or "rows" not in res:
            raise RuntimeError(f"results fetch {key}/{jid} code={code}: {res}")
        mism = self.oracle.check_rows(res["rows"])
        return len(res["rows"]), mism

    def delete_job(self, key, jid):
        self.web.request("DELETE", f"/api/jobs/{key}/{jid}", timeout=30)

    # -- probe wave (concurrent legitimate small queries) ------------------
    def probe_wave(self, n=16, colors_per=16, label="probe"):
        def one(i):
            key = "A" if i % 2 == 0 else "B"
            colors = []
            for j in range(colors_per):
                if j < len(CANONICAL_COLORS):
                    colors.append(list(CANONICAL_COLORS[j]))
                else:
                    h = splitmix64(0x70726F62 + i * 100003 + j * 97 + 1)
                    colors.append([h & 255, (h >> 8) & 255, (h >> 16) & 255])
            try:
                ids = self.submit(colors, [key], f"{label}-{i:02d}")
                jid = ids[key]
                snap = self.wait_status(key, jid, ("done", "error"), timeout=120)
                if snap["status"] != "done":
                    return {"i": i, "key": key, "ok": False,
                            "reason": f"status={snap.get('status')} "
                                      f"processed={snap.get('processed')} "
                                      f"error={snap.get('error')!r}"}
                total, mism = self.verify_job_results(key, jid)
                self.delete_job(key, jid)
                return {"i": i, "key": key, "ok": not mism, "colors": total,
                        "mismatches": len(mism), "read_calls": snap["read_calls"],
                        "read_ms": snap["read_ms"]}
            except Exception as exc:  # noqa: BLE001
                return {"i": i, "key": key, "ok": False, "reason": repr(exc)}

        with ThreadPoolExecutor(max_workers=8) as pool:
            details = list(pool.map(one, range(n)))
        ok = sum(1 for d in details if d["ok"])
        return {"n": n, "ok": ok, "failed": n - ok, "details": details}

    def run_probe_wave_in_thread(self, **kw):
        box = {}
        def worker():
            box["wave"] = self.probe_wave(**kw)
        t = threading.Thread(target=worker, daemon=True)
        t.start()
        return t, box

    # -- main scenario ------------------------------------------------------
    def run(self) -> int:
        try:
            self._run()
        except Exception as exc:  # noqa: BLE001
            import traceback
            self.report["fatal"] = f"{type(exc).__name__}: {exc}"
            self.report["traceback"] = traceback.format_exc()
            print(f"[FATAL] {self.report['fatal']}")
            traceback.print_exc()
            self.check("scenario completed without fatal error", False, self.report["fatal"])
        finally:
            self.sampler.stop()
            self.report["finished_at"] = datetime.now(timezone.utc).isoformat()
            self.report["pss_series_csv"] = str(self.results_dir / "pss_series.csv")
            out = self.results_dir / "acceptance_report.json"
            with open(out, "w", encoding="utf-8") as f:
                json.dump(self.report, f, ensure_ascii=False, indent=2)
            print(f"\nReport written: {out}")
        all_ok = all(c["ok"] for c in self.report["checks"]) and not self.report.get("fatal")
        print(f"\n=== ACCEPTANCE {'PASS' if all_ok else 'FAIL'} "
              f"({sum(c['ok'] for c in self.report['checks'])}/{len(self.report['checks'])} checks) ===")
        return 0 if all_ok else 1

    def _run(self) -> None:
        # 0. table + samples sanity ------------------------------------------
        table = self.data_dir / "color_table.bin"
        self.check("64 MiB table present", table.exists() and table.stat().st_size == 1 << 26,
                   f"size={table.stat().st_size if table.exists() else 'missing'}")
        manifest_path = self.data_dir / "manifest.json"
        if manifest_path.exists():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.report["table_sha256"] = manifest.get("sha256")

        batches = []
        coverage_pages: set[int] = set()
        for b in range(20):
            p = self.samples_dir / f"batch_{b:02d}.json"
            data = json.loads(p.read_text(encoding="utf-8"))
            colors = data["colors"]
            batches.append(colors)
            self.check(f"sample batch {b:02d} has 4096 colors", len(colors) == 4096,
                       f"count={len(colors)}")
            for rgb in colors:
                idx = ((rgb[0] << 16) | (rgb[1] << 8) | rgb[2])
                coverage_pages.add(idx // 1024)
        self.check("20 batches cover all 16384 4KiB table pages",
                   len(coverage_pages) == PAGE_COUNT,
                   f"covered={len(coverage_pages)}/{PAGE_COUNT}")
        self.report["coverage"] = {"pages_total": PAGE_COUNT,
                                 "covered_pages": len(coverage_pages)}

        susp = json.loads((self.samples_dir / "suspended_batch.json").read_text(encoding="utf-8"))
        susp_colors = susp["colors"]
        self.check("suspended batch has 8192 colors and pause_at=0.5",
                   len(susp_colors) == 8192 and susp.get("pause_at") == 0.5,
                   f"count={len(susp_colors)} pause_at={susp.get('pause_at')}")

        # 1. wait for stations ----------------------------------------------
        self.sampler.start()
        stations = self.wait_stations()
        for key in ("A", "B"):
            h = stations[key]
            self.pids_initial[key] = h.get("pid")
            self.report.setdefault("initial_stations", {})[key] = {
                "pid": h.get("pid"), "mode": h.get("mode"),
                "pss_kb": h.get("pss_kb"), "reader": h.get("reader")}
        self.check("both stations resident in full mode at start",
                   all(stations[k].get("mode") == "full" for k in ("A", "B")),
                   f"modes={ {k: stations[k].get('mode') for k in ('A','B')} }")
        self.mark("scenario_start")
        time.sleep(1.0)  # capture a steady full-mode PSS baseline

        # 2. submit the suspended original batch to both paths ---------------
        self.mark("b0_submit")
        b0_ids = self.submit(susp_colors, ["A", "B"], "原批-B0-挂起", pause_at=0.5)
        self.report["suspended_batch"] = {"size": len(susp_colors), "jobs": b0_ids}
        paused_snaps = {}
        for key in ("A", "B"):
            snap = self.wait_status(key, b0_ids[key], "paused", timeout=60)
            paused_snaps[key] = snap
            self.check(f"path {key} B0 paused at half (4096/8192)",
                       snap["status"] == "paused" and snap["processed"] == 4096
                       and snap["auto_paused"],
                       f"status={snap['status']} processed={snap['processed']} auto={snap['auto_paused']}")
        time.sleep(1.5)
        for key in ("A", "B"):
            s1 = self.job_snapshot(key, b0_ids[key])
            time.sleep(0.8)
            s2 = self.job_snapshot(key, b0_ids[key])
            self.check(f"path {key} B0 stays suspended at halfway",
                       s1["processed"] == s2["processed"] == 4096,
                       f"processed {s1['processed']} -> {s2['processed']}")
        self.mark("b0_paused")

        # 3. switch to paged WHILE suspended, under concurrent probes --------
        wave_t, wave_box = self.run_probe_wave_in_thread(n=12, colors_per=16, label="switch-paged-probe")
        self.mark("switch_paged_start")
        t0 = time.time()
        code, mode_resp = self.web.request("POST", "/api/mode",
                                           {"mode": "paged", "targets": ["A", "B"]}, timeout=120)
        switch_paged_ms = (time.time() - t0) * 1000
        self.mark("switch_paged_done")
        wave_t.join(timeout=180)
        wave_paged = wave_box.get("wave")
        self.report["switch_paged"] = {"http": code, "ms": round(switch_paged_ms, 1),
                                       "response": mode_resp, "probe_wave": wave_paged}
        self.check("paged switch API ok on both paths",
                   code == 200 and isinstance(mode_resp, dict) and mode_resp.get("ok"),
                   f"http={code}")
        stations = self.wait_stations()
        pids_after_paged = {k: stations[k].get("pid") for k in ("A", "B")}
        self.check("PIDs unchanged after paged switch (two resident processes)",
                   pids_after_paged == self.pids_initial,
                   f"before={self.pids_initial} after={pids_after_paged}")
        self.check("both paths now report paged mode",
                   all(stations[k].get("mode") == "paged" for k in ("A", "B")),
                   f"modes={ {k: stations[k].get('mode') for k in ('A','B')} }")
        if wave_paged:
            self.check("concurrent probes during suspended switch all succeed & match table",
                       wave_paged["ok"] == wave_paged["n"],
                       f"{wave_paged['ok']}/{wave_paged['n']} ok; failures="
                       f"{[d for d in wave_paged['details'] if not d['ok']][:3]}")

        # 4. 20 sample batches x 2 paths ------------------------------------
        self.mark("samples_start")
        run_records = []
        for b, colors in enumerate(batches):
            name = f"sample-{b:02d}"
            ids = self.submit(colors, ["A", "B"], name)
            for key in ("A", "B"):
                jid = ids[key]
                t0 = time.time()
                snap = self.wait_status(key, jid, ("done", "error"), timeout=300)
                wall = time.time() - t0
                if snap["status"] != "done":
                    self.check(f"{name} path {key} done", False, snap.get("error", ""))
                    continue
                total, mism = self.verify_job_results(key, jid)
                self.delete_job(key, jid)
                rec = {"batch": name, "path": key, "colors": total,
                       "job_wall_s": round(wall, 3),
                       "job_duration_s": snap.get("duration_s"),
                       "read_calls": snap["read_calls"],
                       "read_bytes": snap["read_bytes"],
                       "read_ms": snap["read_ms"],
                       "chunks": snap["chunks"],
                       "mismatches": len(mism)}
                run_records.append(rec)
                self.check(f"{name} path {key}: 4096 colors match table",
                           total == 4096 and not mism,
                           f"calls={snap['read_calls']} read_ms={snap['read_ms']} mism={len(mism)}"
                           + (f" first={mism[0]}" if mism else ""))
        self.mark("samples_done")
        self.report["sample_runs"] = run_records
        total_calls = sum(r["read_calls"] for r in run_records)
        total_read_ms = sum(r["read_ms"] for r in run_records)
        self.report["sample_totals"] = {
            "runs": len(run_records),
            "colors_per_path": SAMPLE_BATCH_COUNT * 4096,
            "read_calls_total": total_calls,
            "read_ms_total": round(total_read_ms, 1),
            "read_bytes_total": sum(r["read_bytes"] for r in run_records),
        }
        self.check("40 sample runs recorded (20 batches x 2 paths)", len(run_records) == 40,
                  f"runs={len(run_records)}")
        # In paged mode every color produces one 4KiB page pread.
        self.check("paged read-call count equals queried colors (81920 per path)",
                   all(sum(r["read_calls"] for r in run_records if r["path"] == k)
                       == 20 * 4096 for k in ("A", "B")),
                   f"calls_A={sum(r['read_calls'] for r in run_records if r['path']=='A')} "
                   f"calls_B={sum(r['read_calls'] for r in run_records if r['path']=='B')}")

        # 5. release the suspended original batch ----------------------------
        self.mark("release_start")
        for key in ("A", "B"):
            code, _ = self.web.request("POST", f"/api/jobs/{key}/{b0_ids[key]}/resume", timeout=30)
            self.check(f"resume request accepted for B0 path {key}", code == 200, f"http={code}")
        release_records = {}
        for key in ("A", "B"):
            snap = self.wait_status(key, b0_ids[key], ("done", "error"), timeout=300)
            if snap["status"] != "done":
                self.check(f"B0 path {key} completes after release", False, snap.get("error", ""))
                continue
            total, mism = self.verify_job_results(key, b0_ids[key])
            release_records[key] = {"processed": snap["processed"], "total": snap["total"],
                                    "read_calls": snap["read_calls"], "read_ms": snap["read_ms"],
                                    "mismatches": len(mism)}
            self.check(f"B0 path {key} all 8192 colors match table after release",
                       total == 8192 and not mism and snap["processed"] == 8192,
                       f"processed={snap['processed']} calls={snap['read_calls']} "
                       f"read_ms={snap['read_ms']} mism={len(mism)}"
                       + (f" first={mism[0]}" if mism else ""))
            self.delete_job(key, b0_ids[key])
        self.report["release"] = release_records
        self.mark("release_done")
        time.sleep(2.0)  # let PSS sampler settle after job teardown

        # 6. rollback to original full reader AFTER release ------------------
        wave_t2, wave_box2 = self.run_probe_wave_in_thread(n=24, colors_per=16,
                                                           label="rollback-full-probe")
        self.mark("rollback_start")
        t0 = time.time()
        code2, mode_resp2 = self.web.request("POST", "/api/mode",
                                             {"mode": "full", "targets": ["A", "B"]}, timeout=180)
        rollback_ms = (time.time() - t0) * 1000
        self.mark("rollback_done")
        wave_t2.join(timeout=240)
        wave_full = wave_box2.get("wave")
        self.report["rollback_full"] = {"http": code2, "ms": round(rollback_ms, 1),
                                        "response": mode_resp2, "probe_wave": wave_full}
        self.check("rollback to full reader ok on both paths",
                   code2 == 200 and isinstance(mode_resp2, dict) and mode_resp2.get("ok"),
                   f"http={code2}")
        stations = self.wait_stations()
        pids_after_full = {k: stations[k].get("pid") for k in ("A", "B")}
        self.check("PIDs unchanged after rollback (same two resident processes)",
                   pids_after_full == self.pids_initial == pids_after_paged,
                   f"initial={self.pids_initial} paged={pids_after_paged} full={pids_after_full}")
        self.check("both paths back in full mode and re-read whole table (64 x 1MiB calls)",
                   all(stations[k].get("mode") == "full"
                       and (stations[k].get("reader") or {}).get("load_read_calls") == 64
                       and (stations[k].get("reader") or {}).get("load_bytes") == 1 << 26
                       for k in ("A", "B")),
                   json.dumps({k: stations[k].get("reader") for k in ("A", "B")}, ensure_ascii=False)[:400])
        if wave_full:
            self.check("concurrent probes during rollback all succeed & match table",
                       wave_full["ok"] == wave_full["n"],
                       f"{wave_full['ok']}/{wave_full['n']} ok; failures="
                       f"{[d for d in wave_full['details'] if not d['ok']][:3]}")

        # 7. final legitimate interactive-style query through the page API ---
        final_colors = [list(c) for c in CANONICAL_COLORS] + [
            [12, 34, 56], [200, 100, 50], [99, 99, 99], [255, 128, 0]]
        final_ids = self.submit(final_colors, ["A", "B"], "final-legitimate-query")
        for key in ("A", "B"):
            snap = self.wait_status(key, final_ids[key], ("done", "error"), timeout=120)
            total, mism = self.verify_job_results(key, final_ids[key])
            self.check(f"final legitimate query path {key} succeeds and matches",
                       snap["status"] == "done" and total == len(final_colors) and not mism,
                       f"status={snap['status']} total={total} mism={len(mism)}")
            self.delete_job(key, final_ids[key])
        self.mark("scenario_end")

        # 8. PSS gate evaluation --------------------------------------------
        rows = self.sampler.rows
        src = "proc" if any(isinstance(r.get("proc_sum_kb"), int) for r in rows) else "api"
        field = "proc_sum_kb" if src == "proc" else "api_sum_kb"
        gate_peak = peak(rows, self.marks["switch_paged_start"],
                         self.marks["release_done"] + 2.0, field)
        base_peak = peak(rows, self.marks["scenario_start"],
                         self.marks["switch_paged_start"], field)
        roll_peak = peak(rows, self.marks["rollback_start"],
                          self.marks["rollback_done"] + 3.0, field)
        pss_info = {
            "source": field,
            "limit_kb": PSS_LIMIT_KB,
            "limit_mib": 112,
            "paged_round_peak_kb": gate_peak,
            "paged_round_peak_mib": round(gate_peak / 1024, 2) if gate_peak else None,
            "full_baseline_peak_kb": base_peak,
            "full_baseline_peak_mib": round(base_peak / 1024, 2) if base_peak else None,
            "rollback_full_peak_kb": roll_peak,
            "rollback_full_peak_mib": round(roll_peak / 1024, 2) if roll_peak else None,
            "samples": len(rows),
            "csv": str(self.results_dir / "pss_series.csv"),
        }
        self.report["pss"] = pss_info
        self.check("PSS peak of two service processes during paged round <= 112 MiB",
                   gate_peak is not None and gate_peak <= PSS_LIMIT_KB,
                   f"peak={pss_info['paged_round_peak_mib']} MiB (source={field}, "
                   f"limit=112 MiB; full-mode baseline peak={pss_info['full_baseline_peak_mib']} MiB)")
        print("\n--- PSS summary ---")
        print(json.dumps(pss_info, ensure_ascii=False, indent=2))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--web", default=os.environ.get("COLORLAB_WEB", "http://127.0.0.1:8080"))
    ap.add_argument("--results", default=str(ROOT / "results"))
    ap.add_argument("--data", default=str(ROOT / "data"))
    args = ap.parse_args()
    return Acceptance(args).run()


if __name__ == "__main__":
    raise SystemExit(main())
