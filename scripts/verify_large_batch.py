#!/usr/bin/env python3
"""Verification driver for the 200k-row result-retrieval fix.

Scenario (mirrors the prepress incident report):

  1. The cycled ``data/samples/batch_00.json`` colors are expanded to exactly
     200,000 rows and submitted to ONE resident station through the Flask
     page API (same endpoint the task card uses).
  2. After the batch is done (and before any result fetch), PSS sampling of
     the web service + that station begins; the gate is the peak *increase*
     of their combined PSS through the end of the CSV download (<= 16 MiB).
  3. Any row can be checked by 1-based line number via the new row API,
     including the last row (200000), verified against the independent mmap
     table oracle and the cycled batch_00 input.
  4. A downloader reads half of the streaming CSV and aborts mid-transfer;
     the last row is still queryable and the same station completes another
     attached sample batch (batch_01, 4096 colors).
  5. A slow downloader then receives the FULL original batch CSV; header,
     row order and every value match the original ``r,g,b,c,m,y,k`` dialect.
     HTTP Range pieces concatenate to the identical stream (recovery).
  6. The legacy ``/results`` API keeps its original envelope/format and now
     also streams at scale; all three service PIDs (web + station A/B) stay
     unchanged throughout.

Exit code 0 only if every check and the PSS gate pass.

Usage:
    python3 scripts/verify_large_batch.py --web http://127.0.0.1:8080
"""
from __future__ import annotations

import argparse
import http.client
import json
import mmap
import os
import statistics
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from colorlab.common import cmyk  # noqa: E402

SIZE = 200_000
PSS_GATE_DELTA_KB = 16 * 1024
CSV_HEADER = "r,g,b,c,m,y,k"


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

class Client:
    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")
        u = urlparse(self.base)
        self.host = u.hostname or "127.0.0.1"
        self.port = u.port or (443 if u.scheme == "https" else 80)

    def json_request(self, method: str, path: str, body=None, timeout: float = 120.0):
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                return resp.status, dict(resp.headers), raw
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers or {}), exc.read()

    def json(self, method: str, path: str, body=None, timeout: float = 120.0):
        code, _hdr, raw = self.json_request(method, path, body, timeout)
        try:
            return code, json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return code, {"ok": False, "error": raw[:300].decode("utf-8", "replace")}

    def raw_get(self, path: str, headers: dict | None = None,
                read_chunk: int | None = None, max_bytes: int | None = None,
                slow_sleep: float = 0.0) -> tuple[int, dict, bytes, int]:
        """Streaming GET over http.client.

        Returns (status, headers, body, bytes_read_so_far).  If ``max_bytes``
        is set the body is truncated after that many bytes (simulated abort);
        the connection is then closed by the caller via the returned conn?
        Here we close it immediately after the truncated read.
        """
        conn = http.client.HTTPConnection(self.host, self.port, timeout=300)
        try:
            conn.request("GET", path, headers=headers or {})
            resp = conn.getresponse()
            status = resp.status
            hdrs = {k: v for k, v in resp.getheaders()}
            chunks: list[bytes] = []
            total = 0
            while True:
                if max_bytes is not None and total >= max_bytes:
                    break
                want = read_chunk or 65536
                if max_bytes is not None:
                    want = min(want, max_bytes - total)
                chunk = resp.read(want)
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if slow_sleep:
                    time.sleep(slow_sleep)
            body = b"".join(chunks)
            # Explicitly abort a truncated download (FIN/RST) instead of
            # draining the rest.
            conn.close()
            return status, hdrs, body, total
        except Exception:
            conn.close()
            raise


# ---------------------------------------------------------------------------
# Oracle + PSS sampler
# ---------------------------------------------------------------------------

class Oracle:
    def __init__(self, table_path: Path) -> None:
        self.fd = os.open(str(table_path), os.O_RDONLY)
        self.mm = mmap.mmap(self.fd, 0, access=mmap.ACCESS_READ)

    def expected(self, rgb) -> tuple[int, int, int, int]:
        r, g, b = int(rgb[0]), int(rgb[1]), int(rgb[2])
        off = (((r << 16) | (g << 8) | b) * 4)
        return tuple(self.mm[off:off + 4])  # type: ignore[return-value]

    def close(self) -> None:
        self.mm.close()
        os.close(self.fd)


