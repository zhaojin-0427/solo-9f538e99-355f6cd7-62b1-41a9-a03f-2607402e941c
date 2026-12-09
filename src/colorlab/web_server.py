#!/usr/bin/env python3
"""Flask query page for ColorLab.

The browser talks only to this Flask app (same origin).  It proxies batch
submission / job control / metrics to the two resident station processes
(paths A and B) over the Compose network (or localhost for the native
sandbox run).  The page itself is a single server-rendered shell with a
vanilla-JS dashboard in ``webui/static``.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from flask import Flask, Response, jsonify, render_template, request

from .common import PSS_LIMIT_MIB, REPO_ROOT, SAMPLES_DIR

UI_DIR = Path(__file__).resolve().parent / "webui"

STATIONS: dict[str, dict[str, str]] = {
    "A": {"name": "工位 A（印前工位 1）",
          "url": os.environ.get("STATION_A_URL", "http://127.0.0.1:8011")},
    "B": {"name": "工位 B（印前工位 2）",
          "url": os.environ.get("STATION_B_URL", "http://127.0.0.1:8012")},
}
SAMPLE_DIR = Path(os.environ.get("COLORLAB_SAMPLES_DIR", str(SAMPLES_DIR)))
BID_RE = re.compile(r"^[A-Za-z0-9_\-]+$")

app = Flask(__name__,
            template_folder=str(UI_DIR / "templates"),
            static_folder=str(UI_DIR / "static"),
            static_url_path="/static")


# ---------------------------------------------------------------------------
# Station HTTP client
# ---------------------------------------------------------------------------

def station_call(key: str, method: str, path: str,
                 body: dict[str, Any] | None = None,
                 timeout: float = 60.0) -> tuple[int, Any]:
    """Call a station API; returns (http_status, parsed_json_or_bytes)."""
    if key not in STATIONS:
        return 400, {"ok": False, "error": f"unknown station {key}"}
    url = STATIONS[key]["url"].rstrip("/") + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json", "Accept": "application/json"})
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
            return exc.code, {"ok": False, "error": f"station HTTP {exc.code}: {raw[:200]!r}"}
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return 502, {"ok": False, "error": f"工位 {key} 不可达: {exc}"}


def call_both(method: str, path: str, body: dict[str, Any] | None = None,
              targets: list[str] | None = None, timeout: float = 60.0
              ) -> dict[str, tuple[int, Any]]:
    keys = targets or list(STATIONS.keys())
    with ThreadPoolExecutor(max_workers=len(keys)) as pool:
        futs = {k: pool.submit(station_call, k, method, path, body, timeout) for k in keys}
        return {k: futs[k].result() for k in keys}


# ---------------------------------------------------------------------------
# Pages / static
# ---------------------------------------------------------------------------

@app.get("/")
def index() -> str:
    return render_template("index.html",
                           pss_limit_mib=PSS_LIMIT_MIB,
                           stations=STATIONS)


@app.get("/api/config")
def api_config():
    samples = []
    if SAMPLE_DIR.is_dir():
        for p in sorted(SAMPLE_DIR.glob("batch_*.json")) + [SAMPLE_DIR / "suspended_batch.json"]:
            if not p.is_file():
                continue
            try:
                with open(p, "r", encoding="utf-8") as f:
                    meta = json.load(f)
                samples.append({
                    "id": p.stem,
                    "file": p.name,
                    "batch_id": meta.get("batch_id", p.stem),
                    "count": meta.get("count"),
                    "description": meta.get("description", ""),
                    "pause_at": meta.get("pause_at"),
                })
            except (OSError, json.JSONDecodeError) as exc:
                samples.append({"id": p.stem, "file": p.name, "count": None,
                                "error": str(exc)})
    return jsonify({
        "ok": True,
        "stations": {k: {"name": v["name"]} for k, v in STATIONS.items()},
        "samples": samples,
        "pss_limit_mib": PSS_LIMIT_MIB,
        "data_dir": str(SAMPLE_DIR),
    })


@app.get("/api/samples/<bid>")
def api_sample(bid: str):
    if not BID_RE.match(bid):
        return jsonify({"ok": False, "error": "bad sample id"}), 400
    path = SAMPLE_DIR / f"{bid}.json"
    if not path.is_file():
        return jsonify({"ok": False, "error": f"sample {bid} not found"}), 404
    with open(path, "rb") as f:
        raw = f.read()
    return Response(raw, mimetype="application/json")


# ---------------------------------------------------------------------------
# Station aggregation / control
# ---------------------------------------------------------------------------

@app.get("/api/stations")
def api_stations():
    out: dict[str, Any] = {}
    pss_sum = 0
    pss_available = True
    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = {k: pool.submit(station_call, k, "GET", "/health", timeout=8)
                for k in STATIONS}
        for k, fut in futs.items():
            code, payload = fut.result()
            out[k] = payload if isinstance(payload, dict) else {"ok": False, "raw": str(payload)}
            pss = out[k].get("pss_kb")
            if isinstance(pss, int):
                pss_sum += pss
            else:
                pss_available = False
    return jsonify({
        "ok": all(isinstance(v, dict) and v.get("ok") for v in out.values()),
        "stations": out,
        "aggregated_pss_kb": pss_sum if pss_available else None,
        "aggregated_pss_mib": round(pss_sum / 1024, 2) if pss_available else None,
        "pss_limit_mib": PSS_LIMIT_MIB,
    })


@app.post("/api/mode")
def api_mode():
    body = request.get_json(force=True, silent=True) or {}
    mode = body.get("mode")
    if mode not in ("full", "paged"):
        return jsonify({"ok": False, "error": "mode must be 'full' or 'paged'"}), 400
    targets = body.get("targets") or list(STATIONS.keys())
    if not isinstance(targets, list) or any(t not in STATIONS for t in targets):
        return jsonify({"ok": False, "error": "bad targets"}), 400
    results = call_both("POST", "/api/mode", {"mode": mode}, targets=targets, timeout=120)
    return jsonify({
        "ok": all(code == 200 and isinstance(p, dict) and p.get("ok")
                  for code, p in results.values()),
        "mode": mode,
        "results": {k: {"http": code, "payload": p} for k, (code, p) in results.items()},
    })


@app.post("/api/batches")
def api_submit_batch():
    body = request.get_json(force=True, silent=True) or {}
    colors = body.get("colors")
    if not isinstance(colors, list) or not colors:
        return jsonify({"ok": False, "error": "colors must be a non-empty list"}), 400
    targets = body.get("targets") or list(STATIONS.keys())
    if not isinstance(targets, list) or any(t not in STATIONS for t in targets):
        return jsonify({"ok": False, "error": "bad targets"}), 400
    station_body = {
        "name": body.get("name") or body.get("batch_id") or "web-batch",
        "batch_id": body.get("batch_id"),
        "colors": colors,
    }
    if body.get("pause_at") is not None:
        station_body["pause_at"] = body.get("pause_at")
    results = call_both("POST", "/api/batches", station_body, targets=targets, timeout=60)
    jobs: dict[str, Any] = {}
    ok_all = True
    for k, (code, payload) in results.items():
        jobs[k] = {"http": code, "payload": payload}
        if not (code == 202 and isinstance(payload, dict) and payload.get("ok")):
            ok_all = False
    return jsonify({"ok": ok_all, "jobs": jobs}), (202 if ok_all else 502)


# ---------------------------------------------------------------------------
# Per-job proxy
# ---------------------------------------------------------------------------

def _job_proxy(key: str, jid: str, suffix: str = "", method: str = "GET"):
    if not re.match(r"^[A-Za-z0-9_\-]+$", jid):
        return jsonify({"ok": False, "error": "bad job id"}), 400
    path = f"/api/jobs/{jid}{('/' + suffix) if suffix else ''}"
    code, payload = station_call(key, method, path, timeout=180 if suffix == "results" else 30)
    if isinstance(payload, (dict, list)):
        return jsonify(payload), code
    return Response(payload, status=code, mimetype="application/json")


@app.get("/api/jobs/<key>/<jid>")
def api_job_status(key: str, jid: str):
    return _job_proxy(key, jid)


@app.get("/api/jobs/<key>/<jid>/results")
def api_job_results(key: str, jid: str):
    return _job_proxy(key, jid, "results")


@app.post("/api/jobs/<key>/<jid>/<action>")
def api_job_action(key: str, jid: str, action: str):
    if action not in ("pause", "resume"):
        return jsonify({"ok": False, "error": "bad action"}), 404
    return _job_proxy(key, jid, action, method="POST")


@app.delete("/api/jobs/<key>/<jid>")
def api_job_delete(key: str, jid: str):
    return _job_proxy(key, jid, method="DELETE")


@app.errorhandler(404)
def not_found(_err):
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": "not found"}), 404
    return render_template("index.html", pss_limit_mib=PSS_LIMIT_MIB, stations=STATIONS), 404


def main() -> int:
    port = int(os.environ.get("WEB_PORT", "8080"))
    app.run(host="0.0.0.0", port=port, threaded=True, use_reloader=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
