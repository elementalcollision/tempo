#!/usr/bin/env python3
"""syn/report.py - render syn/out/stat.json into a human-readable area report.

Reads the JSON produced by `stat -liberty ... -hierarchy -json` (written by
syn/synth_cmos5l.sh) and writes syn/out/area.md: per-module cell
count/area/flop count, estimated Tiny Tapeout tile equivalents, the design
total against the die budget, and the top cell types by count.

Usage:
    syn/report.py                              # uses syn/out/stat.json
    syn/report.py --stat-json syn/out/stat.json --out syn/out/area.md
    syn/report.py --top dummy_top              # override top-module detection

See syn/README.md for the full option list and the budget numbers used here.
"""
import argparse
import datetime
import json
import os
import re
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent

DEFAULT_LIBERTY = os.path.join(
    os.environ.get("PDK_ROOT") or os.path.expanduser("~/ttsetup/pdk"),
    "ihp-sg13cmos5l/libs.ref/sg13cmos5l_stdcell/lib/sg13cmos5l_stdcell_typ_1p20V_25C.lib",
)

# TEMPO / Tiny Tapeout 6x4 floorplan facts (see syn/README.md for how these
# were derived). Overridable on the command line so this script stays useful
# if the floorplan changes.
DEFAULT_TILE_AREA_UM2 = 31318.0          # 202.08 x 154.98 um, one TT tile
DEFAULT_DIE_AREA_UM2 = 916238.0          # 6x4 tile die, incl. padframe margins
DEFAULT_SRAM_MACRO_AREA_UM2 = 140183.0   # RM_IHPSG13_1P_1024x32_c2_bm_bist
DEFAULT_UTILIZATION = 0.55               # assumed placement utilisation
DEFAULT_FLAG_PCT = 0.15                  # flag a module using >15% of budget
DEFAULT_TOP_N_CELLS = 15

KNOWN_MACRO_AREAS = {
    "RM_IHPSG13_1P_1024x32_c2_bm_bist": DEFAULT_SRAM_MACRO_AREA_UM2,
}


# --------------------------------------------------------------------------
# stat.json helpers
# --------------------------------------------------------------------------
def m_count(entry):
    return int(float((entry or {}).get("count", 0) or 0))


def m_area(entry):
    return float((entry or {}).get("area", 0) or 0)


def m_local_count(entry):
    return int(float((entry or {}).get("local_count", 0) or 0))


def m_local_area(entry):
    return float((entry or {}).get("local_area", 0) or 0)


def strip_escape(name):
    """Undo Yosys's leading-backslash "escaped identifier" convention."""
    return name[1:] if name.startswith("\\") else name


def normalize_map(modules):
    """Map bare (un-escaped) module name -> its actual key in `modules`.

    stat.json is inconsistent about this: a module's own key in the
    top-level "modules" dict is backslash-escaped (e.g. "\\dummy_mux2"),
    but the *references* to it inside another module's
    "num_submodules_by_type" are not (plain "dummy_mux2"). $-prefixed
    names ($paramod...) are not escaped in either place. Look children up
    through this map rather than indexing `modules` directly.
    """
    return {strip_escape(k): k for k in modules}


_PARAMOD_RE = re.compile(r"^\$paramod\\(?P<base>[^\\]+)(?P<params>(?:\\[^\\]+)*)$")
_SIZED_CONST_RE = re.compile(r"^s?(\d+)'([01]+)$")


def prettify_module_name(name):
    """Turn Yosys's $paramod\\name\\PARAM=s32'0101... into name(PARAM=5)."""
    name = strip_escape(name)
    if not name.startswith("$paramod"):
        return name
    m = _PARAMOD_RE.match(name)
    if not m:
        return name  # anonymous $paramod$<hash> or unrecognized form
    base = m.group("base")
    parts = [p for p in (m.group("params") or "").split("\\") if p]
    pretty = []
    for p in parts:
        pm = re.match(r"^([A-Za-z0-9_]+)=(.+)$", p)
        if not pm:
            pretty.append(p)
            continue
        pname, pval = pm.group(1), pm.group(2)
        cm = _SIZED_CONST_RE.match(pval)
        pval = str(int(cm.group(2), 2)) if cm else pval.strip('"')
        pretty.append(f"{pname}={pval}")
    return f"{base}({', '.join(pretty)})" if pretty else base


