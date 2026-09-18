#!/usr/bin/env python3
"""Compare LibreLane final metrics between runs: the signoff metrics that
matter (routing DRC, antenna, setup/hold worst slack and TNS per corner,
utilisation, cell area, instance count, hold-buffer count) side by side, then
every metric whose value differs. Usage:

    python3 scripts/compare_metrics.py runs/wokwi/final/metrics.json runs/variants-<pod>/base/final/metrics.json [...]
"""
import json
import sys

KEYS = [
    "route__drc_errors", "route__antenna_violation__count", "design__instance__utilization",
    "design__instance__area", "design__instance__count", "design__instance__count__hold_buffer",
    "timing__setup__ws__corner:nom_fast_1p32V_m40C", "timing__setup__ws__corner:nom_typ_1p20V_25C",
    "timing__setup__ws__corner:nom_slow_1p08V_125C", "timing__hold__ws__corner:nom_fast_1p32V_m40C",
    "timing__hold__ws__corner:nom_typ_1p20V_25C", "timing__hold__ws__corner:nom_slow_1p08V_125C",
    "timing__setup__tns", "timing__hold__tns", "timing__setup__ws", "timing__hold__ws",
    "design__max_slew_violation__count", "design__max_fanout_violation__count", "design__max_cap_violation__count",
    "design__lvs_error__count", "design__lvs_device_difference__count", "design__lvs_unmatched_device__count",
    "design__lvs_unmatched_net__count", "design__lvs_unmatched_pin__count", "design__lvs_property_fail__count",
]


def fmt(v):
    if isinstance(v, float):
        return f"{v:.4g}"
    return str(v)


def main():
    paths = sys.argv[1:]
    runs = [(p, json.load(open(p))) for p in paths]
    names = [p.split("/")[-3] if "/" in p else p for p in paths]
    w = max(len(k) for k in KEYS) + 2
    print(" " * w + "  ".join(f"{n:>14s}" for n in names))
    for k in KEYS:
        vals = [r.get(k) for _, r in runs]
        if all(v is None for v in vals):
            continue
        flag = "" if len(set(map(str, vals))) == 1 else "   <-- differs"
        print(f"{k:{w}s}" + "  ".join(f"{fmt(v):>14s}" for v in vals) + flag)
    if len(runs) == 2:
        a, b = runs[0][1], runs[1][1]
        diff = sorted(k for k in set(a) | set(b) if str(a.get(k)) != str(b.get(k)))
        same = len([k for k in set(a) & set(b) if str(a[k]) == str(b[k])])
        print(f"\n{same} metrics identical, {len(diff)} differ" + (":" if diff else "."))
        for k in diff:
            if k not in KEYS:
                print(f"  {k}: {fmt(a.get(k))} -> {fmt(b.get(k))}")


if __name__ == "__main__":
    main()
