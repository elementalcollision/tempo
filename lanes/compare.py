"""Per-lane comparison with test/cosim's keys (cosim.common.COMPARE_KEYS).

Both sides are dicts in the shape of cosim.common.iss_state, with the pad
edges as ("pin_hash", "pin_count") (lanes.events) instead of the list; when
both sides also carry the list ("pin_events"), a differing edge list is
reported the way common.compare_pin_events reports it.
"""
from . import events
from .paths import ROOT  # noqa: F401  (sys.path)
from cosim.common import COMPARE_KEYS, compare_pin_events


def from_iss_state(st):
    """cosim.common.iss_state output -> the lanes shape (keeps the list)."""
    out = dict(st)
    h, n = events.hash_events(st["pin_events"])
    out["pin_hash"], out["pin_count"] = h, n
    return out


def compare(exp, got):
    diffs = []
    for k in COMPARE_KEYS:
        if k == "pin_events":
            if (exp["pin_hash"], exp["pin_count"]) != (got["pin_hash"], got["pin_count"]):
                if "pin_events" in exp and "pin_events" in got:
                    diffs.append(compare_pin_events(exp["pin_events"], got["pin_events"]))
                else:
                    diffs.append(f"pin_events: iss {exp['pin_count']} edges hash {exp['pin_hash']:#018x}, "
                                 f"netlist {got['pin_count']} edges hash {got['pin_hash']:#018x}")
            continue
        if k not in exp:
            continue
        if exp[k] != got.get(k):
            a, b = exp[k], got.get(k)
            if isinstance(a, list):
                if b is None or len(a) != len(b):
                    diffs.append(f"{k}: iss has {len(a)} entries, netlist {None if b is None else len(b)}: "
                                 f"iss={[hex(x) for x in a[:8]]} netlist={None if b is None else [hex(x) for x in b[:8]]}")
                else:
                    idx = [i for i, (x, y) in enumerate(zip(a, b)) if x != y][:8]
                    diffs.append(f"{k} differs at {idx}: iss={[hex(a[i]) for i in idx]} netlist={[hex(b[i]) for i in idx]}")
            else:
                diffs.append(f"{k}: iss={a:#x} netlist={b:#x}")
    return diffs
