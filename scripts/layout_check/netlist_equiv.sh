#!/bin/bash
# Prove two routed netlists of tt_um_elementalcollision_tempo functionally
# equivalent with Yosys (sequential equivalence under a register
# correspondence): flops are matched by instance name and cut, the SRAM is
# replaced by sram_standin.v (every input registered, so its cone is
# compared), the primary outputs are compared, and every compare point must be
# proven. Cell functions come from the typ liberty. Clock networks are not
# compared this way; run clkpol.py on both netlists for that.
#
#   scripts/layout_check/netlist_equiv.sh <gold.nl.v> <gate.nl.v> [workdir]
#
# 2026-09-21: sprint-6h vs dens65clk17: 3046 of 3046 proven (2832 flops, 190
# SRAM input bits, 24 output bits), 1 min 47 s on this Mac. Also 2026-09-21:
# dens65clk17 vs the option-C build (v0.3-signoff): 3046 of 3046 proven.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
gold=$(cd "$(dirname "$1")" && pwd)/$(basename "$1")
gate=$(cd "$(dirname "$2")" && pwd)/$(basename "$2")
work=${3:-$(mktemp -d)}
mkdir -p "$work"
lib=${PDK_ROOT:-/Users/dave/ttsetup/pdk}/ihp-sg13cmos5l/libs.ref/sg13cmos5l_stdcell/lib/sg13cmos5l_stdcell_typ_1p20V_25C.lib
cat > "$work/eq.ys" <<EOF
read_liberty -ignore_miss_func -ignore_miss_dir $lib
read_verilog $here/sram_standin.v
read_verilog $gold
rename tt_um_elementalcollision_tempo gold
read_verilog $gate
rename tt_um_elementalcollision_tempo gate
hierarchy -check
proc
flatten gold gate
opt_clean gold gate
async2sync gold gate
select -set keepnames w:*.IQ w:*.sq_* %u x:* %u
rename -hide w:* @keepnames %d
equiv_make gold gate equiv
hierarchy -top equiv
equiv_simple
equiv_induct
tee -o $work/status.txt equiv_status
EOF
yosys -q -l "$work/eq.log" "$work/eq.ys"
cat "$work/status.txt"
grep -q "Equivalence successfully proven" "$work/status.txt"
