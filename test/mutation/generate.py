#!/usr/bin/env python3
"""Machine-generated RTL faults for the mutation campaign (docs/MUTATION.md, "Generated faults").

The hand-written catalogue in campaign.py was chosen by the people who also wrote the tests. This
script chooses faults mechanically instead: it scans the Verilog source text of each module for
every site where a standard mutation operator applies, then draws a fixed number of sites per
module with a fixed seed. Nothing here looks at a test result; the draw is made once and the list
is written to test/mutation/generated.json before any generated fault is run.

Operators (class name in the JSON):
  eq_swap      ==  <->  !=
  rel_swap     <  ->  <=,  <=  ->  <,  >  ->  >=,  >=  ->  >   (relational only, not <= as assignment)
  bitop_swap   &  <->  |,  &&  <->  ||
  arith_swap   +  <->  -   (binary only)
  invert_cond  if (c)  ->  if (!(c));  (c) ? a : b  ->  !(c) ? a : b;  id ? a : b  ->  !id ? a : b
  stuck_at     the right-hand side of an assignment to a single bit becomes 1'b0 or 1'b1;
               a 1'b0 / 1'b1 literal is flipped
  const_off_by_one   a decimal or sized literal (wider than 1 bit) is changed by +1 or -1
  index_off_by_one   a bit index x[n] -> x[n+-1], or either end of a part select x[h:l]
  ternary_swap       c ? a : b  ->  c ? b : a

Sites in code that the simulation builds do not compile are not offered: comments, strings,
declarations of ports and nets without an initializer, `ifdef TEMPO_FORMAL regions, the
`ifndef SYNTHESIS initial block, and the IHP SRAM-macro branch of tempo_mem (IMPL == "ihp").

Sampling: per module a random.Random seeded with "<SEED>/<module>" draws, at each step, one
operator class uniformly among the classes that still have sites, then one site uniformly within the
class. That stream is consumed in order. A draw whose mutated design does not compile (Icarus
-g2012 on the whole design, then Yosys `hierarchy -check`) is recorded under "discarded" with the
tool's first error line and the next draw takes its place, until the module's quota is filled.

    python3 test/mutation/generate.py            # writes test/mutation/generated.json
    python3 test/mutation/generate.py --check    # regenerates in memory and compares to the file
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import random
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
OUT = ROOT / "test" / "mutation" / "generated.json"
SEED = 20261112

# module (file stem) -> faults to keep. Thin modules get 12, the other modules that have unit suites 6.
QUOTA = {
    "tempo_host": 12, "tempo_sys": 12, "tempo_ser": 12, "tempo_mem": 12,
    "tempo_core": 6, "tempo_alu": 6, "tempo_tio": 6, "tempo_crc": 6, "tempo_fifo": 6,
    "tempo_arb": 6, "tempo_ser_block": 6, "tempo_crc_block": 6,
}
# the unit directory (test/unit/<dir>) that exercises each module
UNIT = {
    "tempo_host": "host", "tempo_sys": "sys", "tempo_ser": "ser", "tempo_ser_block": "ser", "tempo_mem": "core",
    "tempo_core": "core", "tempo_alu": "core", "tempo_arb": "core", "tempo_tio": "tio", "tempo_crc": "crc",
    "tempo_crc_block": "crc", "tempo_fifo": "fifo",
}
CLASSES = ("eq_swap", "rel_swap", "bitop_swap", "arith_swap", "invert_cond", "stuck_at",
           "const_off_by_one", "index_off_by_one", "ternary_swap")
DESIGN = ["tt_um_elementalcollision_tempo.v", "tempo_top.v", "tempo_core.v", "tempo_alu.v", "tempo_arb.v",
          "tempo_mem.v", "tempo_tio.v", "tempo_ser.v", "tempo_ser_block.v", "tempo_crc.v", "tempo_crc_block.v",
          "tempo_sys.v", "tempo_host.v", "tempo_fifo.v"]


def mask(text: str) -> str:
    """Same length as text: comments and string contents blanked, `?` inside literals neutralised."""
    out = list(text)
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            for k in range(i, j):
                out[k] = " "
            i = j
        elif text.startswith("/*", i):
            j = text.find("*/", i)
            j = n if j < 0 else j + 2
            for k in range(i, j):
                if text[k] != "\n":
                    out[k] = " "
            i = j
        elif c == '"':
            j = text.find('"', i + 1)
            j = n if j < 0 else j
            for k in range(i + 1, j):
                out[k] = "S"
            i = j + 1
        else:
            i += 1
    m = "".join(out)
    return re.sub(r"\d*'[sS]?[bBoOdDhH][0-9a-fA-FxXzZ_?]+", lambda g: g.group(0).replace("?", "_"), m)


def line_starts(text: str) -> list[int]:
    s = [0]
    for m in re.finditer("\n", text):
        s.append(m.end())
    return s


def line_of(starts: list[int], off: int) -> int:
    lo, hi = 0, len(starts) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if starts[mid] <= off:
            lo = mid
        else:
            hi = mid - 1
    return lo + 1


def dead_lines(stem: str, text: str) -> set[int]:
    """Line numbers (1-based) whose code the simulation builds do not compile or that are not logic."""
    dead: set[int] = set()
    lines = text.split("\n")
    stack: list[tuple[str, int]] = []
    for no, ln in enumerate(lines, 1):
        s = ln.strip()
        m = re.match(r"`(ifdef|ifndef)\s+(\w+)", s)
        if m:
            stack.append((m.group(2), no))
            if m.group(2) in ("TEMPO_FORMAL", "SYNTHESIS"):
                dead.add(no)
            continue
        if s.startswith("`else") or s.startswith("`elsif"):
            if stack:
                name, st = stack[-1]
                if name == "TEMPO_MEM_IHP":
                    dead.add(no)
            continue
        if s.startswith("`endif"):
            if stack:
                name, st = stack.pop()
                if name in ("TEMPO_FORMAL", "SYNTHESIS"):
                    dead.update(range(st, no + 1))
                if name == "TEMPO_MEM_IHP":
                    pass
            continue
    if stem == "tempo_mem":
        a = next(i for i, l in enumerate(lines, 1) if 'if (IMPL == "ihp")' in l)
        b = next(i for i, l in enumerate(lines, 1) if "g_generic" in l)
        dead.update(range(a, b + 1))
    if stem == "tt_um_elementalcollision_tempo":
        pass
    # declarations without initializer, preprocessor lines, module headers
    for no, ln in enumerate(lines, 1):
        s = ln.strip()
        if re.match(r"(input|output|inout|parameter|localparam|reg|wire|integer|genvar|logic)\b", s) and "=" not in s:
            dead.add(no)
        if re.match(r"(parameter|localparam)\b", s):
            dead.add(no)
        if s.startswith("`"):
            dead.add(no)
        if re.match(r"module\b", s):
            dead.add(no)
    return dead


def match_paren(m: str, i: int, op="(", cl=")") -> int:
    """Index of the bracket matching m[i] (== op), or -1."""
    d = 0
    for j in range(i, len(m)):
        if m[j] == op:
            d += 1
        elif m[j] == cl:
            d -= 1
            if d == 0:
                return j
    return -1


def is_nonblocking(m: str, pos: int) -> bool:
    """Is the `<=` at m[pos] a nonblocking assignment (True) or a relational operator (False/unsure)?"""
    k = max(m.rfind(";", 0, pos), m.rfind("begin", 0, pos) + 4 if m.rfind("begin", 0, pos) >= 0 else -1,
            m.rfind(" end", 0, pos) + 4 if m.rfind(" end", 0, pos) >= 0 else -1)
    seg = m[k + 1:pos] if k >= 0 else m[:pos]
    seg = re.sub(r"\belse\b", " ", seg)
    seg = re.sub(r"\bif\s*\(", "(", seg)
    # drop balanced leading condition groups and case labels
    while True:
        t = seg.lstrip()
        if t.startswith("("):
            j = match_paren(t, 0)
            if j < 0:
                return False
            seg = t[j + 1:]
            continue
        lab = re.match(r"[\w`'.,\s{}]*?:(?!:)", t)
        if lab and "?" not in lab.group(0):
            seg = t[lab.end():]
            continue
        break
    if "=" in seg or "?" in seg or "assign" in seg:
        return False
    return seg.count("(") == seg.count(")") and seg.count("[") == seg.count("]")


def scalar_names(m: str) -> set[str]:
    names: set[str] = set()
    for g in re.finditer(r"\b(?:wire|reg|logic)\s+(?!\[|signed)([A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)\s*[;=,)]", m):
        names.update(re.split(r"\s*,\s*", g.group(1)))
    for g in re.finditer(r"\b(?:input|output|inout)\s+(?:wire\s+|reg\s+)?(?!\[)([A-Za-z_]\w*)\s*[,;)=]", m):
        if g.group(1) not in ("wire", "reg"):
            names.add(g.group(1))
    for g in re.finditer(r"\b(?:wire|reg|logic|input|output)\b[^;]*?\[[^\]]+\]\s*([A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)", m):
        names.difference_update(re.split(r"\s*,\s*", g.group(1)))
    names -= {"wire", "reg", "logic", "signed"}
    return names


def sites(stem: str, text: str) -> dict[str, list[tuple[int, int, str]]]:
    """class -> [(start, end, replacement)] over the original text."""
    m = mask(text)
    starts = line_starts(text)
    dead = dead_lines(stem, text)
    out: dict[str, list[tuple[int, int, str]]] = {c: [] for c in CLASSES}

    def add(cls: str, a: int, b: int, new: str) -> None:
        if text[a:b] == new:
            return
        la, lb = line_of(starts, a), line_of(starts, max(a, b - 1))
        if any(l in dead for l in range(la, lb + 1)):
            return
        t = (a, b, new)
        if t not in out[cls]:
            out[cls].append(t)

    # ---- eq / rel / bitop / arith
    for g in re.finditer(r"(?<![=!<>])(==|!=)(?!=)", m):
        add("eq_swap", g.start(), g.end(), "!=" if g.group(1) == "==" else "==")
    for g in re.finditer(r"(?<![<>=!-])(<=|<|>=|>)(?![<>=])", m):
        op = g.group(1)
        prev = m[g.start() - 1] if g.start() else " "
        if op == "<=" and is_nonblocking(m, g.start()):
            continue
        if op in ("<", ">") and prev in "<>":
            continue
        add("rel_swap", g.start(), g.end(), {"<": "<=", "<=": "<", ">": ">=", ">=": ">"}[op])
    for g in re.finditer(r"&&|\|\||(?<![&|])[&|](?![&|])", m):
        op = g.group(0)
        add("bitop_swap", g.start(), g.end(), {"&&": "||", "||": "&&", "&": "|", "|": "&"}[op])
    for g in re.finditer(r"(?<![+\-])[+\-](?![+\-:>=])", m):
        i = g.start()
        j = i - 1
        while j >= 0 and m[j] in " \t\n":
            j -= 1
        if j < 0 or not (m[j].isalnum() or m[j] in ")]}'_"):
            continue                                   # unary
        if m[i - 1:i + 1] == "e-" or m[i - 1:i + 1] == "e+":
            pass
        add("arith_swap", i, i + 1, "-" if g.group(0) == "+" else "+")

    # ---- invert_cond / ternary_swap
    for g in re.finditer(r"\bif\s*\(", m):
        a = g.end() - 1
        b = match_paren(m, a)
        if b > 0:
            add("invert_cond", a, b + 1, "(!" + text[a:b + 1] + ")")
    for g in re.finditer(r"\?", m):
        q = g.start()
        # condition: a parenthesised group or a simple (possibly negated, indexed) name directly before ?
        j = q - 1
        while j >= 0 and m[j] in " \t\n":
            j -= 1
        cs = ce = -1
        if j >= 0 and m[j] == ")":
            d, k = 0, j
            while k >= 0:
                if m[k] == ")":
                    d += 1
                elif m[k] == "(":
                    d -= 1
                    if d == 0:
                        break
                k -= 1
            if k >= 0:
                p = k - 1
                while p >= 0 and m[p] in " \t\n":
                    p -= 1
                if p < 0 or m[p] in "=(,?:{":
                    cs, ce = k, j + 1
        elif j >= 0:
            mm = re.search(r"(!?)([\w`]+(?:\[[^\]\[]*\])?)\s*$", m[max(0, j - 60):j + 1])
            if mm:
                s0 = max(0, j - 60) + mm.start()
                p = s0 - 1
                while p >= 0 and m[p] in " \t\n":
                    p -= 1
                if p < 0 or m[p] in "=(,?:{":
                    cs, ce = s0, j + 1
        if cs >= 0:
            cond = text[cs:ce]
            add("invert_cond", cs, ce, cond[1:] if cond.startswith("!") else ("!" + cond))
        # arms
        d = 0
        nest = 0
        k = q + 1
        colon = -1
        while k < len(m):
            ch = m[k]
            if ch in "([{":
                d += 1
            elif ch in ")]}":
                d -= 1
                if d < 0:
                    break
            elif d == 0 and ch == "?":
                nest += 1
            elif d == 0 and ch == ":":
                if nest == 0:
                    colon = k
                    break
                nest -= 1
            elif d == 0 and ch == ";":
                break
            k += 1
        if colon < 0:
            continue
        d = 0
        k = colon + 1
        end = -1
        nest = 0
        while k < len(m):
            ch = m[k]
            if ch in "([{":
                d += 1
            elif ch in ")]}":
                d -= 1
                if d < 0:
                    end = k
                    break
            elif d == 0 and ch in ";,":
                end = k
                break
            k += 1
        if end < 0:
            continue
        a_txt, b_txt = text[q + 1:colon], text[colon + 1:end]
        if not a_txt.strip() or not b_txt.strip():
            continue
        lead_a = a_txt[:len(a_txt) - len(a_txt.lstrip())]
        trail_b = b_txt[len(b_txt.rstrip()):]
        lead_b = b_txt[:len(b_txt) - len(b_txt.lstrip())]
        new = lead_a + b_txt.strip() + " :" + lead_b + a_txt.strip() + trail_b
        add("ternary_swap", q + 1, end, new)

    # ---- stuck_at
    scal = scalar_names(m)
    for g in re.finditer(r"(?<![\w.])([A-Za-z_]\w*)(\s*\[[^\]\[:]+\])?\s*(<=|=)(?![=])\s*([^;]+?)\s*;", m):
        name, idx, op, rhs = g.group(1), g.group(2), g.group(3), g.group(4)
        if name in ("for", "if", "assign", "wire", "reg", "integer", "parameter", "localparam", "genvar"):
            continue
        if op == "<=" and not is_nonblocking(m, g.start(3)):
            continue
        if idx is None and name not in scal:
            continue
        a, b = g.start(4), g.end(4)
        for lit in ("1'b0", "1'b1"):
            if rhs.strip() != lit:
                add("stuck_at", a, b, lit)
    for g in re.finditer(r"(?<![\w'])1'[bB]([01])(?![\w])", m):
        add("stuck_at", g.start(), g.end(), "1'b1" if g.group(1) == "0" else "1'b0")

    # ---- constants and indices
    bracket_spans = [(g.start(), g.end()) for g in re.finditer(r"(?<=[\w\]])\[[^\[\]]*\]", m)]
    in_index = lambda p: any(a <= p < b for a, b in bracket_spans)          # noqa: E731
    for g in re.finditer(r"(\d+)'([sS]?)([bBoOdDhH])([0-9a-fA-FxXzZ_]+)", m):
        width, base, digs = int(g.group(1)), g.group(3).lower(), g.group(4)
        if width <= 1 or re.search(r"[xXzZ_]", digs):
            continue
        val = int(digs, {"b": 2, "o": 8, "d": 10, "h": 16}[base])
        for dv in (1, -1):
            nv = val + dv
            if nv < 0 or nv >= (1 << width):
                continue
            fmt = {"b": lambda v: format(v, "b").zfill(len(digs)), "o": lambda v: format(v, "o").zfill(len(digs)),
                   "d": str, "h": lambda v: format(v, "x").zfill(len(digs))}[base]
            nd = fmt(nv)
            if base in "bh" and digs.upper() == digs and any(c.isalpha() for c in digs):
                nd = nd.upper()
            add("const_off_by_one", g.start(4), g.end(4), nd)
    for g in re.finditer(r"(?<![\w`'.$])(\d+)(?![\w'.])", m):
        if in_index(g.start()):
            continue
        val = int(g.group(1))
        # a width written before a sized literal is matched above ('), a replication or plain count here
        for dv in (1, -1):
            if val + dv >= 0 and not (val == 0 and dv < 0):
                add("const_off_by_one", g.start(), g.end(), str(val + dv))
    for g in re.finditer(r"(?<=[\w\]])\[\s*(\d+)\s*(?::\s*(\d+)\s*)?\]", m):
        h = int(g.group(1))
        lo = int(g.group(2)) if g.group(2) is not None else None
        for dv in (1, -1):
            nh = h + dv
            if nh < 0 or (lo is not None and nh < lo):
                continue
            add("index_off_by_one", g.start(1), g.end(1), str(nh))
        if lo is not None:
            for dv in (1, -1):
                nl = lo + dv
                if nl < 0 or nl > h:
                    continue
                add("index_off_by_one", g.start(2), g.end(2), str(nl))
    for c in out:
        out[c].sort()
    return out


def compile_error(tmp: pathlib.Path) -> str | None:
    """None if the mutated design elaborates under Icarus and Yosys, else the first error line."""
    files = [str(tmp / f) for f in DESIGN]
    p = subprocess.run(["iverilog", "-g2012", "-I", str(tmp), "-s", "tt_um_elementalcollision_tempo", "-o", os.devnull] + files,
                       capture_output=True, text=True)
    if p.returncode != 0:
        first = next((l for l in (p.stderr + p.stdout).splitlines() if l.strip()), "error")
        return "iverilog: " + first.replace(str(tmp) + os.sep, "")
    ys = f"read_verilog -I {tmp} " + " ".join(files) + "\nhierarchy -check -top tt_um_elementalcollision_tempo\n"
    p = subprocess.run(["yosys", "-q", "-p", ys], capture_output=True, text=True)
    if p.returncode != 0:
        errs = [l for l in (p.stderr + p.stdout).splitlines() if "ERROR" in l or "error" in l]
        return "yosys: " + (errs[0] if errs else "error").replace(str(tmp) + os.sep, "")
    return None


def build(seed: int = SEED) -> dict:
    texts = {f.name: f.read_text() for f in SRC.glob("*.v*")}
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="gen_"))
    faults, discarded, summary = [], [], {}
    try:
        for stem, quota in QUOTA.items():
            fname = stem + ".v"
            text = texts[fname]
            pool = sites(stem, text)
            avail = {c: len(v) for c, v in pool.items()}
            rng = random.Random(f"{seed}/{stem}")
            kept = tried = 0
            starts = line_starts(text)
            remaining = {c: list(v) for c, v in pool.items()}
            while kept < quota:
                live = [c for c in CLASSES if remaining[c]]
                if not live:
                    break
                cls = rng.choice(live)
                a, b, new = remaining[cls].pop(rng.randrange(len(remaining[cls])))
                tried += 1
                mutated = text[:a] + new + text[b:]
                for f in DESIGN:
                    (tmp / f).write_text(mutated if f == fname else texts[f])
                for f in SRC.glob("*.vh"):
                    shutil.copy(f, tmp / f.name)
                ln = line_of(starts, a)
                lend = line_of(starts, max(a, b - 1))
                rec = {"module": stem, "file": fname, "line": ln, "operator": cls,
                       "start": a, "end": b, "old": text[a:b], "new": new,
                       "line_old": "\n".join(text.split("\n")[ln - 1:lend]).strip(),
                       "line_new": "\n".join(mutated.split("\n")[ln - 1:lend + (mutated.count("\n") - text.count("\n"))]).strip(),
                       "unit": UNIT[stem], "draw": tried}
                err = compile_error(tmp)
                if err:
                    rec["reason"] = err
                    discarded.append(rec)
                    continue
                kept += 1
                faults.append(rec)
            summary[stem] = {"quota": quota, "kept": kept, "draws": tried, "discarded": tried - kept,
                             "sites_by_class": avail, "sites_total": sum(avail.values())}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    for i, f in enumerate(faults, 1):
        f["id"] = f"g{i:03d}"
    return {
        "seed": seed,
        "generator": "test/mutation/generate.py",
        "source_sha256": {f: hashlib.sha256(texts[f].encode()).hexdigest() for f in sorted(texts) if f.endswith(".v") or f.endswith(".vh")},
        "classes": list(CLASSES),
        "summary": summary,
        "faults": faults,
        "discarded": discarded,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--check", action="store_true", help="regenerate in memory and compare with the file")
    ap.add_argument("--seed", type=int, default=SEED)
    a = ap.parse_args()
    data = build(a.seed)
    text = json.dumps(data, indent=1) + "\n"
    if a.check:
        same = pathlib.Path(a.out).read_text() == text
        print("identical" if same else "DIFFERENT")
        return 0 if same else 1
    pathlib.Path(a.out).write_text(text)
    for stem, s in data["summary"].items():
        print(f"{stem:18s} quota {s['quota']:2d} kept {s['kept']:2d} draws {s['draws']:2d} discarded {s['discarded']:2d} "
              f"sites {s['sites_total']}")
    print(f"{len(data['faults'])} faults, {len(data['discarded'])} discarded -> {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
