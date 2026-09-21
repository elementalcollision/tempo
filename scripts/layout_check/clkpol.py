#!/usr/bin/env python3
"""Clock-path structure of a routed netlist: from every clock sink (flop CLK
pin, SRAM A_CLK) walk the driver chain back towards the `clk` port and count
inversions. Complements netlist_equiv.sh, which matches flops as cut points
and so does not compare clock networks.

Expected for TEMPO: every sink reaches `clk` through buffers (and hold/delay
buffers) only, with an even number of inversions, e.g.
    {('clk', 0): 2833}
Anything else ("UNRESOLVED:...", or parity 1) needs a look.

Usage: scripts/layout_check/clkpol.py <final/nl/tt_um_elementalcollision_tempo.nl.v>
"""
import collections
import re
import sys

inst_re = re.compile(r"^\s*(sg13cmos5l_\w+|RM_IHPSG13_\w+)\s+(\S+)\s*\((.*?)\);", re.S | re.M)
pin_re = re.compile(r"\.(\w+)\(\s*([^()]*?)\s*\)")

txt = open(sys.argv[1]).read()
drv = {}      # net -> (cell type, instance, input net)
sinks = []    # (cell type, instance, clock net)
for m in inst_re.finditer(txt):
    ct, inst, body = m.group(1), m.group(2), m.group(3)
    pins = {p: n.strip() for p, n in pin_re.findall(body)}
    if ct.startswith("RM_"):
        sinks.append((ct, inst, pins.get("A_CLK")))
        continue
    for o in ("X", "Y", "Q", "L_HI", "L_LO"):
        if o in pins:
            drv[pins[o]] = (ct, inst, pins.get("A"))
    if "CLK" in pins:
        sinks.append((ct, inst, pins["CLK"]))

count = collections.Counter()
types = collections.Counter()
for ct, inst, net in sinks:
    inv = hops = 0
    n = net
    while n != "clk" and hops < 60:
        d = drv.get(n)
        if d is None:
            break
        c = d[0]
        types[c] += 1
        if re.search(r"_inv|clkinv", c):
            inv += 1
        elif not re.search(r"_buf|clkbuf|dlygate", c):
            n = "?" + c
            break
        n = d[2]
        hops += 1
    count[(n if n == "clk" else "UNRESOLVED:" + str(n), inv % 2)] += 1

print(dict(count))
print("clock-path cell types:", dict(types.most_common(8)))
