#!/bin/bash
# Runs ON the RunPod pod: gate-level system and firmware tests (the TT gl_test
# job) for finished flow variants, each in its own copy of the tree so several
# can run side by side. usage: pod_gl_test.sh <variant> [<variant> ...]
# Result per variant: runs/<v>.gl (PASS/FAIL lines) and runs/<v>.gl.log.
set -u
cd /workspace/tempo || exit 1
export PDK_ROOT=/workspace/pdk
# The runpod/base image is Ubuntu 20.04 (Python 3.8, Icarus 10.3): too old for cocotb 2 and pytest 8.
# Icarus 12 comes from nix (already on the pod for LibreLane), Python 3.12 from uv.
. /nix/var/nix/profiles/default/etc/profile.d/nix-daemon.sh 2>/dev/null || true
if ! iverilog -V 2>/dev/null | head -1 | grep -qE "version 1[2-9]"; then nix profile install nixpkgs#iverilog >/dev/null 2>&1; fi
command -v make >/dev/null || { apt-get update -qq && apt-get install -y -qq make >/dev/null; }
if [ ! -x /workspace/glvenv/bin/cocotb-config ]; then
  command -v uv >/dev/null || { curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null 2>&1; export PATH="$HOME/.local/bin:$PATH"; }
  export PATH="$HOME/.local/bin:$PATH"
  rm -rf /workspace/glvenv && uv venv -q --python 3.12 /workspace/glvenv && uv pip install -q --python /workspace/glvenv/bin/python -r test/requirements.txt
fi
. /workspace/glvenv/bin/activate
iverilog -V | head -1; python --version; cocotb-config --version
for v in "$@"; do
  (
    nl=runs/$v/final/nl/tt_um_elementalcollision_tempo.nl.v
    [ -f "$nl" ] || { echo "NO NETLIST" > runs/$v.gl; exit 0; }
    w=/workspace/gl_$v; rm -rf $w; mkdir -p $w
    cp -r src test tools fw $w/ 2>/dev/null; cp "$nl" $w/test/gate_level_netlist.v   # fw/: the firmware tests assemble fw/examples/*.s
    cd $w
    [ -n "${GL_MODULES:-}" ] || : > /workspace/tempo/runs/$v.gl     # a partial rerun (GL_MODULES=...) appends
    for mod in ${GL_MODULES:-test_system test_firmware}; do
      make -C test GATES=yes COCOTB_TEST_MODULES=$mod > gl_$mod.log 2>&1
      line=$(grep -E "TESTS=" gl_$mod.log | tail -1 | sed 's/.*\*\* //; s/ *\*\*.*//')
      if grep -qE "FAIL=0" gl_$mod.log && [ -n "$line" ]; then echo "PASS $mod $line" >> /workspace/tempo/runs/$v.gl; else echo "FAIL $mod $line" >> /workspace/tempo/runs/$v.gl; fi
      cat gl_$mod.log >> /workspace/tempo/runs/$v.gl.log
    done
  ) &
done
wait
for v in "$@"; do echo "== $v"; cat runs/$v.gl; done
