"""Minimal Liberty reader: the pin directions, output `function` strings and
`ff` groups of the standard cells a netlist uses, parsed into expression
trees for lanes.netlist.

Only what a zero-delay, two-valued, single-clock simulation needs is read:

    cell (NAME) {
      pin (P) { direction : input|output ; function : "EXPR" ; }
      ff (IQ, IQN) { next_state : "D" ; clocked_on : "CLK" ; clear : "!RESET_B" ; preset : ... }
    }

Expressions (Liberty syntax): `!x`, `x'` (not), `x*y`, `x&y`, `x y` (and),
`x+y`, `x|y` (or), `x^y` (xor), parentheses, `0`/`1`. Trees are tuples:
('var', name), ('const', 0|1), ('not', a), ('and', a, b), ('or', a, b),
('xor', a, b).
"""
from __future__ import annotations

import re

__all__ = ["parse_expr", "read_cells", "eval_expr", "expr_vars"]


# --------------------------------------------------------------------------
# expressions
# --------------------------------------------------------------------------

_TOK = re.compile(r"\s*(?:([A-Za-z_][A-Za-z0-9_\[\]\.]*)|([01])|(.))")


def _tokens(s):
    out = []
    pos = 0
    s = s.strip()
    while pos < len(s):
        m = _TOK.match(s, pos)
        if not m or m.end() == pos:
            break
        pos = m.end()
        if m.group(1):
            out.append(("id", m.group(1)))
        elif m.group(2):
            out.append(("const", int(m.group(2))))
        else:
            ch = m.group(3)
            if ch.isspace():
                continue
            out.append(("op", ch))
    return out


def parse_expr(s):
    """Parse a Liberty function string into a tuple tree."""
    toks = _tokens(s)
    pos = 0

    def peek():
        return toks[pos] if pos < len(toks) else (None, None)

    def take():
        nonlocal pos
        t = toks[pos]
        pos += 1
        return t

    def primary():
        kind, v = peek()
        if kind == "op" and v == "!":
            take()
            return ("not", primary())
        if kind == "op" and v == "(":
            take()
            e = or_expr()
            k2, v2 = take()
            if (k2, v2) != ("op", ")"):
                raise ValueError(f"expected ')' in {s!r}")
            node = e
        elif kind == "id":
            take()
            node = ("var", v)
        elif kind == "const":
            take()
            node = ("const", v)
        else:
            raise ValueError(f"unexpected token {v!r} in {s!r}")
        while peek() == ("op", "'"):
            take()
            node = ("not", node)
        return node

    def starts_primary():
        kind, v = peek()
        return kind in ("id", "const") or (kind == "op" and v in ("(", "!"))

    def and_expr():
        node = xor_expr()
        while True:
            kind, v = peek()
            if kind == "op" and v in ("*", "&"):
                take()
                node = ("and", node, xor_expr())
            elif starts_primary():          # juxtaposition is AND
                node = ("and", node, xor_expr())
            else:
                return node

    def xor_expr():
        node = primary()
        while peek() == ("op", "^"):
            take()
            node = ("xor", node, primary())
        return node

    def or_expr():
        node = and_expr()
        while True:
            kind, v = peek()
            if kind == "op" and v in ("+", "|"):
                take()
                node = ("or", node, and_expr())
            else:
                return node

    e = or_expr()
    if pos != len(toks):
        raise ValueError(f"trailing tokens in {s!r}: {toks[pos:]}")
    return e


def eval_expr(e, env):
    k = e[0]
    if k == "var":
        return env[e[1]]
    if k == "const":
        return e[1]
    if k == "not":
        return 1 - eval_expr(e[1], env)
    a, b = eval_expr(e[1], env), eval_expr(e[2], env)
    if k == "and":
        return a & b
    if k == "or":
        return a | b
    return a ^ b


def expr_vars(e, acc=None):
    acc = [] if acc is None else acc
    if e[0] == "var":
        if e[1] not in acc:
            acc.append(e[1])
    elif e[0] != "const":
        for sub in e[1:]:
            expr_vars(sub, acc)
    return acc


# --------------------------------------------------------------------------
# liberty groups
# --------------------------------------------------------------------------

def _strip_comments(text):
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    return re.sub(r"\\\n", " ", text)


def _find_block(text, start):
    """Index just past the '}' matching the '{' at or after `start`."""
    i = text.index("{", start)
    depth = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        elif c == '"':
            i = text.index('"', i + 1)
        i += 1
    raise ValueError("unbalanced braces")


_ATTR = re.compile(r'(\w+)\s*:\s*("([^"]*)"|[^;]*)\s*;')


def _attrs(body):
    """Simple attributes of a group body, skipping nested groups."""
    out = {}
    depth = 0
    flat = []
    for c in body:
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
        elif depth == 0:
            flat.append(c)
    for m in _ATTR.finditer("".join(flat)):
        out[m.group(1)] = m.group(3) if m.group(3) is not None else m.group(2).strip()
    return out


def _depths(body):
    """Brace depth at every position of body (quoted strings skipped)."""
    d = [0] * (len(body) + 1)
    depth = 0
    i = 0
    n = len(body)
    while i < n:
        c = body[i]
        d[i] = depth
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
        elif c == '"':
            j = body.find('"', i + 1)
            j = n - 1 if j < 0 else j
            for k in range(i, j + 1):
                d[k] = depth
            i = j
        i += 1
    d[n] = depth
    return d


def _groups(body, kind):
    """(args, body) of every direct child group `kind (args) { ... }` (groups
    nested deeper, e.g. the ff of a scan cell's test_cell, are not returned)."""
    out = []
    pat = re.compile(r"\b" + kind + r"\s*\(([^)]*)\)\s*\{")
    depth = _depths(body)
    pos = 0
    while True:
        m = pat.search(body, pos)
        if not m:
            return out
        end = _find_block(body, m.start())
        if depth[m.start()] == 0:
            out.append((m.group(1).strip().strip('"'), body[m.end():end - 1]))
        pos = end


def read_cells(path, wanted=None):
    """{cell_name: {"pins": {pin: "input"|"output"}, "functions": {pin: tree},
    "ff": None | {"state": (IQ, IQN), "next_state": tree, "clocked_on": tree,
    "clear": tree|None, "preset": tree|None}}} for the cells in `wanted`
    (all cells when None)."""
    text = _strip_comments(open(path).read())
    cells = {}
    pat = re.compile(r"\bcell\s*\(\s*\"?([A-Za-z0-9_]+)\"?\s*\)\s*\{")
    pos = 0
    while True:
        m = pat.search(text, pos)
        if not m:
            break
        end = _find_block(text, m.start())
        name = m.group(1)
        pos = end
        if wanted is not None and name not in wanted:
            continue
        body = text[m.end():end - 1]
        pins, funcs = {}, {}
        for pname, pbody in _groups(body, "pin"):
            a = _attrs(pbody)
            pins[pname] = a.get("direction", "").strip('"')
            if "function" in a:
                funcs[pname] = parse_expr(a["function"])
        ff = None
        ffs = _groups(body, "ff")
        if ffs:
            args, fbody = ffs[0]
            a = _attrs(fbody)
            ff = {
                "state": tuple(x.strip().strip('"') for x in args.split(",")),
                "next_state": parse_expr(a["next_state"]),
                "clocked_on": parse_expr(a["clocked_on"]),
                "clear": parse_expr(a["clear"]) if "clear" in a else None,
                "preset": parse_expr(a["preset"]) if "preset" in a else None,
            }
        cells[name] = {"pins": pins, "functions": funcs, "ff": ff, "latch": bool(_groups(body, "latch"))}
    return cells
