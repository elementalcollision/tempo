#!/usr/bin/env python3
"""Generate docs/tempo_block_diagram.png: TEMPO's top-level block diagram.

Every block and connection here is drawn straight from docs/spec/ARCH.md
(section 1, "Block diagram and file map", and section 5, "Unit request bus
and response mux") and docs/spec/ISA.md / docs/spec/HOST.md -- no invented
blocks. Re-run after an ARCH.md change that adds/removes/renames a block:

    .venv/bin/python3 scripts/docs_images/gen_block_diagram.py

Requires matplotlib (available in the repo .venv).
"""
from __future__ import annotations

import pathlib

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch, FancyArrowPatch
from matplotlib.path import Path

OUT = pathlib.Path(__file__).resolve().parents[2] / "docs" / "tempo_block_diagram.png"

# Colors: one muted accent per functional group, all colorblind-legible on
# a white background; black text throughout for print/dark-mode-agnostic
# legibility.
C_CORE = "#3b6ea5"     # core / compute
C_TIME = "#2f8f6f"     # time-domain units (TIME, serializers)
C_HOST = "#a5673b"     # host-facing (SPI, FIFOs, IRQ)
C_MEM = "#6b6b6b"      # memory
C_PIN = "#8a4fae"      # pins / pads
EDGE = "#222222"
BG = "#ffffff"

FIG_W, FIG_H = 13.5, 8.6


def box(ax, x, y, w, h, text, color, fontsize=10.2, lw=1.6, text_color="#111111"):
    b = FancyBboxPatch(
        (x, y), w, h,
        boxstyle="round,pad=0.02,rounding_size=0.08",
        linewidth=lw, edgecolor=color, facecolor=color + "22",
    )
    ax.add_patch(b)
    ax.text(x + w / 2, y + h / 2, text, ha="center", va="center",
             fontsize=fontsize, color=text_color, linespacing=1.35,
             wrap=True)
    return (x, y, w, h)