# --------------------------------------------------------------------------
# Liberty parsing: classify each cell name as ff / latch / comb so we can
# count flops/latches, since stat.json only gives a per-module sequential
# *area*, not a count broken out by cell type.
# --------------------------------------------------------------------------
_CELL_HDR_RE = re.compile(r"\bcell\s*\(\s*([A-Za-z0-9_]+)\s*\)\s*\{")
_FF_GROUP_RE = re.compile(r"^\s*ff\s*\(", re.MULTILINE)
_LATCH_GROUP_RE = re.compile(r"^\s*latch\s*\(", re.MULTILINE)
_AREA_RE = re.compile(r"\barea\s*:\s*([0-9.eE+-]+)\s*;")


def parse_liberty(path):
    """Return ({cellname: 'ff'|'latch'|'comb'}, {cellname: area_um2})."""
    text = Path(path).read_text(errors="replace")
    kinds, areas = {}, {}
    for m in _CELL_HDR_RE.finditer(text):
        name = m.group(1)
        start = m.end() - 1  # position of the cell's opening '{'
        depth, j, n = 0, start, len(text)
        while j < n:
            if text[j] == "{":
                depth += 1
            elif text[j] == "}":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        body = text[start : j + 1]
        if _FF_GROUP_RE.search(body):
            kinds[name] = "ff"
        elif _LATCH_GROUP_RE.search(body):
            kinds[name] = "latch"
        else:
            kinds[name] = "comb"
        am = _AREA_RE.search(body)
        if am:
            areas[name] = float(am.group(1))
    return kinds, areas


# --------------------------------------------------------------------------
# Module tree
# --------------------------------------------------------------------------
def detect_top(modules, marker_path):
    if marker_path and marker_path.is_file():
        name = marker_path.read_text().strip()
        for key in modules:
            if strip_escape(key) == name or prettify_module_name(key).split("(")[0] == name:
                return key
        sys.stderr.write(
            f"report.py: WARNING: top_module.txt says '{name}' but that module "
            "is not in stat.json; falling back to auto-detection.\n"
        )

    children = set()
    for mod in modules.values():
        children.update(strip_escape(c) for c in mod.get("num_submodules_by_type", {}))
    roots = [k for k in modules if strip_escape(k) not in children]
    if len(roots) == 1:
        return roots[0]
    raise SystemExit(
        "report.py: could not determine the top module automatically "
        f"(candidates: {[strip_escape(r) for r in roots]}). Pass --top explicitly."
    )


def walk(modules, norm, name, depth, instances, rows):
    """Depth-first walk of the module (not instance) tree.

    `instances` is how many times this module is instantiated under its
    immediate parent (1 for the top). A module's own num_cells/num_cells_by_type
    describe ONE copy of it - callers must multiply by `instances` to get
    that module's actual total contribution to the design (a module
    instantiated twice contributes twice the area).
    """
    if depth > 50 or name not in modules:
        return
    rows.append((name, depth, instances))
    for child_ref, entry in modules[name].get("num_submodules_by_type", {}).items():
        child_key = norm.get(strip_escape(child_ref))
        if child_key is None:
            sys.stderr.write(
                f"report.py: WARNING: submodule '{child_ref}' referenced by "
                f"'{strip_escape(name)}' has no entry in stat.json; skipping.\n"
            )
            continue
        walk(modules, norm, child_key, depth + 1, m_count(entry), rows)


# --------------------------------------------------------------------------
# Formatting helpers
# --------------------------------------------------------------------------
def fnum(x, digits=1):
    return f"{x:,.{digits}f}"


def fint(x):
    return f"{x:,}"


def fpct(x):
    return f"{x:.2f}%"


