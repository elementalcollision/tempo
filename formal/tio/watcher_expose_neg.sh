#!/bin/sh
# Negative control for watcher_expose_equiv.ys: the gate side is read from a copy of tempo_tio.v with ONE fault
# planted (evt_time = TIME + 1); the equivalence check must then FAIL.  Run from anywhere; writes only to a temp
# dir (src/ is never touched).  Exit 0 = the check rejected the changed gate (good), 1 = it did not, 2 = the
# harness could not stage the mutant.
set -e
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(cd "$HERE/../.." && pwd)
PATH="${OSS_CAD_SUITE_BIN:-$HOME/ttsetup/oss-cad-suite/bin}:$PATH"
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
mkdir "$T/src"
sed "s/w_evt_r     <= time_q;/w_evt_r     <= time_q + 32'd1;/" "$REPO/src/tempo_tio.v" > "$T/src/tempo_tio.v"
cp "$REPO/src/tempo_defs.vh" "$T/src/tempo_defs.vh"
if cmp -s "$REPO/src/tempo_tio.v" "$T/src/tempo_tio.v"; then echo "negative control: the mutation did not apply"; exit 2; fi
# the gold side keeps reading the real RTL; only the SECOND read_verilog (the gate) reads the mutated copy
python3 - "$HERE/watcher_expose_equiv.ys" "$T" "$REPO" <<'PY' > "$T/neg.ys"
import sys
ys, tmp, repo = sys.argv[1:4]
s = open(ys).read()
needle = "read_verilog -formal -I src src/tempo_tio.v"
first = s.index(needle)
second = s.index(needle, first + 1)
gold = "read_verilog -formal -I %s/src %s/src/tempo_tio.v" % (repo, repo)
gate = "read_verilog -formal -I %s/src %s/src/tempo_tio.v" % (tmp, tmp)
print(s[:first] + gold + s[first + len(needle):second] + gate + s[second + len(needle):])
PY
# sanity: the staged script proves the UNmutated RTL (so that a failure below is the mutation's)
sed "s#$T/src#$REPO/src#g" "$T/neg.ys" > "$T/pos.ys"
yosys -q "$T/pos.ys" >/dev/null 2>&1 || { echo "negative control: the unmutated staged script does not prove (harness error)"; exit 2; }
if yosys -q "$T/neg.ys" >/dev/null 2>&1; then echo "NEGATIVE CONTROL FAILED: equivalence still proven on a mutated gate"; exit 1; fi
echo "negative control ok: the mutated gate is rejected, the unmutated one is proven"
