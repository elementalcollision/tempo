#!/usr/bin/env bash
# The formal jobs that take seconds, in one command: what the `formal` job of
# .github/workflows/tempo-ci.yaml runs on every push that touches code.
#   formal/run_fast.sh          (sby and yosys from the OSS CAD Suite on PATH)
# Left out because they take minutes: every abc pdr task (isa.sby cost_pdr,
# iso_pdr, iso1_pdr; watcher.sby pdr, model_pdr), the deep bounded runs
# (fifo.sby bmc, outt_exact.sby bmc, isa.sby cost, the watcher bmc tasks) and
# the mutation scripts of the cost, isolation, timed-output and watcher
# proofs. formal/README.md lists every job and what each proves.
set -euo pipefail
cd "$(dirname "$0")/.."
yosys -V

step() { echo; echo "=== $*"; }

step "arbiter (k-induction)"
(cd formal/arb && sby -f arb.sby)

step "FIFO: unbounded proofs and covers at widths 8 and 32"
(cd formal/fifo && sby -f fifo.sby prove cover prove32 cover32)
yosys -q formal/fifo/expose_equiv.ys
python3 formal/fifo/mutants.py

step "timed-output exactness: unbounded proof and covers"
(cd formal/tio && sby -f outt_exact.sby prove cover)
yosys -q formal/tio/expose_equiv.ys

step "watcher (ISA.md 4.6): direct and reference-model k-induction, covers"
(cd formal/tio && sby -f watcher.sby prove cover model_prove model_cover)
yosys -q formal/tio/watcher_expose_equiv.ys

step "ISA: per-instruction checks (BMC 30), covers, fixed cost and isolation (k-induction)"
(cd formal/isa && sby -f isa.sby bmc cover cost_prove cost_prove_cover iso_prove iso_cover)
yosys -q formal/isa/equiv.ys
yosys -q formal/isa/expose_equiv.ys
python3 formal/isa/mutants.py

echo; echo "formal/run_fast.sh: all jobs passed"
