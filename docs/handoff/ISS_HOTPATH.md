# Handoff: `tools/tempo/iss.py` hot-path patch

> **Record.** A hand-over note of 2026-10-26 for a speed patch to the simulator. The patch has not been applied: `tools/tempo/iss.py` is frozen and still has the checksum given below (checked 2026-12-27). Nothing in the submission depends on it.

For the owner of `tools/tempo/iss.py`, of `lanes/fastiss.c` (which mirrors
it) and of `test/cosim/` (which `lanes/fastiss.py`'s `REFERENCE` also
fingerprints). The patch is not applied: `iss.py` is frozen for the
harness-speed work that produced it.

## What it is

[`iss_py_hotpath.diff`](iss_py_hotpath.diff) applies cleanly to `iss.py` at
sha256 `315b39b1…49b7a2` (`git apply docs/handoff/iss_py_hotpath.diff`).
It does by hand what an optimising compiler would do and CPython does not
(no loop-invariant hoisting, common-subexpression elimination or inlining):

| Change | Why |
|---|---|
| `_raw_pad_vector` computed word-parallel: one `_ser_override` call and mask expressions instead of per-pin calls, with the external-drive word repacked only when `_ext_drive` changes | It runs every cycle and dominated the profile; the serializer override returns (0, 0) for firmware that never enables a serializer |
| `_log_output_changes` returns early when no logged pad bit changed | The common cycle changes nothing |
| `isa.decode` results memoised by instruction word | A blocked WAITT/WAITE/INT/SETPT/CLRPT is re-decoded on every retry, and blocked retries are most of the cycles in the sweeps |
| `_tick_peripherals` / `_tick_serializers` skip idle units | Per-cycle no-op calls |

## Measured effect

On the simulator-free peer-model sweeps, which spend most of their time in
`Machine.step_cycle`. The selection below was run on unpatched main and on
a checkout with the patch applied, interleaved, three times each (Apple
M5 Max, Python 3.12, user CPU time from `/usr/bin/time -p`):

    python -m pytest -q --runslow test/tempo_tb/tests/test_onewire_iss.py \
        -k "test_iss_search_enumerates_every_device[2] or test_iss_search_mixed_families"

| | Runs (s) | Median (s) |
|---|---|---|
| unpatched | 26.08, 26.78, 26.84 | 26.78 |
| patched | 9.41, 10.02, 9.92 | 9.92 (0.37x) |

With the patch applied, `tools/tempo/tests` passes 1254 of 1254 and
`test/tempo_tb/tests --runslow` passes 728 of 728. Those are the sets at
`3d3ec56` (2026-10-02), which added this note; up to `9697a2f` (2026-10-20)
they collect 1324 and 3321 tests.

## What the owner still needs to do

1. Re-run `python -m lanes.fastiss --lockstep` and `--harness`. The edit changes `iss.py`'s sha256, which `lanes/fastiss.py` pins in `REFERENCE`, so record the new fingerprint once both pass. Until then fastiss falls back to VecISS.
2. Re-run the RTL-against-ISS co-simulation (`test/cosim`).
3. Keep the decode memo only while no instruction handler mutates `Decoded.operands`; none does today.

## A larger idea, not in the patch

Idle fast-forward: jump over cycles in which every thread is blocked on a
timed operation and nothing is due on a pad, serializer or external drive.
A one-device SEARCH in `test_onewire_iss.py` retires about 4,200
instructions in about 790,000 ISS cycles (thread 0 blocked retrying for
about half of them, thread 1 idle for the rest), so the ceiling is tens of
times fewer `step_cycle` calls for 1-Wire-, PS/2- and USB-style firmware.
It would need its own equivalence harness against the stepping model.