def build_markdown(args, data):
    modules = data["modules"]
    liberty_kinds, _liberty_areas = ({}, {})
    liberty_note = ""
    try:
        liberty_kinds, _liberty_areas = parse_liberty(args.liberty)
    except OSError as e:
        liberty_note = (
            f"\n> Note: could not read liberty file `{args.liberty}` ({e}); "
            "flop/latch counts below are unavailable.\n"
        )

    def cell_kind(cell_name):
        if not liberty_kinds:
            return "unknown"  # liberty didn't load; can't classify anything
        if cell_name in liberty_kinds:
            return liberty_kinds[cell_name]
        return "macro"  # liberty loaded but doesn't mention this cell -> blackbox/hard macro

    marker = args.stat_json.parent / "top_module.txt"
    top_key = args.top and next(
        (k for k in modules if strip_escape(k) == args.top), None
    )
    if args.top and top_key is None:
        raise SystemExit(f"report.py: --top {args.top!r} not found in {args.stat_json}")
    if top_key is None:
        top_key = detect_top(modules, marker)
    top_name = prettify_module_name(top_key)

    norm = normalize_map(modules)
    rows = []
    walk(modules, norm, top_key, 0, 1, rows)

    budget_die_minus_sram = args.budget_die_area - args.sram_macro_area
    usable_budget = budget_die_minus_sram * args.utilization

    lines = []
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines.append("# TEMPO synthesis area report")
    lines.append("")
    lines.append(f"Generated {now} by `syn/report.py` from `{args.stat_json}`.")
    lines.append("")
    lines.append(f"Top module: **{top_name}**")
    lines.append(liberty_note if liberty_note else "")

    lines.append("## Budget (IHP sg13cmos5l, Tiny Tapeout 6x4 tiles)")
    lines.append("")
    lines.append("| Quantity | um^2 |")
    lines.append("|---|---:|")
    lines.append(f"| Die (6x4 tiles) | {fnum(args.budget_die_area, 0)} |")
    lines.append(f"| minus SRAM macro (RM_IHPSG13_1P_1024x32_c2_bm_bist) | -{fnum(args.sram_macro_area, 0)} |")
    lines.append(f"| = Die budget for cells + PDN/IO | {fnum(budget_die_minus_sram, 0)} |")
    lines.append(f"| Usable cell area @ {args.utilization * 100:.0f}% placement utilisation | {fnum(usable_budget, 0)} |")
    lines.append(f"| Tile area (202.08 x 154.98 um) | {fnum(args.tile_area, 0)} |")
    lines.append("")

    top_cells = modules[top_key]["num_cells"]
    total_count = m_count(top_cells)
    total_area = m_area(top_cells)
    total_ff = sum(
        m_count(e) for t, e in modules[top_key]["num_cells_by_type"].items() if cell_kind(t) == "ff"
    )
    total_latch = sum(
        m_count(e) for t, e in modules[top_key]["num_cells_by_type"].items() if cell_kind(t) == "latch"
    )
    total_macro_insts = sum(
        m_count(e) for t, e in modules[top_key]["num_cells_by_type"].items() if cell_kind(t) == "macro"
    )
    tile_equiv = total_area / args.utilization / args.tile_area
    pct_usable = (total_area / usable_budget * 100) if usable_budget else float("inf")
    status = "OVER BUDGET" if total_area > usable_budget else "OK"

    lines.append("## Design totals")
    lines.append("")
    lines.append("| Metric | Value |")
    lines.append("|---|---:|")
    lines.append(f"| Total cell instances (incl. {total_macro_insts} macro/blackbox) | {fint(total_count)} |")
    lines.append(f"| Total stdcell area | {fnum(total_area)} um^2 |")
    lines.append(f"| Flip-flops | {fint(total_ff) if liberty_kinds else 'n/a'} |")
    lines.append(f"| Latches | {fint(total_latch) if liberty_kinds else 'n/a'} |")
    lines.append(f"| Estimated tile equivalents (area / {args.utilization} / {fnum(args.tile_area, 0)}) | {fnum(tile_equiv, 2)} of 24 |")
    lines.append(f"| % of usable cell budget ({fnum(usable_budget, 0)} um^2) | {fpct(pct_usable)} |")
    lines.append(f"| **Status** | **{status}** |")
    if total_macro_insts:
        macro_area = sum(
            KNOWN_MACRO_AREAS.get(t, 0.0)
            for t, e in modules[top_key]["num_cells_by_type"].items()
            if cell_kind(t) == "macro"
        )
        lines.append("")
        lines.append(
            f"> {total_macro_insts} macro/blackbox instance(s) found; Yosys reports 0 um^2 for "
            "these (no liberty entry). Known real area from PDK macro data: "
            f"{fnum(macro_area, 0)} um^2 (already excluded from the budget above, not added to "
            "the cell totals)."
        )
    lines.append("")

    lines.append("## Per-module area (hierarchical)")
    lines.append("")
    lines.append(
        "Each module is listed once per module *type*; `Inst` is how many times it is "
        "instantiated under its immediate parent. All other columns are that module's "
        "**total** contribution (its own per-instance stats x `Inst`), so a module "
        "instantiated twice already counts twice below."
    )
    lines.append("")
    lines.append(
        "| Module | Inst | Cells | Own cells | Area um^2 | Own area um^2 | "
        "Flops | Latches | Tile equiv | % of budget | |"
    )
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|")
    for name, depth, inst in rows:
        mod = modules[name]
        cells = mod["num_cells"]
        c1, oc1 = m_count(cells), m_local_count(cells)
        a1, oa1 = m_area(cells), m_local_area(cells)
        by_type = mod.get("num_cells_by_type", {})
        ff1 = sum(m_count(e) for t, e in by_type.items() if cell_kind(t) == "ff")
        latch1 = sum(m_count(e) for t, e in by_type.items() if cell_kind(t) == "latch")
        total_c, total_oc, total_a, total_oa = c1 * inst, oc1 * inst, a1 * inst, oa1 * inst
        total_ff, total_latch = ff1 * inst, latch1 * inst
        tequiv = total_a / args.utilization / args.tile_area
        pct = (total_a / usable_budget * 100) if usable_budget else float("inf")
        flag = (
            "⚠ >%.0f%%" % (args.flag_pct * 100)
            if (name != top_key and total_a > args.flag_pct * usable_budget)
            else ""
        )
        indent = ("&nbsp;&nbsp;" * depth) + ("└─ " if depth else "")
        disp_name = indent + prettify_module_name(name) + (" (top)" if name == top_key else "")
        lines.append(
            f"| {disp_name} | {inst} | {fint(total_c)} | {fint(total_oc)} | {fnum(total_a)} | {fnum(total_oa)} | "
            f"{total_ff if liberty_kinds else 'n/a'} | {total_latch if liberty_kinds else 'n/a'} | "
            f"{fnum(tequiv, 3)} | {fpct(pct)} | {flag} |"
        )
    lines.append("")

    lines.append(f"## Top {args.top_n_cells} cell types by count")
    lines.append("")
    lines.append("| Rank | Cell type | Kind | Count | Area um^2 | % of total area |")
    lines.append("|---:|---|---|---:|---:|---:|")
    by_type = sorted(
        modules[top_key]["num_cells_by_type"].items(), key=lambda kv: m_count(kv[1]), reverse=True
    )
    for i, (cname, entry) in enumerate(by_type[: args.top_n_cells], start=1):
        c, a = m_count(entry), m_area(entry)
        kind = cell_kind(cname).upper()
        pct_area = (a / total_area * 100) if total_area else 0.0
        lines.append(f"| {i} | {cname} | {kind} | {fint(c)} | {fnum(a)} | {fpct(pct_area)} |")
    lines.append("")
    lines.append(
        "*Kind: FF = flip-flop, LATCH = level-sensitive latch, COMB = combinational "
        "stdcell, MACRO = blackbox/hard macro (not in the stdcell liberty), "
        "UNKNOWN = liberty file unavailable, could not classify.*"
    )
    lines.append("")

    return "\n".join(lines)


