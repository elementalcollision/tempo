#!/usr/bin/env python3
"""Generate docs/tempo_gds.png: a <512 kB PNG of the v0.3-signoff GDS layout,
downscaled from the `gds_render` artifact of the tagged CI run that built
it (docs/STATUS.md: tag v0.3-signoff, run 35644092696).

This does not regenerate the render itself (that is LibreLane's GDS-to-PNG
step in CI, not something to reproduce locally) -- it only resizes/
recompresses an already-downloaded copy so it fits the datasheet's image
budget. Re-fetch the source first if it is not on disk:

    gh -R elementalcollision/tempo run download 35644092696 -n gds_render -D <dir>

then:

    .venv/bin/python3 scripts/docs_images/gen_gds_image.py <dir>/gds_render.png

Requires Pillow (in the repo .venv).
"""
from __future__ import annotations

import pathlib
import sys

from PIL import Image

ROOT = pathlib.Path(__file__).resolve().parents[2]
OUT = ROOT / "docs" / "tempo_gds.png"
# Well under the datasheet's 512 kB/image cap, leaving headroom under the
# 1 MB *total* cap for the other docs/info.md images (see docs/info.md's
# header comment).
BUDGET_BYTES = 400 * 1024


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(f"usage: {sys.argv[0]} <path to downloaded gds_render.png>")
    src = pathlib.Path(sys.argv[1])
    im = Image.open(src)
    print(f"source: {src} {im.size} mode={im.mode}")

    # Binary-search the output width (aspect-preserving) for the largest
    # size that still fits the datasheet's per-image budget, re-quantizing
    # each candidate to a bounded palette (the render is flat layer colors,
    # so this is lossless-looking) and saving with PNG optimize=True.
    w0, h0 = im.size
    lo, hi = 400, w0
    best = None
    rgb = im.convert("RGB")
    while lo <= hi:
        mid = (lo + hi) // 2
        h = round(h0 * mid / w0)
        cand = rgb.resize((mid, h), Image.LANCZOS)
        q = cand.quantize(colors=64, method=Image.MEDIANCUT)
        buf_path = OUT.with_suffix(".tmp.png")
        q.save(buf_path, format="PNG", optimize=True)
        size = buf_path.stat().st_size
        if size <= BUDGET_BYTES:
            best = (mid, h, size, buf_path.read_bytes())
            lo = mid + 1
        else:
            hi = mid - 1
        buf_path.unlink()

    if best is None:
        sys.exit("could not fit even the smallest candidate width under the size budget")

    mid, h, size, data = best
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_bytes(data)
    print(f"wrote {OUT}: {mid}x{h}, {size} bytes ({size/1024:.1f} KiB)")


if __name__ == "__main__":
    main()