def arrow(ax, b1, b2, side1, side2, label=None, color=EDGE, style="-|>",
          lw=1.3, both=False, label_dx=0.0, label_dy=0.12, fontsize=8.3,
          connectionstyle="arc3,rad=0.0", t1=0.5, t2=0.5, waypoints=None):
    def pt(b, side, t):
        # t in [0, 1] picks where along that edge to anchor (0.5 = center).
        # Distinct t values let two arrows share one box edge without
        # converging on the exact same point, which is what keeps two
        # curves sharing an edge from crossing each other.
        x, y, w, h = b
        return {
            "top": (x + w * t, y + h),
            "bottom": (x + w * t, y),
            "left": (x, y + h * t),
            "right": (x + w, y + h * t),
        }[side]

    p1, p2 = pt(b1, side1, t1), pt(b2, side2, t2)
    arrowstyle = "<|-|>" if both else style
    if waypoints:
        # An explicit elbow route through one or more intermediate points,
        # instead of the usual single arc3 curve. Used where no single
        # (t1, t2, rad) choice can route around a box AND another arrow's
        # curve at once -- e.g. "mem master" has to clear both the
        # core<->tio unit-bus line and the SYS-ops line, which together
        # block every direct arc through this corner. The route below
        # rides just below core's own bottom edge past both obstacles
        # before turning down into tempo_arb; verified with a standalone
        # segment-intersection check against both curves' actual sampled
        # paths, not just eyeballed.
        verts = [p1] + list(waypoints) + [p2]
        codes = [Path.MOVETO] + [Path.LINETO] * (len(verts) - 1)
        a = FancyArrowPatch(path=Path(verts, codes), arrowstyle=arrowstyle,
                             color=color, linewidth=lw, mutation_scale=11,
                             shrinkA=2, shrinkB=2)
    else:
        a = FancyArrowPatch(p1, p2, arrowstyle=arrowstyle, color=color,
                             linewidth=lw, mutation_scale=11,
                             connectionstyle=connectionstyle, shrinkA=2, shrinkB=2)
    ax.add_patch(a)
    if label:
        if waypoints:
            # Label at the polyline's own arc-length midpoint, the elbow
            # equivalent of the arc3 curve-midpoint placement below.
            verts = [p1] + list(waypoints) + [p2]
            seglens = [
                ((verts[i + 1][0] - verts[i][0]) ** 2
                 + (verts[i + 1][1] - verts[i][1]) ** 2) ** 0.5
                for i in range(len(verts) - 1)
            ]
            half = sum(seglens) / 2.0
            acc = 0.0
            mx, my = verts[-1]
            for i, seglen in enumerate(seglens):
                if acc + seglen >= half or i == len(seglens) - 1:
                    frac = (half - acc) / seglen if seglen else 0.0
                    x1, y1 = verts[i]
                    x2, y2 = verts[i + 1]
                    mx, my = x1 + frac * (x2 - x1), y1 + frac * (y2 - y1)
                    break
                acc += seglen
            mx, my = mx + label_dx, my + label_dy
        else:
            # Anchor the label on the curve itself (arc3's own quadratic-Bezier
            # midpoint at t=0.5), not on the straight p1-p2 midpoint -- for any
            # arrow with rad != 0 those two points can differ by a lot, which is
            # how "unit bus: SER ops" ended up floating away from its own arrow.
            # For a straight connection (rad=0) this is identical to the old
            # straight-line midpoint, so unlabelled/straight arrows are unaffected.
            rad = 0.0
            if connectionstyle.startswith("arc3"):
                try:
                    rad = float(connectionstyle.split("rad=", 1)[1])
                except (IndexError, ValueError):
                    rad = 0.0
            x1, y1 = p1
            x2, y2 = p2
            xm, ym = (x1 + x2) / 2.0, (y1 + y2) / 2.0
            dx, dy = x2 - x1, y2 - y1
            # matplotlib's own ConnectionStyle.Arc3.connect() control point
            # (verified against its actual output, not re-derived by hand --
            # an earlier, sign-flipped version of this formula is exactly what
            # left "unit bus: SER ops" floating off its curve in the first
            # place).
            cx, cy = xm + rad * dy, ym - rad * dx
            mx = 0.25 * x1 + 0.5 * cx + 0.25 * x2 + label_dx
            my = 0.25 * y1 + 0.5 * cy + 0.25 * y2 + label_dy
        ax.text(mx, my, label, ha="center", va="center", fontsize=fontsize,
                color=color, style="italic",
                bbox=dict(boxstyle="round,pad=0.12", fc="white", ec="none", alpha=0.85))