def parse_args(argv):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--stat-json", type=Path, default=SCRIPT_DIR / "out" / "stat.json")
    ap.add_argument("--out", type=Path, default=None, help="default: <stat-json's dir>/area.md")
    ap.add_argument("--liberty", default=None, help="default: $LIB env var, else the sg13cmos5l typ liberty")
    ap.add_argument("--top", default=None, help="override top-module auto-detection")
    ap.add_argument("--budget-die-area", type=float, default=DEFAULT_DIE_AREA_UM2)
    ap.add_argument("--sram-macro-area", type=float, default=DEFAULT_SRAM_MACRO_AREA_UM2)
    ap.add_argument("--utilization", type=float, default=DEFAULT_UTILIZATION)
    ap.add_argument("--tile-area", type=float, default=DEFAULT_TILE_AREA_UM2)
    ap.add_argument("--flag-pct", type=float, default=DEFAULT_FLAG_PCT)
    ap.add_argument("--top-n-cells", type=int, default=DEFAULT_TOP_N_CELLS)
    args = ap.parse_args(argv)
    if args.liberty is None:
        args.liberty = os.environ.get("LIB", DEFAULT_LIBERTY)
    if args.out is None:
        args.out = args.stat_json.parent / "area.md"
    return args


def main(argv=None):
    args = parse_args(argv if argv is not None else sys.argv[1:])
    if not args.stat_json.is_file():
        sys.stderr.write(
            f"report.py: {args.stat_json} not found. Run syn/synth_cmos5l.sh first "
            "(or pass --stat-json).\n"
        )
        return 1
    try:
        data = json.loads(args.stat_json.read_text())
    except json.JSONDecodeError as e:
        sys.stderr.write(f"report.py: {args.stat_json} is not valid JSON: {e}\n")
        return 1

    md = build_markdown(args, data)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(md + "\n")
    print(md)
    sys.stderr.write(f"report.py: wrote {args.out}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