def proc_pss_kb(pid: int) -> int | None:
    try:
        with open(f"/proc/{pid}/smaps_rollup", "r", encoding="ascii") as f:
            for line in f:
                if line.startswith("Pss:"):
                    return int(line.split()[1])
    except OSError:
        return None
    return None


def proc_cmdline(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().replace(b"\0", b" ").decode("utf-8", "replace")
    except OSError:
        return ""


class PssSampler(threading.Thread):
    def __init__(self, client: Client, pids: dict[str, int], csv_path: Path,
                 target: str = "A") -> None:
        super().__init__(daemon=True, name="large-pss-sampler")
        self.client = client
        self.pids = pids  # {"web": pid, "A": pid, "B": pid}
        self.target = target
        self.csv_path = csv_path
        self.stop_event = threading.Event()
        self.series: list[dict] = []
        self.t0 = time.time()
        self.proc_ok = all(
            isinstance(p, int) and proc_pss_kb(p) is not None
            for p in pids.values()
        )

    def stop(self) -> None:
        self.stop_event.set()
        self.join(timeout=5)
        self.write_csv()

    def write_csv(self) -> None:
        if not self.series:
            return
        keys = sorted({k for r in self.series for k in r})
        import csv as csvmod
        with open(self.csv_path, "w", newline="", encoding="utf-8") as f:
            w = csvmod.DictWriter(f, fieldnames=keys)
            w.writeheader()
            w.writerows(self.series)

    def run(self) -> None:
        while not self.stop_event.is_set():
            now = time.time()
            row: dict = {"epoch": round(now, 3), "rel_s": round(now - self.t0, 3)}
            vals: dict[str, int] = {}
            if self.proc_ok:
                for name, pid in self.pids.items():
                    v = proc_pss_kb(pid)
                    if isinstance(v, int):
                        vals[name] = v
                        row[f"proc_pss_{name}_kb"] = v
            else:
                code, data = self.client.json("GET", "/api/stations", timeout=8)
                if code == 200 and isinstance(data, dict):
                    web = (data.get("web") or {}).get("pss_kb")
                    if isinstance(web, int):
                        vals["web"] = web
                        row["api_pss_web_kb"] = web
                    for k in ("A", "B"):
                        v = ((data.get("stations") or {}).get(k) or {}).get("pss_kb")
                        if isinstance(v, int):
                            vals[k] = v
                            row[f"api_pss_{k}_kb"] = v
            if "web" in vals and self.target in vals:
                row[f"sum_web_{self.target}_kb"] = vals["web"] + vals[self.target]
            if all(k in vals for k in ("web", "A", "B")):
                row["sum_all_kb"] = sum(vals.values())
            self.series.append(row)
            self.stop_event.wait(0.1 if self.proc_ok else 0.2)
        self.write_csv()


# ---------------------------------------------------------------------------
# Verifier
# ---------------------------------------------------------------------------

class Verifier:
    def __init__(self, args) -> None:
        self.args = args
        self.c = Client(args.web)
        self.data_dir = Path(args.data)
        self.samples = self.data_dir / "samples"
        self.report_dir = Path(args.results)
        self.report_dir.mkdir(parents=True, exist_ok=True)
        self.oracle = Oracle(self.data_dir / "color_table.bin")
        self.checks: list[dict] = []
        self.marks: dict[str, float] = {}
        self.report: dict = {
            "started_at": datetime.now(timezone.utc).isoformat(),
            "web": args.web, "target": args.target, "size": args.size, "checks": [],
        }
        self.sampler: PssSampler | None = None
        self.pids_initial: dict[str, int] = {}

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append({"name": name, "ok": bool(ok), "detail": detail})
        print(f"[{'PASS' if ok else 'FAIL'}] {name} {detail}")
        return bool(ok)

    def mark(self, name: str) -> float:
        t = time.time()
        self.marks[name] = t
        return t

    def wait_ready(self) -> dict:
        t0 = time.time()
        last = None
        while time.time() - t0 < 90:
            code, data = self.c.json("GET", "/api/stations", timeout=8)
            if code == 200 and isinstance(data, dict) and data.get("ok"):
                return data
            last = data
            time.sleep(0.5)
        raise RuntimeError(f"stack not ready: {last}")

    def wait_job_done(self, key: str, jid: str, timeout: float = 300) -> dict:
        t0 = time.time()
        snap = None
        while time.time() - t0 < timeout:
            code, snap = self.c.json("GET", f"/api/jobs/{key}/{jid}", timeout=30)
            if code == 200 and isinstance(snap, dict) and snap.get("status") in ("done", "error"):
                return snap
            time.sleep(0.15)
        raise TimeoutError(f"job {key}/{jid} not done: {snap}")

    def row_via_web(self, key: str, jid: str, n: int, path_style: bool = False):
        if path_style:
            path = f"/api/jobs/{key}/{jid}/rows/{n}"
        else:
            path = f"/api/jobs/{key}/{jid}/row?n={n}"
        code, data = self.c.json("GET", path, timeout=30)
        return code, data

    def expected_row(self, rgb):
        return [int(rgb[0]), int(rgb[1]), int(rgb[2]), *self.oracle.expected(rgb)]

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
            if self.sampler:
                self.sampler.stop()
            self.report["checks"] = self.checks
            self.report["marks"] = {k: round(v - (self.sampler.t0 if self.sampler else v), 3)
                                    for k, v in self.marks.items()}
            out = self.report_dir / "large_batch_report.json"
            with open(out, "w", encoding="utf-8") as f:
                json.dump(self.report, f, ensure_ascii=False, indent=2)
            print(f"\nReport: {out}")
        all_ok = all(c["ok"] for c in self.checks) and not self.report.get("fatal")
        print(f"\n=== LARGE-BATCH VERIFY {'PASS' if all_ok else 'FAIL'} "
              f"({sum(c['ok'] for c in self.checks)}/{len(self.checks)} checks) ===")
        return 0 if all_ok else 1

    def _run(self) -> None:
        target = self.args.target
        other = "B" if target == "A" else "A"

        # -- build the cycled 200k batch from the shipped batch_00 ----------
        b0 = json.loads((self.samples / "batch_00.json").read_text(encoding="utf-8"))
        base_colors = b0["colors"]
        self.check("shipped batch_00 has 4096 colors", len(base_colors) == 4096,
                   f"count={len(base_colors)}")
        size = self.args.size
        big = [list(base_colors[i % len(base_colors)]) for i in range(size)]
        # Sanity: cycling is exact and deterministic.
        self.check("cycled batch expands to requested size", len(big) == size,
                   f"size={len(big)}")
        self.report["cycled_batch"] = {
            "source": "data/samples/batch_00.json", "source_count": len(base_colors),
            "target_size": size, "cycle": "colors[i % 4096]",
            "first": big[0], "at_4096": big[4096], "last": big[-1],
        }

        # -- readiness + PIDs + sampler -------------------------------------
        stations = self.wait_ready()
        for k in ("A", "B"):
            self.pids_initial[k] = (stations.get("stations") or {}).get(k, {}).get("pid")
        code, web_info = self.c.json("GET", "/api/process", timeout=8)
        web_pid = web_info.get("pid") if code == 200 else None
        self.pids_initial["web"] = web_pid
        self.check("web + both station PIDs discoverable",
                   all(isinstance(v, int) for v in self.pids_initial.values()),
                   json.dumps(self.pids_initial))
        # Cross-check /proc cmdlines in this same namespace.
        for name, pid in self.pids_initial.items():
            cmd = proc_cmdline(pid) if isinstance(pid, int) else ""
            expect = "colorlab.web_server" if name == "web" else "colorlab.station_server"
            self.check(f"PID {name}={pid} is the expected ColorLab process",
                       expect in cmd, cmd[:120])

        pss_csv = self.report_dir / "large_pss_series.csv"
        self.sampler = PssSampler(self.c, self.pids_initial, pss_csv, target=target)
        self.sampler.start()
        time.sleep(0.8)

        # -- submit the 200k batch to ONE station via the page API ----------
        self.mark("submit")
        code, resp = self.c.json("POST", "/api/batches",
                                 {"targets": [target], "colors": big,
                                  "name": f"large-batch00-cycle-{size}",
                                  "batch_id": "large-batch00"}, timeout=120)
        self.check("200k batch accepted by web for one station",
                   code == 202 and isinstance(resp, dict) and resp.get("ok"),
                   f"http={code} resp={json.dumps(resp, ensure_ascii=False)[:300]}")
        jid = (resp.get("jobs") or {}).get(target, {}).get("payload", {}).get("job_id")
        self.check(f"target station {target} returned a job id", bool(jid), f"jid={jid}")
        self.report["large_job"] = {"target": target, "jid": jid}

        snap = self.wait_job_done(target, jid)
        self.mark("done")
        self.check("large batch computed to done (200000/200000)",
                   snap.get("status") == "done" and snap.get("processed") == size
                   and snap.get("total") == size,
                   f"status={snap.get('status')} processed={snap.get('processed')} "
                   f"total={snap.get('total')} error={snap.get('error')!r}")
        # Let PSS settle at the "done, nothing fetched yet" baseline.
        time.sleep(1.2)
        self.mark("baseline_settled")

        # -- row-by-row verification (incl. last row) ----------------------
        probe_rows = [1, 2, 3, 4096, 4097, 8192, 100_000, 199_999, size]
        row_failures = []
        for n in probe_rows:
            code, data = self.row_via_web(target, jid, n)
            exp = self.expected_row(big[n - 1])
            ok = (code == 200 and isinstance(data, dict) and data.get("ok")
                  and data.get("row_no") == n and data.get("total") == size
                  and data.get("values") == exp)
            if not ok:
                row_failures.append({"n": n, "code": code,
                                      "got": data.get("values") if isinstance(data, dict) else data,
                                      "expected": exp})
        self.check("row-number API returns correct color for probe rows (incl. last)",
                   not row_failures, f"probed={probe_rows} failures={row_failures[:2]}")

        # Path-style alias + the last row through the alias the UI could use.
        code, data = self.row_via_web(target, jid, size, path_style=True)
        self.check("path-style /rows/200000 alias works and is correct",
                    code == 200 and isinstance(data, dict)
                    and data.get("values") == self.expected_row(big[-1]),
                    f"http={code}")
        # Invalid row numbers are rejected, not 500s.
        for bad in (0, size + 1, "abc"):
            code, data = self.c.json("GET",
                                      f"/api/jobs/{target}/{jid}/row?n={bad}", timeout=30)
            self.check(f"invalid row n={bad!r} rejected with 400", code == 400, f"http={code}")

        # -- aborted half-download ------------------------------------------
        csv_path = f"/api/jobs/{target}/{jid}/csv"
        # Bounded header/prefix probe (do not drain the body here).
        status, hdrs, prefix, nread = self.c.raw_get(
            csv_path, headers={"Accept": "text/csv"},
            read_chunk=4096, max_bytes=4096)
        total_len = int(hdrs.get("Content-Length", "0") or 0)
        self.check("CSV endpoint answers 200 + text/csv + original header",
                   status == 200 and "text/csv" in hdrs.get("Content-Type", "")
                   and prefix.startswith(CSV_HEADER.encode())
                   and total_len > size * 10,
                   f"status={status} ctype={hdrs.get('Content-Type')} "
                   f"cl={total_len} prefix={prefix[:40]!r}")
        # Now do the literal "stop halfway" transfer.
        half = max(1, total_len // 2) if total_len else 2_000_000
        status2, hdrs2, half_body, got_half = self.c.raw_get(
            csv_path, headers={"Accept": "text/csv"}, max_bytes=half)
        self.mark("abort_half")
        self.check("halfway download receives about half the bytes then stops",
                   status2 == 200 and got_half == half and len(half_body) >= half,
                   f"requested={half} got={got_half} cl={hdrs2.get('Content-Length')}")
        time.sleep(0.8)  # let the server-side writer notice the closed client

        # Last row still queryable on the web after the abort.
        code, data = self.row_via_web(target, jid, size)
        self.check("after aborted download the LAST row is still web-queryable",
                   code == 200 and isinstance(data, dict)
                   and data.get("values") == self.expected_row(big[-1]),
                   f"http={code} values={data.get('values') if isinstance(data, dict) else data}")

        # Same station finishes another attached sample batch (batch_01).
        b1 = json.loads((self.samples / "batch_01.json").read_text(encoding="utf-8"))
        b1_colors = b1["colors"]
        code, resp = self.c.json("POST", "/api/batches",
                                 {"targets": [target], "colors": b1_colors,
                                  "name": "sample-01-after-abort", "batch_id": "sample-01"},
                                 timeout=60)
        jid1 = (resp.get("jobs") or {}).get(target, {}).get("payload", {}).get("job_id")
        self.check("same station accepts another sample batch after abort",
                   code == 202 and bool(jid1), f"http={code} jid={jid1}")
        snap1 = self.wait_job_done(target, jid1, timeout=180)
        self.check("batch_01 completes on the same station (4096)",
                   snap1.get("status") == "done" and snap1.get("processed") == 4096,
                   f"status={snap1.get('status')} processed={snap1.get('processed')}")
        code, res1 = self.c.json("GET", f"/api/jobs/{target}/{jid1}/results", timeout=120)
        mism1 = 0
        if code == 200 and isinstance(res1, dict) and "rows" in res1:
            for i, row in enumerate(res1["rows"]):
                if [int(x) for x in row[3:]] != list(self.oracle.expected(b1_colors[i])):
                    mism1 += 1
        self.check("batch_01 legacy /results format + all 4096 colors correct",
                   code == 200 and isinstance(res1, dict)
                   and set(res1.keys()) == {"job_id", "name", "total", "status", "rows"}
                   and len(res1.get("rows", [])) == 4096 and mism1 == 0,
                   f"http={code} keys={list(res1.keys()) if isinstance(res1, dict) else None} mism={mism1}")
        # And one row of batch_01 via the new endpoint.
        code, data = self.row_via_web(target, jid1, 4096)
        self.check("batch_01 last row via row API correct",
                   code == 200 and data.get("values") == self.expected_row(b1_colors[-1]),
                   f"http={code}")
        self.c.json("DELETE", f"/api/jobs/{target}/{jid1}", timeout=30)

        # -- slow recovery: full CSV must arrive complete -------------------
        status, hdrs, full_csv, nbytes = self.c.raw_get(
            csv_path, headers={"Accept": "text/csv"},
            read_chunk=8192, slow_sleep=0.01)
        self.mark("download_end")
        time.sleep(1.2)

        self.check("slow recovered download returns 200 CSV",
                   status == 200 and "text/csv" in hdrs.get("Content-Type", ""),
                   f"status={status} bytes={nbytes}")
        self.report["csv"] = {
            "bytes": nbytes, "content_length": int(hdrs.get("Content-Length", "0") or 0),
            "content_disposition": hdrs.get("Content-Disposition", ""),
        }
        # Exact dialect match against an independent reference built with the
        # documented mapping (same bytes the old client produced from rows).
        ref_lines = [CSV_HEADER]
        for rgb in big:
            c, m, y, k = cmyk(*rgb)
            ref_lines.append(f"{rgb[0]},{rgb[1]},{rgb[2]},{c},{m},{y},{k}")
        ref_csv = "\n".join(ref_lines).encode("ascii")
        self.check("full CSV byte-identical to original header/order/values dialect",
                   full_csv == ref_csv,
                   f"got_bytes={len(full_csv)} ref_bytes={len(ref_csv)} "
                   f"first_diff={next((i for i,(a,b) in enumerate(zip(full_csv,ref_csv)) if a!=b), None)}")

        # Parse-based row verification against the mmap oracle (independent).
        text = full_csv.decode("ascii")
        lines = text.split("\n")
        csv_mism = []
        if lines and lines[0] == CSV_HEADER and len(lines) == size + 1:
            for i, line in enumerate(lines[1:]):
                vals = [int(x) for x in line.split(",")]
                exp = self.expected_row(big[i])
                if vals != exp:
                    csv_mism.append(i)
                    if len(csv_mism) >= 3:
                        break
        self.check("full CSV has header + exactly 200000 rows and every value matches table",
                   lines and lines[0] == CSV_HEADER and len(lines) == size + 1 and not csv_mism,
                   f"line_count={len(lines) if lines else 0} mismatches={csv_mism}")

        # -- Range / resume: pieces concatenate to the same stream ----------
        code, h1, part1, n1 = self.c.raw_get(
            csv_path, headers={"Range": "bytes=0-99999"})
        code2, h2, part2, n2 = self.c.raw_get(
            csv_path, headers={"Range": "bytes=100000-"})
        range_ok = (code == 206 and h1.get("Content-Range", "").startswith(f"bytes 0-99999/{len(ref_csv)}")
                    and code2 == 206 and f"bytes 100000-{len(ref_csv)-1}/{len(ref_csv)}" in h2.get("Content-Range", "")
                    and part1 + part2 == ref_csv)
        self.check("HTTP Range resume pieces (0-99999 + 100000-) reassemble full CSV",
                   range_ok, f"codes={code},{code2} cr1={h1.get('Content-Range')} cr2={h2.get('Content-Range')} "
                            f"lens={n1},{n2}")
        # Suffix range for the tail (used by a resuming slow client).
        code3, h3, tail, n3 = self.c.raw_get(csv_path, headers={"Range": "bytes=-256"})
        self.check("suffix Range bytes=-256 returns the CSV tail",
                   code3 == 206 and tail == ref_csv[-256:]
                   and h3.get("Content-Range", "").endswith(f"/{len(ref_csv)}"),
                   f"code={code3} n={n3}")

        # -- legacy results API at scale: format preserved ------------------
        code, res = self.c.json("GET", f"/api/jobs/{target}/{jid}/results", timeout=300)
        format_ok = (code == 200 and isinstance(res, dict)
                     and set(res.keys()) == {"job_id", "name", "total", "status", "rows"}
                     and res.get("job_id") == jid and res.get("total") == size
                     and res.get("status") == "done" and len(res.get("rows", [])) == size)
        self.check("legacy /results keeps original envelope/format at 200k",
                   format_ok, f"http={code} keys={list(res.keys()) if isinstance(res,dict) else None}")
        if format_ok:
            mism = 0
            for i, row in enumerate(res["rows"]):
                if [int(x) for x in row] != self.expected_row(big[i]):
                    mism += 1
                    if mism >= 3:
                        break
            self.check("legacy /results 200k rows all match cycled batch + table",
                       mism == 0, f"mismatches={mism}")

        # -- PIDs unchanged --------------------------------------------------
        stations2 = self.wait_ready()
        code, web_info2 = self.c.json("GET", "/api/process", timeout=8)
        pids_now = {"web": web_info2.get("pid") if code == 200 else None,
                    "A": (stations2.get("stations") or {}).get("A", {}).get("pid"),
                    "B": (stations2.get("stations") or {}).get("B", {}).get("pid")}
        self.check("web + both station PIDs unchanged for the whole scenario",
                   pids_now == self.pids_initial,
                   f"initial={self.pids_initial} now={pids_now}")
        self.report["pids"] = {"initial": self.pids_initial, "final": pids_now}

        # -- PSS gate --------------------------------------------------------
        series = self.sampler.series if self.sampler else []
        sum_field = f"sum_web_{target}_kb"
        t0 = self.marks["done"]
        t1 = self.marks["download_end"] + 1.5
        win = [r for r in series if t0 <= r["epoch"] <= t1 and isinstance(r.get(sum_field), int)]
        base_win = [r[sum_field] for r in series
                    if t0 <= r["epoch"] <= t0 + 1.2 and isinstance(r.get(sum_field), int)]
        peak_kb = max((r[sum_field] for r in win), default=None)
        base_kb = statistics.median(base_win) if base_win else None
        delta_kb = (peak_kb - base_kb) if (peak_kb is not None and base_kb is not None) else None
        pss_info = {
            "source": "proc" if self.sampler and self.sampler.proc_ok else "api",
            "baseline_web_plus_target_kb": base_kb,
            "baseline_mib": round(base_kb / 1024, 2) if base_kb else None,
            "peak_web_plus_target_kb": peak_kb,
            "peak_mib": round(peak_kb / 1024, 2) if peak_kb else None,
            "delta_kb": delta_kb,
            "delta_mib": round(delta_kb / 1024, 2) if delta_kb is not None else None,
            "gate_limit_delta_mib": 16,
            "samples": len(series),
            "csv": str(pss_csv),
        }
        self.report["pss_gate"] = pss_info
        print("\n--- PSS gate (web + station %s) ---" % target)
        print(json.dumps(pss_info, ensure_ascii=False, indent=2))
        self.check("combined web+target PSS peak increase <= 16 MiB",
                   delta_kb is not None and delta_kb <= PSS_GATE_DELTA_KB,
                   f"delta={pss_info['delta_mib']} MiB "
                   f"(base={pss_info['baseline_mib']} peak={pss_info['peak_mib']}; "
                   f"source={pss_info['source']})")

        # Tidy the big job last (all verification is done).
        self.c.json("DELETE", f"/api/jobs/{target}/{jid}", timeout=30)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--web", default=os.environ.get("COLORLAB_WEB", "http://127.0.0.1:8080"))
    ap.add_argument("--data", default=str(ROOT / "data"))
    ap.add_argument("--results", default=str(ROOT / "results"))
    ap.add_argument("--target", choices=["A", "B"], default="A")
    ap.add_argument("--size", type=int, default=SIZE)
    args = ap.parse_args()
    return Verifier(args).run()


if __name__ == "__main__":
    raise SystemExit(main())
