"""lanes.fastasm must give tools.tempo.asm's words exactly (or raise
Unsupported) for everything the co-simulation generator emits, and must never
return words where the reference assembler raises.

LANES_FASTASM_N=100000 runs the slow check over that many seeds per thread mode."""
import os
import random

import pytest

import lanes.paths  # noqa: F401
from lanes import fastasm as F
from tools.tempo import asm as tasm
from cosim.gen import Gen, ALL_OPS, FIFO_DEPTH, gen_kwargs
from cosim.common import make_program, T1_ORG


def _sources(seed, length=60, ops=ALL_OPS, h2c=3, stim=True, threads=2):
    """The thread sources make_program builds (cosim.common.make_program)."""
    ops = set(ops)
    if threads == 1:
        return Gen(seed, length, h2c_words=h2c, phase_exact=True, stim=stim, **gen_kwargs(ops)).generate(), None
    ops0 = ops - {"ser_slave"}
    if seed % 2 == 0:
        n0 = random.Random(seed ^ 0xF1F0).randint(0, h2c)
        fifo0 = dict(fifo_quota=(n0, FIFO_DEPTH // 2))
        fifo1 = dict(fifo_quota=(h2c - n0, FIFO_DEPTH - FIFO_DEPTH // 2))
    else:
        fifo0 = fifo1 = dict(blocking_fifo=False)
    g0 = Gen(seed, length, h2c_words=h2c, phase_exact=True, label_prefix="L", ser_units=(0,), sig_bits=(0, 1, 2),
             handshake_bit=3, wait_bits=(7,), stim=stim, **fifo0, **gen_kwargs(ops0))
    g1 = Gen(seed ^ 0x7E1, max(8, length // 2), h2c_words=0, phase_exact=True, label_prefix="T1L", ser_units=(1,),
             sig_bits=(4, 5, 6), handshake_bit=7, wait_bits=(3,), stim=stim, **fifo1, **gen_kwargs(ops0))
    return g0.generate(), g1.generate()


def ref(text):
    """tools.tempo.asm.assemble, or the AsmError class when it fails."""
    try:
        return tasm.assemble(text)
    except tasm.AsmError:
        return tasm.AsmError


def fast(text):
    try:
        return F.assemble(text)
    except F.Unsupported:
        return F.Unsupported


def same(text, allow_unsupported=False):
    """fast == ref; Unsupported only where allowed or where ref fails."""
    r, f = ref(text), fast(text)
    if r is tasm.AsmError:
        assert f is F.Unsupported, text
    elif f is F.Unsupported:
        assert allow_unsupported, text
    else:
        assert f == r, text
    return r, f


def check_program(seed, length=60, ops=ALL_OPS, h2c=3, threads=2, stim=True):
    src0, src1 = _sources(seed, length, ops, h2c, stim, threads)
    if threads == 1:
        assert F.assemble(src0) == tasm.assemble(src0), seed
        return
    full = src0 + f"\n.org {T1_ORG:#x}\n" + src1
    r = ref(full)
    r0 = ref(src0)
    if r is tasm.AsmError or r0 is tasm.AsmError:
        with pytest.raises(F.Unsupported):
            F.assemble_two(src0, src1, T1_ORG)
        return
    words, n0 = F.assemble_two(src0, src1, T1_ORG)
    assert words == r and n0 == len(r0), seed
    assert F.assemble(full) == r, seed


# ------------------------------------------------------------ generator output

@pytest.mark.parametrize("threads", [1, 2])
def test_seeds_1_2000(threads):
    for seed in range(1, 2001):
        check_program(seed, 60, threads=threads)


def test_spread_of_lengths_h2c_ops():
    rng = random.Random(7)
    for i in range(400):
        ops = {o for o in ALL_OPS if rng.random() < 0.5}
        length = rng.randint(8, 400) if i % 4 == 0 else rng.randint(8, 200)
        check_program(rng.randint(1, 10**9), length, ops, rng.randint(0, 4), threads=rng.choice((1, 2)),
                      stim=rng.random() < 0.7)


def test_assemble_two_matches_make_program():
    for seed in (1, 2, 3, 10, 999, 123_456):
        src, words, _, _ = make_program(seed, 60, set(ALL_OPS), 3, 2, True)
        src0, src1 = src.split(f"\n.org {T1_ORG:#x}\n")
        w, n0 = F.assemble_two(src0, src1, T1_ORG)
        assert w == words
        assert n0 == len(tasm.assemble(src0))


@pytest.mark.slow
@pytest.mark.skipif(not os.environ.get("LANES_FASTASM_N"), reason="set LANES_FASTASM_N")
@pytest.mark.parametrize("threads", [1, 2])
def test_many_seeds(threads):
    for seed in range(1, int(os.environ["LANES_FASTASM_N"]) + 1):
        check_program(seed, 60, threads=threads)


# ------------------------------------------------------------ directed cases

LI_VALUES = [-0x80000001, -0x80000000, -32769, -32768, -1, 0, 1, 32767, 32768, 65535, 65536,
             0x7FFFFFFF, 0x80000000, 0xFFFFFFFF, 0x100000000]


def _li_forms(v):
    yield str(v)
    if v >= 0:
        yield hex(v)
        yield hex(v).upper().replace("0X", "0x")
        yield "0X" + format(v, "x")
        yield "+" + str(v)
    else:
        yield "-" + hex(-v)
        yield "- " + str(-v)
        yield "-\t" + hex(-v)


def test_li_boundaries():
    for v in LI_VALUES:
        for form in _li_forms(v):
            for rd in ("r1", "r7", "R3", "lr", "zero"):
                r, f = same(f"        li {rd}, {form}\n        nop\n")
                ok = -0x80000000 <= v <= 0xFFFFFFFF
                assert (r is not tasm.AsmError) == ok, (v, form)
                assert (f is not F.Unsupported) == ok, (v, form)


def test_immediate_boundaries():
    cases = {
        "addi r1, r2, {}": (-32769, -32768, -1, 0, 32767, 32768),
        "slti r1, r2, {}": (-32769, -32768, 32767, 32768),
        "sltiu r1, r2, {}": (-32769, -32768, 32767, 32768),
        "andi r1, r2, {}": (-1, 0, 65535, 65536),
        "ori r1, r2, {}": (-1, 0, 0xFFFF, 0x10000),
        "xori r1, r2, {}": (-1, 0, 0xFFFF, 0x10000),
        "lui r3, {}": (-1, 0, 0xFFFF, 0x10000),
        "slli r1, r2, {}": (-1, 0, 31, 32),
        "rori r1, r2, {}": (-1, 0, 31, 32),
        "sext r1, r2, {}": (-1, 0, 31, 32),
        "halt {}": (-1, 0, 255, 256),
        "sigset {}": (-1, 0, 255, 256),
        "irq {}": (0, 255, 256),
        "setp {}": (-1, 0, 65535, 65536),
        "outp r2, {}": (-1, 0, 65535, 65536),
        "outt r2, r3, {}": (-1, 0, 65535, 65536),
        "setpt r3, {}": (-1, 0, 65535, 65536),
        "waitt r4, {}": (-32769, -32768, 32767, 32768),
        "crcfeed r1, {}": (0, 1, 8, 9),
        "sout 1, r2, {}": (0, 1, 32, 33),
        "sin r2, 0, {}": (0, 1, 32, 33),
        "scfg {}, r2": (-1, 0, 1, 2),
        "sstop {}": (-1, 0, 1, 2),
        "sstat r1, {}": (0, 1, 2),
        "watch {}": (-1, 0, 0xFFFF, 0x10000),
        "watch {}, 3": (-1, 0, 31, 32),
        "watch 5, {}": (-1, 0, 3, 4),
        "watch 5, 1, {}": (-1, 0, 1, 2),
        "waitp r1, r2, {}": (-1, 0, 0xFFFF, 0x10000),
        "waitp r1, r2, 3, {}": (-1, 0, 3, 4),
        "bfe r1, r2, {}": (-1, 0, 0xFFFF, 0x10000),
        "bfe r1, r2, {}, 1": (-1, 0, 31, 32),
        "bfe r1, r2, 0, {}": (0, 1, 32, 33),
        "lw r1, [r2 + {}]": (0, 32767, 32768),
        "sw r1, [r2 - {}]": (0, 32768, 32769),
        "lb r1, {}(r2)": (-32769, -32768, 32767, 32768),
        ".word {}": (-0x80000001, -1, 0, 0xFFFFFFFF, 0x1FFFFFFFF),
        ".org {}": (-1, 0, 1023, 1024),
    }
    for fmt, vals in cases.items():
        for v in vals:
            same(f"        nop\n        {fmt.format(v)}\n        nop\n")


def test_all_generator_forms_and_pseudos():
    lines = """
        nop
        add r1, r2, r3
        sub r0, r6, r5
        brev r1, r2
        jalr r7, r3
        jr r7
        mov r1, r2
        not r3, r4
        neg r5, r6
        inc r1
        dec r2
        ret
        halt
        halt 7
        inp r1
        int r2, r3
        pincfg r4
        rdtime r5
        waitt r5
        waite r1, r0
        push r1
        pushnb r2
        pop r3
        popnb r4
        rdstat r5
        rdstatc r6
        crccfg r1
        crcinit r1
        crcpoly r1
        crcrd r2
        sstart 0, r0
        waitsig 3
        waitsigc 5
        sigclr 7
        outpb r1, 255
        outtb r1, r2, 3
        clrp 5
        clrpt r1, 5
        lw r1, [r5 + 392]
        lw r1, [ r5 ]
        sb r2, [r3 + 0x10]
        lb r2, (r3)
        sw r2, 8(r4)
        sw r2, [zero - 4]
        .word 0x12345678, -1, 0
        .WORD 5
    """
    same(lines)


def test_branches_and_labels():
    src = """
L0:
        beq r1, r2, L2
        bne r1, r2, L0
        blt r3, r4, L2
        bge r3, r4, L1
        bltu r5, r6, L2
        bgeu r5, r6, L0
        bbs r1, 31, L2
        bbc r1, 0, L0
        bz r1, L2
        bnz r1, L0
        b L1
        djnz r2, L1
        bto L2
        bnto L0
L1:     j L2
        jal L0
        jal r3, L1
        call L2
        li r1, (L0 >> 2)
        li r2, (L2 >> 2)
        li r3, L1
        li r4, (L1>>0)
        li r5, ( L2 >> 3 )
L2:     ret
L3: li r6, (L3 >> 2)
"""
    same(src)


def test_branch_offset_limits():
    # bbs: signed 11-bit word offset; memory is 1024 words, so the extremes
    # reachable are -1024 (last word to 0) and 1022 (0 to last word)
    same("L0:\n.org 1023\n        bbs r1, 3, L0\n")
    same("        bbc r1, 3, L9\n.org 1023\nL9:     nop\n")
    same("L0:\n.org 1023\n        beq r1, r2, L0\n")
    same("        bne r1, r2, L9\n.org 1023\nL9:     nop\n")
    same("        j L9\n.org 1023\nL9:     nop\n")
    same("L0:\n.org 1023\n        djnz r1, L0\n")


def test_org_layouts():
    same("        nop\n.org 0x200\n")                    # padding only up to the last word written
    same("        nop\n.org 5\n        nop\n")
    same(".org 5\n        nop\n.org 2\n        add r1, r2, r3\n        add r1, r2, r3\n")
    same(".org 5\n        nop\n.org 2\n        li r1, 0x12345678\n        li r1, 0x12345678\n        nop\n")
    same("L1: .org 7\n        j L1\n")
    same(".org 1023\n        nop\n")
    same(".org 1023\n        nop\n        nop\n")            # past the end of memory
    same("\n".join(["        nop"] * 1024) + "\n")
    same("\n".join(["        nop"] * 1025) + "\n")
    same("\n".join(["        li r1, 0x12345678"] * 512) + "\n")
    same("\n".join(["        li r1, 0x12345678"] * 512) + "\n        nop\n")
    same("")
    same("; only a comment\n\n")


def test_comments_and_whitespace():
    same("""; generated
        nop ; trailing
        add r1,r2,r3# hash comment
\tADD\tR1 ,  R2,R3
L1:nop
  L2 :  li r1 , -5  ; x
L3:
        Li r2,0X1f
        beq r1, r2, L1 ;; ;
        .word 0x80000000 # c
L4: ; a label with a comment only
""")


def test_label_errors():
    same("L1:\nL1:\n")
    same("L1: nop\nL1: nop\n")
    same("L1: li r1, (L1 >> 2)\nL1:\n")
    same("        beq r1, r2, L9\n")
    same("        li r1, (L9 >> 2)\n")
    same("        call L9\n")
    same("L1: .org 5000\n")


def test_other_errors():
    for line in ("wait 5", "foo r1", "add r1, r2", "add r1, r2, r3, r4", "add r1, r2, r8", "li r1",
                 "li r1, 1, 2", "nop 1", "ret r1", "halt 1, 2", ".org", ".word", ".word 1,", ".bogus 1",
                 "lw r1, r2", "lw r1, [5]", "lw r1, [r1 + ]", "sw r1", "j", "call", "beq r1, r2",
                 "sstart 2, r0", "li r1, 1_000", "add r1, r2, r3 extra", "L1 nop", "1L: nop", "li r1, 0x",
                 "li r1, 0b102"):
        same(f"        {line}\n")


def test_unsupported_input_raises():
    # valid for the reference assembler, outside the fast subset
    for text in ("        li r1, 1 + 2\n", "        li r1, 'a'\n", "        li r1, 0b101\n",
                 ".equ X, 5\n        li r1, X\n", "        .byte 1\n", "        .align 4\n",
                 '        .string "hi"\n', "        li r1, %lo(0x12345678)\n", "        addi r1, r2, L1\nL1:\n",
                 "        beq r1, r2, 8\n", "        li r1, ~0\n", "        nop \n", "        li r1, (L1 >> 2) + 1\nL1:\n"):
        r = ref(text)
        assert r is not tasm.AsmError, text
        with pytest.raises(F.Unsupported):
            F.assemble(text)


def test_assemble_two_errors_and_n0():
    ok0, ok1 = "        nop\nL1:     j L1\n", "T1: j T1\n"
    assert F.assemble_two(ok0, ok1) == (tasm.assemble(ok0 + "\n.org 0x200\n" + ok1), 2)
    assert F.assemble_two(ok0, ok1, 7) == (tasm.assemble(ok0 + "\n.org 0x7\n" + ok1), 2)
    # src0 alone references a src1 label: the joined text assembles, src0 alone does not
    with pytest.raises(F.Unsupported):
        F.assemble_two("        j T1\n", "T1: nop\n")
    with pytest.raises(F.Unsupported):          # label defined in both halves
        F.assemble_two("L1: nop\n", "L1: nop\n")
    with pytest.raises(F.Unsupported):
        F.assemble_two(ok0, ok1, 1024)
    # src0 overlapping the second origin: the reference overwrites, so do we
    long0 = "\n".join(["        li r1, 0x12345678"] * 5) + "\n"
    assert F.assemble_two(long0, "        nop\n", 3) == (tasm.assemble(long0 + "\n.org 0x3\n        nop\n"), 10)


def test_fuzzed_generator_lines():
    """Perturbed generator lines: never different words, never words where
    the reference fails."""
    rng = random.Random(11)
    muts = [lambda s: s.upper(), lambda s: s.replace(", ", ","), lambda s: s.replace(" ", "\t"),
            lambda s: s + " ; c", lambda s: s.replace("r", "R"), lambda s: s.replace("1", "9"),
            lambda s: s.replace("r", "r1"), lambda s: s.replace(",", ""), lambda s: s.replace("0x", "0X"),
            lambda s: s.replace(" ", ""), lambda s: s.replace("L", "l"), lambda s: s.replace("5", "-5"),
            lambda s: s.replace("]", ""), lambda s: s + ",", lambda s: s.replace("3", "33333")]
    for seed in range(1, 150):
        src0, src1 = _sources(seed)
        lines = (src0 + src1).splitlines()
        for _ in range(20):
            k = rng.randrange(len(lines))
            mutated = lines[:]
            mutated[k] = rng.choice(muts)(mutated[k])
            same("\n".join(mutated) + "\n", allow_unsupported=True)
