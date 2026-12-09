#!/usr/bin/env python3
"""Generate the 64 MiB full color table and the 20 sample batches.

Usage::

    PYTHONPATH=src python3 -m colorlab.tablegen [--data-dir DIR] [--force]

The table is written atomically (``color_table.bin.tmp`` -> rename) and is
deterministic: the same RGB always maps to the same CMYK bytes.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path

from .common import (
    DATA_DIR, TABLE_SIZE, PAGE_COUNT, SAMPLE_BATCH_COUNT, SAMPLE_BATCH_SIZE,
    SUSPENDED_BATCH_SIZE, build_sample_batch, build_suspended_batch,
    anchor_color_for_page, cmyk,
)


def build_table_bytes() -> bytearray:
    """Fill the raw 64 MiB table with CMYK entries (one 4-byte slot/RGB)."""
    buf = bytearray(TABLE_SIZE)
    t0 = time.perf_counter()
    for r in range(256):
        for g in range(256):
            row_off = ((r << 16) | (g << 8)) * 4
            for b in range(256):
                c, m, y, k = cmyk(r, g, b)
                p = row_off + b * 4
                buf[p] = c
                buf[p + 1] = m
                buf[p + 2] = y
                buf[p + 3] = k
        if (r & 0x0F) == 0:
            print(f"  table rows r={r:3d}/255  elapsed={time.perf_counter() - t0:6.1f}s",
                  flush=True)
    return buf


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_json(path: Path, payload: object) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
        f.write("\n")
    os.replace(tmp, path)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data-dir", default=str(DATA_DIR))
    ap.add_argument("--force", action="store_true", help="regenerate the table even if present")
    args = ap.parse_args()

    data_dir = Path(args.data_dir)
    samples_dir = data_dir / "samples"
    samples_dir.mkdir(parents=True, exist_ok=True)
    table_path = data_dir / "color_table.bin"
    t_start = time.perf_counter()

    # --- table -------------------------------------------------------------
    if table_path.exists() and table_path.stat().st_size == TABLE_SIZE and not args.force:
        print(f"[table] exists with correct size: {table_path} "
              f"({table_path.stat().st_size} bytes); skipping generation "
              f"(use --force to rebuild)")
    else:
        print(f"[table] generating {TABLE_SIZE / (1 << 20):.0f} MiB -> {table_path}", flush=True)
        buf = build_table_bytes()
        tmp = table_path.with_name("color_table.bin.tmp")
        with open(tmp, "wb") as f:
            f.write(buf)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, table_path)
        print(f"[table] wrote {table_path} in {time.perf_counter() - t_start:.1f}s")

    digest = sha256_file(table_path)
    print(f"[table] sha256={digest}")

    # --- 20 sample batches -------------------------------------------------
    batch_meta = []
    for b in range(SAMPLE_BATCH_COUNT):
        colors = build_sample_batch(b)
        bid = f"sample-{b:02d}"
        rel = f"batch_{b:02d}.json"
        write_json(samples_dir / rel, {
            "batch_id": bid,
            "index": b,
            "count": SAMPLE_BATCH_SIZE,
            "description": f"第 {b + 1}/20 批样例，每批 {SAMPLE_BATCH_SIZE} 色；锚点保证 16384 个 4KiB 页全覆盖",
            "colors": colors,
        })
        anchor_pages = [p for p in range(PAGE_COUNT) if p % SAMPLE_BATCH_COUNT == b]
        batch_meta.append({"batch_id": bid, "file": rel, "count": len(colors),
                           "anchor_pages": len(anchor_pages)})
        print(f"[samples] {rel}: {len(colors)} colors ({len(anchor_pages)} page anchors)")

    # --- suspended original batch -----------------------------------------
    susp = build_suspended_batch()
    write_json(samples_dir / "suspended_batch.json", {
        "batch_id": "suspended-B0",
        "index": -1,
        "count": SUSPENDED_BATCH_SIZE,
        "description": "挂起测试用原批：提交后在 50% 处自动暂停，切换省内存读法后放行",
        "pause_at": 0.5,
        "colors": susp,
    })
    print(f"[samples] suspended_batch.json: {len(susp)} colors")

    # --- coverage plan (one anchor color per 4 KiB page) -------------------
    coverage = [
        {"page": p, "offset_in_page_entry": None,
         "rgb": anchor_color_for_page(p)}
        for p in range(PAGE_COUNT)
    ]
    write_json(samples_dir / "coverage_plan.json", {
        "page_size": 4096,
        "page_count": PAGE_COUNT,
        "table_size": TABLE_SIZE,
        "entries_per_page": 1024,
        "note": "page p covers table bytes [p*4096, (p+1)*4096); each anchor rgb's slot is inside that page",
        "anchors": coverage,
    })

    manifest = {
        "table_file": "color_table.bin",
        "table_size_bytes": TABLE_SIZE,
        "table_size_mib": TABLE_SIZE / (1 << 20),
        "sha256": digest,
        "layout": "raw flat array; index=((r<<16)|(g<<8)|b); entry=4 bytes [C,M,Y,K] 8-bit",
        "mapping": "k=255-max(r,g,b); c=(max-r)*255//max; m=(max-g)*255//max; y=(max-b)*255//max",
        "page_size": 4096,
        "page_count": PAGE_COUNT,
        "sample_batch_count": SAMPLE_BATCH_COUNT,
        "sample_batch_size": SAMPLE_BATCH_SIZE,
        "suspended_batch_size": SUSPENDED_BATCH_SIZE,
        "batches": batch_meta,
        "suspended_batch": {"file": "suspended_batch.json", "count": SUSPENDED_BATCH_SIZE},
        "coverage_plan": "samples/coverage_plan.json",
        "generated_with": "python -m colorlab.tablegen",
    }
    write_json(data_dir / "manifest.json", manifest)
    print(f"[done] manifest -> {data_dir / 'manifest.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
