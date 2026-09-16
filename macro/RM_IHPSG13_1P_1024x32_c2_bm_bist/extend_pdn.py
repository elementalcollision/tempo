# Extend the SRAM macro's vertical Metal4 power straps beyond the macro's top (19 um)
# and bottom (27 um) edges (GDS pin+drawing shapes and LEF pin RECTs) so that a
# Metal2/Metal3 power ring placed around the macro can be via-connected to
# them. Needed on Tiny Tapeout ihp-sg13cmos5l because TopMetal1 is reserved
# for the TT multiplexer and the macro occupies Metal1-Metal4 itself.
#
# Derived from Liamolucko/ttihp0p4-sram-test (macro/.../extend_pdn.py), which
# in turn credits FPGA-Research/heichips25-tapeout scripts/convert_layers.py.
# Run once, in this directory, with the project venv (needs the klayout module).
import os
import re

try:
    import pya
except ImportError:  # pip "klayout" package
    import klayout.db as pya

NAME = "RM_IHPSG13_1P_1024x32_c2_bm_bist"
EXT_TOP = 19.0
EXT_BOTTOM = 27.0


def extend_pdn(cell, top, metal4_drawing, metal4_pin):
    shapes = [*cell.shapes(metal4_pin)]
    for shape in shapes:
        box = shape.dbox
        if box is None:
            continue
        changed = False
        if box.top == top:
            box.top = box.top + EXT_TOP
            changed = True
        if box.bottom <= 0:
            box.bottom = -EXT_BOTTOM
            changed = True
        if changed:
            shape.dbox = box
        cell.shapes(metal4_drawing).insert(shape)
    for c in cell.each_child_cell():
        extend_pdn(cell.layout().cell(c), top, metal4_drawing, metal4_pin)


def main():
    d = os.path.dirname(os.path.abspath(__file__))
    gds = os.path.join(d, NAME + ".gds")
    lef = os.path.join(d, NAME + ".lef")
    layout = pya.Layout()
    layout.read(gds)
    top_cell = layout.top_cell()
    top = top_cell.dbbox().top
    extend_pdn(top_cell, top, layout.layer(50, 0), layout.layer(50, 2))
    layout.write(gds)

    lines = open(lef).read().splitlines()
    out = []
    metal4 = obs = False
    bottom_re = top_re = None
    height = None
    for line in lines:
        if "SIZE" in line and height is None:
            _, width, _, height, _ = line.split()
            bottom_re = re.compile(r"RECT (-?[\d.]+) 0 (-?[\d.]+) (-?[\d.]+)")
            top_re = re.compile(rf"RECT (-?[\d.]+) (-?[\d.]+) (-?[\d.]+) {height}")
        if "LAYER Metal4" in line:
            metal4 = True
        elif "LAYER" in line:
            metal4 = False
        if line.strip().startswith("OBS"):
            obs = True
        if metal4 and not obs and bottom_re is not None:
            line = bottom_re.sub(rf"RECT \1 -{EXT_BOTTOM:g} \2 \3", line)
            line = top_re.sub(rf"RECT \1 \2 \3 {float(height) + EXT_TOP:g}", line)
        out.append(line)
    open(lef, "w").write("\n".join(out) + "\n")
    print("extended", NAME)


if __name__ == "__main__":
    main()
