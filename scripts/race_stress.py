#!/usr/bin/env python3
"""Race stress for reader-mode switching under concurrent queries.

Repeatedly blasts small batches at both stations while switching the mode
(paged -> full is the direction that used to close the old PagedReader fd
under in-flight lookups).  Every result is checked against the raw table via
mmap.  Exits non-zero on any failed query / mismatch.

Assumes the stack is up at --web (default http://127.0.0.1:8080).
"""
from __future__ import annotations

import argparse
import json
import mmap
import os
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from colorlab.common import splitmix64, CANONICAL_COLORS  # noqa: E402


def request(base, method, path, body=None, timeout=120):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base.rstrip("/") + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, json.loads(raw.decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


class Oracle:
    def __init__(self, path):
        self.fd = os.open(path, os.O_RDONLY)
        self.mm = mmap.mmap(self.fd, 0, access=mmap.ACCESS_READ)

    def check(self, rows):
        bad = 0
        for row in rows:
            r, g, b, c, m, y, k = map(int, row)
            off = (((r << 16) | (g << 8) | b) * 4)
            exp = tuple(self.mm[off:off + 4])
            if (c, m, y, k) != exp:
                bad += 1
        return bad

    def close(self):
        self.mm.close()
        os.close(self.fd)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--web", default="http://127.0.0.1:8080")
    ap.add_argument("--data", default=str(ROOT / "data"))
    ap.add_argument("--iterations", type=int, default=12)
    ap.add_argument("--probes", type=int, default=24)
    ap.add_argument("--colors", type=int, default=32)
    args = ap.parse_args()
    oracle = Oracle(Path(args.data) / "color_table.bin")

    def one(i, it):
        key = "A" if i % 2 == 0 else "B"
        colors = []
        for j in range(args.colors):
            if j < len(CANONICAL_COLORS):
                colors.append(list(CANONICAL_COLORS[j]))
            else:
                h = splitmix64(0x52414345 + it * 100003 + i * 977 + j * 31)
                colors.append([h & 255, (h >> 8) & 255, (h >> 16) & 255])
        try:
            code, resp = request(args.web, "POST", "/api/batches",
                                  {"targets": [key], "colors": colors,
                                   "name": f"race-{it}-{i}"})
            if code != 202 or not resp.get("ok"):
                return {"ok": False, "why": f"submit {code} {resp}"}
            jid = resp["jobs"][key]["payload"]["job_id"]
            snap = None
            for _ in range(400):
                code, snap = request(args.web, "GET", f"/api/jobs/{key}/{jid}")
                if snap.get("status") in ("done", "error"):
                    break
                time.sleep(0.05)
            if not snap or snap.get("status") != "done":
                return {"ok": False, "why": f"job status {snap}"}
            code, res = request(args.web, "GET", f"/api/jobs/{key}/{jid}/results")
            if code != 200:
                return {"ok": False, "why": f"results http {code}"}
            bad = oracle.check(res["rows"])
            request(args.web, "DELETE", f"/api/jobs/{key}/{jid}")
            return {"ok": bad == 0, "why": f"mismatches={bad}", "calls": snap["read_calls"]}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "why": repr(e)}

    total_fail = 0
    for it in range(args.iterations):
        # Ensure the dangerous direction starts from paged.
        request(args.web, "POST", "/api/mode", {"mode": "paged", "targets": ["A", "B"]})
        with ThreadPoolExecutor(max_workers=12) as pool:
            futs = [pool.submit(one, i, it) for i in range(args.probes)]
            time.sleep(0.005)  # let the wave hit the stations first
            t0 = time.time()
            code, mode = request(args.web, "POST", "/api/mode",
                                 {"mode": "full", "targets": ["A", "B"]}, timeout=180)
            switch_ms = (time.time() - t0) * 1000
            results = [f.result() for f in futs]
        ok = sum(1 for r in results if r["ok"])
        fails = [r for r in results if not r["ok"]]
        total_fail += len(fails)
        print(f"iter {it:02d}: switch paged->full http={code} {switch_ms:7.1f}ms "
              f"probes {ok}/{args.probes} ok" + (f" FAILS={fails[:3]}" if fails else ""),
              flush=True)
        # Return to paged for the next iteration (reverse direction under load too).
        with ThreadPoolExecutor(max_workers=12) as pool:
            futs = [pool.submit(one, i, it + 1000) for i in range(8)]
            request(args.web, "POST", "/api/mode", {"mode": "paged", "targets": ["A", "B"]})
            [f.result() for f in futs]

    oracle.close()
    print(f"\nRACE STRESS {'PASS' if total_fail == 0 else 'FAIL'}: {total_fail} probe failures")
    return 0 if total_fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
