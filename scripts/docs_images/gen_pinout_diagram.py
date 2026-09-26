#!/usr/bin/env python3
"""Generate docs/tempo_pinout.png: TT physical pins <-> TEMPO pin-space.

Values are taken directly from info.yaml's `pinout:` map and
docs/spec/ARCH.md section 11 / docs/spec/HOST.md (the pin-space numbering
0..23 used throughout ISA.md, e.g. OUTT/INT/PINCFG). This adds the
pin-space grouping (which TT's own auto-generated pin table in the
datasheet does not show) rather than repeating that table.

    .venv/bin/python3 scripts/docs_images/gen_pinout_diagram.py
"""
from __future__ import annotations

import pathlib

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch

OUT = pathlib.Path(__file__).resolve().parents[2] / "docs" / "tempo_pinout.png"

C_HOST = "#a5673b"
C_PIN = "#8a4fae"
C_BIDIR = "#3b6ea5"

# (tt signal, function label, pin-space index, color)
UI_IN = [
    ("ui_in[0]", "HOST_SCK", 16, C_HOST), ("ui_in[1]", "HOST_CS_N", 17, C_HOST),
    ("ui_in[2]", "HOST_MOSI", 18, C_HOST), ("ui_in[3]", "PIN19", 19, C_PIN),
    ("ui_in[4]", "PIN20", 20, C_PIN), ("ui_in[5]", "PIN21", 21, C_PIN),
    ("ui_in[6]", "PIN22", 22, C_PIN), ("ui_in[7]", "PIN23", 23, C_PIN),
]
UO_OUT = [
    ("uo_out[0]", "HOST_MISO", 8, C_HOST), ("uo_out[1]", "IRQ", 9, C_HOST),
    ("uo_out[2]", "PIN10", 10, C_PIN), ("uo_out[3]", "PIN11", 11, C_PIN),
    ("uo_out[4]", "PIN12", 12, C_PIN), ("uo_out[5]", "PIN13", 13, C_PIN),
    ("uo_out[6]", "PIN14", 14, C_PIN), ("uo_out[7]", "PIN15", 15, C_PIN),
]
UIO = [(f"uio[{i}]", f"PIN{i}", i, C_BIDIR) for i in range(8)]


def row(ax, y, cells, row_label, title):
    n = len(cells)
    w = 1.0
    x0 = 0.0
    ax.text(-1.55, y + 0.5, row_label, ha="left", va="center", fontsize=10.5, fontweight="bold")
    for i, (sig, fn, ps, color) in enumerate(cells):
        x = x0 + i * w
        b = FancyBboxPatch((x, y), w * 0.94, 1.0, boxstyle="round,pad=0.015,rounding_size=0.05",
                            linewidth=1.4, edgecolor=color, facecolor=color + "22")
        ax.add_patch(b)
        ax.text(x + w * 0.47, y + 0.68, sig, ha="center", va="center", fontsize=8.2, fontweight="bold")
        ax.text(x + w * 0.47, y + 0.40, fn, ha="center", va="center", fontsize=8.0)
        ax.text(x + w * 0.47, y + 0.14, f"pin-space {ps}", ha="center", va="center",
                fontsize=6.9, color="#444444", style="italic")
    ax.text(-1.55, y - 0.22, title, ha="left", va="top", fontsize=7.6, color="#555555")


def main() -> None:
    fig, ax = plt.subplots(figsize=(11.5, 5.1))
    ax.set_xlim(-1.7, 8.1)
    ax.set_ylim(-0.75, 4.7)
    ax.axis("off")
    fig.patch.set_facecolor("white")

    ax.text(3.2, 4.45, "TEMPO pinout: TT pads -> pin-space 0..23 (ISA.md OUTT/INT/PINCFG address these)",
             fontsize=11.3, fontweight="bold", ha="center")

    row(ax, 3.05, UI_IN, "ui_in[7:0]\n(input)", "3 dedicated host SPI pins + 5 user inputs (pin-space 19..23)")
    row(ax, 1.65, UO_OUT, "uo_out[7:0]\n(output)", "host MISO + IRQ + 6 user outputs (pin-space 10..15)")
    row(ax, 0.25, UIO, "uio[7:0]\n(bidir)", "8 user bidirectional pins (pin-space 0..7); direction/open-drain per-pin via PINCFG")

    # Kept well clear of the UIO row's own caption text above (row() prints
    # that at y - 0.22, va="top"), so the two never overlap.
    legend_items = [(C_HOST, "host SPI / IRQ"), (C_PIN, "user pin (uni-directional)"), (C_BIDIR, "user pin (bidirectional, PINCFG)")]
    for i, (c, name) in enumerate(legend_items):
        lx = -1.55 + i * 3.2
        ax.add_patch(FancyBboxPatch((lx, -0.65), 0.22, 0.16, boxstyle="round,pad=0.01",
                                     linewidth=1.1, edgecolor=c, facecolor=c + "22"))
        ax.text(lx + 0.32, -0.57, name, fontsize=7.6, va="center")

    plt.tight_layout()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(OUT, dpi=160, facecolor="white")
    print(f"wrote {OUT} ({OUT.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
