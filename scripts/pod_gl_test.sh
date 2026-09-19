#!/bin/bash
# Runs ON the RunPod pod: gate-level system and firmware tests (the TT gl_test
# job) for finished flow variants, each in its own copy of the tree so several
# can run side by side. usage: pod_gl_test.sh <variant> [<variant> ...]
# Result per variant: runs/<v>.gl (PASS/FAIL lines) and runs/<v>.gl.log.
set -u
cd /workspace/tempo || exit 1
export PDK_ROOT=/workspace/pdk
if ! command -v iverilog >/dev/null; then apt-get update -qq && apt-get install -y -qq iverilog make >/dev/null; fi
if [ ! -x /workspace/glvenv/bin/cocotb-config ]; then python3 -m venv /workspace/glvenv && /workspace/glvenv/bin/pip -q install -r test/requirements.txt; fi
. /workspace/glvenv/bin/activate
for v in "$@"; do
  (
    nl=runs/$v/final/nl/tt_um_elementalcollision_tempo.nl.v
    [ -f "$nl" ] || { echo "NO NETLIST" > runs/$v.gl; exit 0; }
    w=/workspace/gl_$v; rm -rf $w; mkdir -p $w
    cp -r src test tools $w/ 2>/dev/null; cp "$nl" $w/test/gate_level_netlist.v
    cd $w
    : > /workspace/tempo/runs/$v.gl
    for mod in test_system test_firmware; do
      make -C test GATES=yes COCOTB_TEST_MODULES=$mod > gl_$mod.log 2>&1
      line=$(grep -E "TESTS=" gl_$mod.log | tail -1 | sed 's/.*\*\* //; s/ *\*\*.*//')
      if grep -qE "FAIL=0" gl_$mod.log && [ -n "$line" ]; then echo "PASS $mod $line" >> /workspace/tempo/runs/$v.gl; else echo "FAIL $mod $line" >> /workspace/tempo/runs/$v.gl; fi
      cat gl_$mod.log >> /workspace/tempo/runs/$v.gl.log
    done
  ) &
done
wait
for v in "$@"; do echo "== $v"; cat runs/$v.gl; done
