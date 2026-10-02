#!/usr/bin/env python3
"""Compare two recordings from test/tb.v's equivalence recorder (`make REC=yes`).

Each recording is a pair <prefix>.in.log / <prefix>.out.log: every change of
the chip's boundary inputs (ui_in, uio_in, ena, rst_n) and outputs (uo_out,
uio_out, uio_oe), one "<time_ps> <values...>" line each, X/Z read as 0, and a
final "hash <h>" line in the output log over the outputs sampled at every
rising clock edge.

  compare.py exact   A B   both logs byte-identical (a harness change that
                           must not move a single write)
  compare.py sampled A B   the inputs the chip samples at every rising clock
                           edge are identical, and so is the output hash
                           (simulators that order writes within a timestep
                           differently, e.g. Icarus against Verilator)
  compare.py sequence A B  the chip goes through the same sequence of output
                           states, ignoring when (runs that start the
                           firmware earlier, e.g. a backdoor program load);
                           MISO (uo_out[0]) is masked, since it carries the
                           host's own polling, and the number of gaps between
                           states that changed length is reported

A and B are prefixes (the REC_PREFIX the runs were made with). Exit status 0
means equivalent; otherwise the first differences are printed.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

CLK_PS = 20_000


def _lines(path: Path) -> list[str]:
    return path.read_text().splitlines()


def _first_diff(a: list[str], b: list[str]) -> str:
    for i, (x, y) in enumerate(zip(a, b)):
        if x != y:
            return f"line {i + 1}: {x!r} != {y!r}"
    return f"length {len(a)} != {len(b)}"


def exact(a: str, b: str) -> list[str]:
    errors = []
    for ext in (".in.log", ".out.log"):
        la, lb = _lines(Path(a + ext)), _lines(Path(b + ext))
        if la != lb:
            errors.append(f"{ext}: {_first_diff(la, lb)}")
    return errors


def _hash(lines: list[str]) -> str | None:
    tail = [ln for ln in lines if ln.startswith("hash ")]
    return tail[-1] if tail else None


def _sampled_inputs(lines: list[str]) -> list[tuple[int, tuple[str, ...]]]:
    """The inputs as the chip samples them, as a step function over clock
    edges: (first edge, value) each time the value seen at a rising edge
    changes. A change at time t is first seen at edge t // CLK + 1 (a change
    landing exactly on an edge is applied after it, as cocotb's deferred
    writes are); of several changes before one edge, the last wins."""
    steps: list[tuple[int, tuple[str, ...]]] = []
    last_sck = None
    for ln in lines:
        t, *v = ln.split()
        # The edge arithmetic assumes rising edges at multiples of CLK_PS from
        # t = 0. SpiHost changes SCK (ui_in bit 0) only right after a rising
        # edge, so an SCK change off that grid means the assumption is broken.
        sck = int(v[0], 16) & 1
        if last_sck is not None and sck != last_sck and int(t) % CLK_PS:
            raise SystemExit(f"{ln!r}: SCK changed off the {CLK_PS} ps clock grid; "
                             "the per-edge comparison would be wrong")
        last_sck = sck
        edge, value = int(t) // CLK_PS + 1, tuple(v)
        if steps and steps[-1][0] == edge:
            steps.pop()
        if steps and steps[-1][1] == value:
            continue
        steps.append((edge, value))
    return steps


def sampled(a: str, b: str) -> list[str]:
    errors = []
    sa = _sampled_inputs(_lines(Path(a + ".in.log")))
    sb = _sampled_inputs(_lines(Path(b + ".in.log")))
    if sa != sb:
        i = next((k for k, (x, y) in enumerate(zip(sa, sb)) if x != y), min(len(sa), len(sb)))
        x = sa[i] if i < len(sa) else None
        y = sb[i] if i < len(sb) else None
        errors.append(f"inputs seen at the clock edges differ from step {i} "
                      f"of {len(sa)}/{len(sb)}: {x} != {y} (edge, value)")
    ha, hb = _hash(_lines(Path(a + ".out.log"))), _hash(_lines(Path(b + ".out.log")))
    if ha is None or hb is None:
        errors.append("missing final hash line: a run did not finish")
    elif ha != hb:
        errors.append(f"output hash: {ha} != {hb}")
    return errors


def _states(lines: list[str], uo_mask: int) -> list[tuple[int, tuple[str, ...]]]:
    out: list[tuple[int, tuple[str, ...]]] = []
    for ln in lines:
        if ln.startswith("hash "):
            continue
        t, uo, uio, oe = ln.split()
        state = (f"{int(uo, 16) & uo_mask:02x}", uio, oe)
        if out and out[-1][1] == state:
            continue
        out.append((int(t), state))
    return out


def sequence(a: str, b: str, uo_mask: int = 0xFE) -> list[str]:
    sa = _states(_lines(Path(a + ".out.log")), uo_mask)
    sb = _states(_lines(Path(b + ".out.log")), uo_mask)
    va, vb = [s for _, s in sa], [s for _, s in sb]
    if va != vb:
        i = next((k for k, (x, y) in enumerate(zip(va, vb)) if x != y), min(len(va), len(vb)))
        return [f"output state sequences differ at state {i} of {len(va)}/{len(vb)}: "
                f"{va[i] if i < len(va) else None} != {vb[i] if i < len(vb) else None}"]
    ga = [sa[k + 1][0] - sa[k][0] for k in range(len(sa) - 1)]
    gb = [sb[k + 1][0] - sb[k][0] for k in range(len(sb) - 1)]
    moved = sum(1 for x, y in zip(ga, gb) if x != y)
    print(f"{len(va)} output states, same order; {moved} of {len(ga)} gaps between them changed length")
    return []


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=("exact", "sampled", "sequence"))
    ap.add_argument("a")
    ap.add_argument("b")
    args = ap.parse_args()
    errors = {"exact": exact, "sampled": sampled, "sequence": sequence}[args.mode](args.a, args.b)
    for e in errors:
        print(e)
    print(f"{args.mode}: {'EQUIVALENT' if not errors else 'DIFFERENT'}  {args.a}  {args.b}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