def main():
    fig, ax = plt.subplots(figsize=(FIG_W, FIG_H))
    ax.set_xlim(0, 13.5)
    ax.set_ylim(0, 8.6)
    ax.axis("off")
    ax.set_facecolor(BG)
    fig.patch.set_facecolor(BG)

    ax.text(6.75, 8.3, "TEMPO -- protocol emulator (tt_um_elementalcollision_tempo)",
             ha="center", va="center", fontsize=14, fontweight="bold")
    ax.text(6.75, 7.95,
            "IHP sg13cmos5l, 6x4 tiles, 50 MHz -- one instruction/thread every 2 clocks",
            ha="center", va="center", fontsize=9.5, color="#444444")

    # --- Host side (left column) -----------------------------------
    host = box(ax, 0.3, 5.7, 3.1, 1.55,
               "tempo_host\nSPI slave + CSR map\n(HOST.md: WRITE/READ_MEM,\nWRITE/READ_CSR, PUSH/POP)",
               C_HOST)
    spi_pin = box(ax, 0.3, 7.55, 3.1, 0.6,
                  "Host SPI port: SCK / CS_n / MOSI / MISO",
                  C_PIN, fontsize=9.5)
    arrow(ax, spi_pin, host, "bottom", "top", both=True)

    sys_blk = box(ax, 0.3, 3.55, 3.1, 1.55,
                  "tempo_sys\nH2C / C2H FIFOs (4x32b each)\ninter-thread signals, host flags\nPUSH/POP/SIGSET/WAITSIG/IRQ",
                  C_HOST)
    arrow(ax, host, sys_blk, "bottom", "top", "FIFO push/pop\nflags, IRQ_MASK", both=True)

    irq_pin = box(ax, 0.3, 2.65, 1.45, 0.55, "IRQ pin\n(uo_out[1])", C_PIN, fontsize=8.8)
    arrow(ax, sys_blk, irq_pin, "bottom", "top", "irq")

    # --- Core (center) ------------------------------------------------
    core = box(ax, 4.05, 5.55, 3.35, 1.9,
               "tempo_core\n2 hardware threads (barrel core)\nALU, register files,\nunit request bus (u_*)",
               C_CORE, fontsize=10.6)
    # host and sys_blk both land on core's left edge; anchor them at
    # different heights (t2), in the same top-to-bottom order as their own
    # (higher host, lower sys_blk) source boxes, so the two curves stay
    # nested instead of crossing into an X.
    arrow(ax, host, core, "right", "left", "CSR read/write\n(CTRL, PCn, STATUS,\nHALTCODE, T*_R*)",
          both=True, connectionstyle="arc3,rad=0.15", t2=0.88, label_dy=0.05)
    # A short hop through the small sys_blk/core gap (sys_blk's top-right
    # corner to core's bottom-left corner) rather than sys_blk's right edge
    # to core's left edge, so the curve stays short and does not run
    # parallel to (and cross) the host-to-arb "mem master" arrow below.
    # The label is pulled left (label_dx) off the near-vertical
    # core<->tio unit-bus line that runs through this same narrow gap.
    arrow(ax, sys_blk, core, "top", "bottom", "unit bus:\nSYS ops", both=True,
          connectionstyle="arc3,rad=0.15", t1=0.92, t2=0.12,
          label_dx=-0.55, label_dy=0.1)

    # --- Memory (center-right, below core; left corridor kept clear for
    # the core<->tio unit-bus arrow) -------------------------------------
    arb = box(ax, 5.05, 3.85, 1.35, 1.15, "tempo_arb\ncore vs. host\n(16-cyc steal)", C_MEM, fontsize=8.8)
    mem = box(ax, 6.55, 3.85, 1.55, 1.15, "tempo_mem\n4 KB SRAM\n(1024 x 32,\nIHP macro)", C_MEM, fontsize=8.6)
    arrow(ax, core, arb, "bottom", "top", connectionstyle="arc3,rad=0.05")
    # host's bottom-right corner, riding just below core's own bottom edge
    # (an elbow route, not a single arc -- see arrow()'s waypoints comment)
    # past both the SYS-ops line and the core<->tio unit-bus line before
    # turning down into tempo_arb. A single arc3 curve here can dodge
    # either one of those two obstacles but not both at once. A constant
    # MEM_MASTER_CLEARANCE below core's own y (never greater, so the route
    # can't dip inside the box) keeps this line visibly separate from
    # core's border instead of running along it; x=4.05->4.60 clears the
    # core<->tio line's own x-range (max ~4.12) before SYS-ops's line even
    # reaches this height (its own anchor is at x=4.452, y=core's bottom)
    # -- verified with a standalone segment-intersection check against
    # both curves' sampled paths.
    MEM_MASTER_CLEARANCE = 0.09
    mem_master_y = core[1] - MEM_MASTER_CLEARANCE
    arrow(ax, host, arb, "right", "left", "mem master\n(WRITE/READ_MEM)",
          both=True, t1=0.0,
          waypoints=[(core[0], mem_master_y), (core[0] + 0.55, mem_master_y)],
          label_dx=0.55, label_dy=-0.3, fontsize=7.8)
    arrow(ax, arb, mem, "right", "left", both=True)

    # --- CRC (right of core) -------------------------------------------
    crc = box(ax, 8.85, 5.85, 2.6, 1.3,
              "tempo_crc_block\n1 programmable CRC engine\nper thread, up to 32 bits,\n8 bits/step (CRCCFG/POLY/FEED)",
              C_CORE, fontsize=9.3)
    arrow(ax, core, crc, "right", "left", "unit bus:\nCRC ops", both=True, t1=0.62)

    # --- TIO (time-domain hub) ------------------------------------------
    tio = box(ax, 4.05, 1.55, 3.35, 1.9,
              "tempo_tio\nTIME (free-running 32b counter)\ntimed-output queues, watcher,\nINT sample, pin regs / PINCFG",
              C_TIME, fontsize=10.0)
    # core and tio share the same x-range, so a near-vertical line along
    # their shared left edge already clears the arb/mem row entirely
    # (arb starts at x=5.05, well to the right of this x=4.05 edge) --
    # only a small bulge is needed to visually separate the line from the
    # box borders. Anchored at the very bottom of core's left edge (t1=0)
    # so it departs below the CSR/SYS-ops anchors above, and kept to a
    # small radius so it never swings as far left as the SYS-ops arrow's
    # own diagonal. The label uses a smaller font and a modest label_dx so
    # it fits the narrow corridor between tempo_sys's right border (x=3.4)
    # and this line (x~4.05) without clipping either one.
    arrow(ax, core, tio, "left", "left", "unit bus:\nOUTT/INT/\nWAITE/WATCH/\nPINCFG...",
          both=True, connectionstyle="arc3,rad=-0.045", t1=0.0,
          label_dx=-0.14, label_dy=0.0, fontsize=6.6)

    # --- Serializers -----------------------------------------------------
    ser = box(ax, 8.85, 1.55, 2.6, 1.9,
              "tempo_ser_block\n2 serializer units, TX/RX\nNRZ / NRZI / Manchester\n24.8 fixed-point period,\ndouble-buffered, master clock",
              C_TIME, fontsize=9.3)
    # Routed through the gap between the mem/crc column (ends x=8.1/8.85)
    # and the ser box, entering ser from the top so the line and its label
    # both stay clear of tempo_mem. Anchored low on core's right edge (t1,
    # below the CRC-ops anchor above) so the curve heads down right away
    # instead of doubling back through the CRC-ops arrow's own anchor
    # point; the label sits on the curve's own midpoint (see arrow()) so it
    # no longer floats off to the side of the line it names.
    arrow(ax, core, ser, "right", "top", "unit bus:\nSER ops", both=True,
          connectionstyle="arc3,rad=0.28", t1=0.12, label_dy=0.0,
          fontsize=8.0)
    # Short lines and a small font keep this label inside the narrow
    # tio<->ser gap (x=7.4 to 8.85) without clipping either box's border;
    # a small label_dy keeps it next to its own arrow instead of floating
    # down near the pins row below.
    arrow(ax, tio, ser, "right", "left", "time_q, pins_q /\npin override\n(ovr_mask, val)",
          both=True, connectionstyle="arc3,rad=-0.15", label_dy=-0.12, fontsize=6.8)

    # --- Pin mux / pads -----------------------------------------------------
    pins = box(ax, 4.05, 0.15, 6.6, 1.0,
               "Pin mux (PINCFG dir/open-drain)  --  TT pads:  uio[7:0] bidir  |  uo_out[7:2] out  |  ui_in[7:3] in",
               C_PIN, fontsize=9.3)
    arrow(ax, tio, pins, "bottom", "top", both=True)
    arrow(ax, ser, pins, "bottom", "top", "pin override\n(TX/RX incl. S_DIFF)", both=True)

    legend_x, legend_y = 0.35, 1.35
    for i, (c, name) in enumerate([
        (C_CORE, "compute"), (C_TIME, "time-domain"),
        (C_HOST, "host-facing"), (C_MEM, "memory"), (C_PIN, "pins")
    ]):
        yy = legend_y - i * 0.28
        ax.add_patch(FancyBboxPatch((legend_x, yy), 0.22, 0.16,
                                     boxstyle="round,pad=0.01", linewidth=1.2,
                                     edgecolor=c, facecolor=c + "22"))
        ax.text(legend_x + 0.32, yy + 0.08, name, fontsize=8.3, va="center")

    plt.tight_layout()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(OUT, dpi=170, facecolor=BG)
    print(f"wrote {OUT} ({OUT.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
