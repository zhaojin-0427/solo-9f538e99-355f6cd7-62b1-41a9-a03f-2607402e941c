#!/usr/bin/env python3
"""Analyze strace logs of the two resident station processes.

Verifies, from the raw syscall trace alone:

* each station opened ``data/color_table.bin`` and read the WHOLE 64 MiB table
  via 64 explicit ``pread64`` calls of 1 MiB at offsets 0..63 MiB per full
  load (the original reading method: startup and the post-release rollback);
* in paged mode the 4096-byte ``pread64`` page reads touched every one of the
  16384 4 KiB pages (independent confirmation of the sample coverage).

strace -f -tt on a busy multi-threaded process occasionally splits a syscall
into an ``<unfinished ...>`` entry line and a ``<... pread64 resumed>``
completion line (keyed by the thread/TID prefix); this parser pairs those.

Usage:
    python3 scripts/analyze_strace.py [--results results]
Writes results/strace_analysis.json and exits non-zero if coverage fails.
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Complete line:  [<tid> <timestamp> ]? pread64(fd, buf..., count, offset) = ret
PREAD_RE = re.compile(
    r"pread64\((\d+),.*,\s*(\d+),\s*(\d+)\)\s*=\s*(\d+)\s*$"
)
READ_RE = re.compile(
    r"(?<!resumed )read\((\d+),.*,\s*(\d+)\)\s*=\s*(\d+)\s*$"
)
OPEN_RE = re.compile(r"openat\([^,]+,\s*\"([^\"]*color_table\.bin)\"[^)]*\)\s*=\s*(-?\d+)")
CLOSE_RE = re.compile(r"close\((\d+)\)\s*=\s*0\s*$")
# Split entry:   <tid> <ts> pread64(fd,  <unfinished ...>
UNFINISHED_PREAD_RE = re.compile(r"pread64\((\d+)\)\s*,\s*<unfinished")
# Split completion: <tid> <ts> <... pread64 resumed>"buf"..., count, offset) = ret
RESUMED_PREAD_RE = re.compile(
    r"<\.\.\.\s*pread64 resumed>.*,\s*(\d+),\s*(\d+)\)\s*=\s*(\d+)\s*$"
)
TID_RE = re.compile(r"^(?:\[pid\s+(\d+)\]|(\d+))(?:\s|$)")

TABLE_SIZE = 1 << 26
PAGE_SIZE = 4096
PAGE_COUNT = TABLE_SIZE // PAGE_SIZE
FULL_CHUNK = 1 << 20


def merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not intervals:
        return []
    intervals.sort()
    merged = [list(intervals[0])]
    for lo, hi in intervals[1:]:
        if lo <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], hi)
        else:
            merged.append([lo, hi])
    return [(a, b) for a, b in merged]


def line_tid(line: str) -> int | None:
    m = TID_RE.match(line)
    if not m:
        return None
    return int(m.group(1) or m.group(2))


def analyze_log(path: Path) -> dict:
    table_fds: set[int] = set()
    pending_pread_fd: dict[int, int] = {}
    full_intervals: list[tuple[int, int]] = []
    full_calls = 0
    page_pages: set[int] = set()
    page_calls = 0
    resumed_calls = 0
    other_table_reads = 0
    opens = []

    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.rstrip("\n")
            tid = line_tid(line)

            m = OPEN_RE.search(line)
            if m:
                fd = int(m.group(2))
                opens.append({"path": m.group(1), "fd": fd, "ok": fd >= 0})
                if fd >= 0:
                    table_fds.add(fd)
                continue

            m = CLOSE_RE.search(line)
            if m and "<... " not in line:
                table_fds.discard(int(m.group(1)))
                continue

            # Split syscall entry -> remember fd for this thread.
            m = UNFINISHED_PREAD_RE.search(line)
            if m and "<unfinished" in line:
                if tid is not None:
                    pending_pread_fd[tid] = int(m.group(1))
                continue

            # Split syscall completion.
            m = RESUMED_PREAD_RE.search(line)
            if m:
                count, offset, ret = (int(x) for x in m.groups())
                resumed_calls += 1
                fd = pending_pread_fd.pop(tid, None) if tid is not None else None
                if ret == count and (fd is None or fd in table_fds):
                    if count == FULL_CHUNK:
                        full_calls += 1
                        full_intervals.append((offset, offset + count))
                    elif count == PAGE_SIZE:
                        page_calls += 1
                        p = offset // PAGE_SIZE
                        if 0 <= p < PAGE_COUNT:
                            page_pages.add(p)
                    else:
                        other_table_reads += 1
                continue

            # Complete pread64 line.
            m = PREAD_RE.search(line)
            if m and "resumed" not in line:
                fd, count, offset, ret = (int(x) for x in m.groups())
                if fd not in table_fds or ret != count:
                    continue
                if count == FULL_CHUNK:
                    full_calls += 1
                    full_intervals.append((offset, offset + count))
                elif count == PAGE_SIZE:
                    page_calls += 1
                    page_pages.add(offset // PAGE_SIZE)
                else:
                    other_table_reads += 1
                continue

            # Complete read() on a table fd (our code uses pread, but record).
            m = READ_RE.search(line)
            if m:
                fd, count, ret = (int(x) for x in m.groups())
                if fd in table_fds and ret == count and count in (FULL_CHUNK, PAGE_SIZE):
                    other_table_reads += 1

    merged = merge_intervals(full_intervals)
    covered_bytes = sum(hi - lo for lo, hi in merged)
    whole_covered = bool(merged) and merged[0][0] == 0 and merged[-1][1] == TABLE_SIZE \
        and covered_bytes >= TABLE_SIZE

    missing_pages = sorted(set(range(PAGE_COUNT)) - page_pages)
    return {
        "log": str(path),
        "size_bytes": path.stat().st_size,
        "table_opens": opens,
        "full_load_pread_calls": full_calls,
        "full_load_chunks_per_burst": TABLE_SIZE // FULL_CHUNK,
        "full_load_merged_intervals": merged,
        "full_table_covered": whole_covered,
        "full_covered_bytes": covered_bytes,
        "paged_page_pread_calls": page_calls,
        "split_resumed_pread_completions": resumed_calls,
        "distinct_pages_touched_by_pread": len(page_pages),
        "page_count": PAGE_COUNT,
        "all_pages_covered_by_pread": len(page_pages) == PAGE_COUNT,
        "missing_pages": missing_pages[:20],
        "other_table_read_calls": other_table_reads,
        "note": ("1 MiB pread64 calls are the original full-table load(s) "
                 "(64 per load: startup + post-release rollback => 128 expected); "
                 "4096-byte calls are the memory-saving page reader"),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--results", default=str(ROOT / "results"))
    args = ap.parse_args()
    res = Path(args.results)
    out: dict = {"table_size": TABLE_SIZE, "page_count": PAGE_COUNT, "stations": {}}
    all_ok = True
    for key, name in (("A", "strace-a.trace.log"), ("B", "strace-b.trace.log")):
        log_path = res / name
        if not log_path.exists():
            print(f"[WARN] {log_path} not found; skipping station {key}")
            out["stations"][key] = {"log": str(log_path), "missing": True}
            all_ok = False
            continue
        info = analyze_log(log_path)
        out["stations"][key] = info
        ok = info["full_table_covered"] and info["all_pages_covered_by_pread"]
        all_ok &= ok
        print(f"--- station {key}: {log_path.name} ({info['size_bytes']/1e6:.1f} MB) ---")
        print(f"  table opens                  : {len(info['table_opens'])} "
              f"{[o['fd'] for o in info['table_opens']]}")
        print(f"  full 1MiB pread calls        : {info['full_load_pread_calls']} "
              f"(64 per whole-table load; 128 expected after startup+rollback)")
        print(f"  whole 64MiB covered by reads : {info['full_table_covered']} "
              f"({info['full_covered_bytes']/1e6:.1f} MiB, merged intervals={len(info['full_load_merged_intervals'])})")
        print(f"  paged 4KiB pread calls       : {info['paged_page_pread_calls']} "
              f"(+{info['split_resumed_pread_completions']} split/resumed lines parsed)")
        print(f"  distinct 4KiB pages touched  : {info['distinct_pages_touched_by_pread']}/{PAGE_COUNT} "
              f"all={info['all_pages_covered_by_pread']}")
        if info["missing_pages"]:
            print(f"  missing pages (first 20)     : {info['missing_pages']}")
        print(f"  VERDICT                      : {'PASS' if ok else 'FAIL'}")
    out["all_ok"] = all_ok
    with open(res / "strace_analysis.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print(f"\nWrote {res / 'strace_analysis.json'}")
    print(f"=== STRACE ANALYSIS {'PASS' if all_ok else 'FAIL'} ===")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
