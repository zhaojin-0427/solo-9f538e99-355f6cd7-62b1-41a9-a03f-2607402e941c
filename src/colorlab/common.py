"""Shared constants and the on-disk full color table layout.

The attached "全色表" is a raw 64 MiB file::

    offset(r, g, b) = ((r << 16) | (g << 8) | b) * 4

Each 4-byte entry stores ``[C, M, Y, K]`` as 8-bit values produced by a
deterministic RGB->CMYK conversion.  There is no header and no index: every
one of the 2^24 RGB colors has exactly one 4-byte slot, so the file is
exactly 2^26 = 64 MiB and contains 64 MiB / 4 KiB = 16384 pages.

The "original reading method" (``full``) reads the whole file into a private
bytearray in each resident station process -> two stations hold two 64 MiB
copies (~128 MiB table footprint).  The memory-saving method (``paged``)
issues one ``pread64`` of a 4 KiB page per queried color and keeps only a
transient page buffer.
"""
from __future__ import annotations

import os
from pathlib import Path

# --- table geometry -------------------------------------------------------
TABLE_SIZE = 1 << 26          # 64 MiB
RGB_COUNT = 1 << 24           # 16,777,216 RGB colors
ENTRY_SIZE = 4                # C, M, Y, K
PAGE_SIZE = 4096
ENTRIES_PER_PAGE = PAGE_SIZE // ENTRY_SIZE          # 1024 entries/page
PAGE_COUNT = TABLE_SIZE // PAGE_SIZE                # 16384 pages

# --- workload geometry ----------------------------------------------------
SAMPLE_BATCH_COUNT = 20
SAMPLE_BATCH_SIZE = 4096
SUSPENDED_BATCH_SIZE = 8192
CHUNK_SIZE = 256              # job worker checkpoint / pause granularity
FULL_LOAD_CHUNK = 1 << 20     # 1 MiB read calls when loading the whole table

MODES = ("full", "paged")
MODE_LABELS = {
    "full": "原读法（整表驻留内存）",
    "paged": "省内存读法（4 KiB 分页 pread）",
}

# PSS gate for the paged continuous-query round (two station processes).
PSS_LIMIT_MIB = 112
MIB = 1024 * 1024

# --- paths ----------------------------------------------------------------
REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = Path(os.environ.get("COLORLAB_DATA_DIR", str(REPO_ROOT / "data")))
TABLE_PATH = DATA_DIR / "color_table.bin"
SAMPLES_DIR = DATA_DIR / "samples"


# --- color math (must match tablegen exactly) ------------------------------
def rgb_index(r: int, g: int, b: int) -> int:
    """Flat index of an RGB color in the table (0 .. 2^24-1)."""
    return ((r & 0xFF) << 16) | ((g & 0xFF) << 8) | (b & 0xFF)


def cmyk(r: int, g: int, b: int) -> tuple[int, int, int, int]:
    """Deterministic 8-bit RGB->CMYK conversion used to build the table.

    ``k = 255 - max(r,g,b)``; the CMY deficits are scaled by the max channel
    so the result is a standard under-color-removal style conversion.
    """
    r &= 0xFF
    g &= 0xFF
    b &= 0xFF
    mx = max(r, g, b)
    if mx == 0:
        return (0, 0, 0, 255)
    k = 255 - mx
    c = (mx - r) * 255 // mx
    m = (mx - g) * 255 // mx
    y = (mx - b) * 255 // mx
    return (c, m, y, k)


def splitmix64(x: int) -> int:
    """Deterministic 64-bit mixer for reproducible sample generation."""
    mask = (1 << 64) - 1
    x = (x + 0x9E3779B97F4A7C15) & mask
    x = ((x ^ (x >> 30)) * 0xBF58476D1CE4E5B9) & mask
    x = ((x ^ (x >> 27)) * 0x94D049BB133111EB) & mask
    return x ^ (x >> 31)


def index_to_rgb(idx: int) -> tuple[int, int, int]:
    return ((idx >> 16) & 0xFF, (idx >> 8) & 0xFF, idx & 0xFF)


def page_of_index(idx: int) -> int:
    return idx // ENTRIES_PER_PAGE


def anchor_color_for_page(page: int) -> list[int]:
    """One deterministic color whose table slot lives in ``page``."""
    offset_in_page = splitmix64(page * 0x9E3779B1 + 0xA5A5) % ENTRIES_PER_PAGE
    idx = page * ENTRIES_PER_PAGE + offset_in_page
    return list(index_to_rgb(idx))


CANONICAL_COLORS: list[list[int]] = [
    [255, 255, 255],  # white
    [0, 0, 0],        # black
    [255, 0, 0],      # red
    [0, 255, 0],      # green
    [0, 0, 255],      # blue
    [0, 255, 255],    # cyan
    [255, 0, 255],    # magenta
    [255, 255, 0],    # yellow
]


def build_sample_batch(batch_index: int) -> list[list[int]]:
    """Build one 4096-color sample batch.

    Anchors guarantee that across the 20 batches every one of the 16384
    4 KiB table pages is queried at least once: page ``p`` is assigned to
    batch ``p % 20`` via ``anchor_color_for_page(p)``.  Remaining slots are
    filled with deterministic pseudo-random RGB colors.
    """
    anchors = [
        anchor_color_for_page(p)
        for p in range(PAGE_COUNT)
        if p % SAMPLE_BATCH_COUNT == batch_index
    ]
    colors: list[list[int]] = [list(c) for c in anchors]
    fill_needed = SAMPLE_BATCH_SIZE - len(colors)
    for j in range(fill_needed):
        h = splitmix64(0xC0100000 + batch_index * 1_000_003 + j * 7919 + 17)
        colors.append(list(index_to_rgb(h & (RGB_COUNT - 1))))
    if batch_index == 0:
        # Replace the first filler slots (never anchor slots) with canonicals.
        for k, canon in enumerate(CANONICAL_COLORS):
            colors[len(anchors) + k] = list(canon)
    assert len(colors) == SAMPLE_BATCH_SIZE
    return colors


def build_suspended_batch() -> list[list[int]]:
    """The special 'original batch' that is paused halfway."""
    colors: list[list[int]] = [list(c) for c in CANONICAL_COLORS]
    for i in range(SUSPENDED_BATCH_SIZE - len(colors)):
        h = splitmix64(0x515E0000 + i * 1_047_293 + 0xB0B)
        colors.append(list(index_to_rgb(h & (RGB_COUNT - 1))))
    assert len(colors) == SUSPENDED_BATCH_SIZE
    return colors


def all_sample_pages_covered(batches: list[list[list[int]]]) -> set[int]:
    pages: set[int] = set()
    for colors in batches:
        for rgb in colors:
            pages.add(page_of_index(rgb_index(*rgb)))
    return pages
