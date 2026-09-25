"""Encode/decode round-trip tests for every mnemonic and f-bit variant in
isa.py's opcode table, plus register aliases and the group-opcode
(SER/CRC/SYS) and illegal-opcode paths."""

import random

import pytest

from tools.tempo import isa


def _random_operands(d: isa.InstrDef, rng: random.Random):
    ops = {}
    for name in d.operand_names:
        if name in ("rd", "rs", "rt"):
            ops[name] = rng.randint(0, 7)
        elif name == "u":
            ops[name] = rng.randint(0, 1)
        elif name == "off":
            if d.imm_kind == "bbs":
                ops[name] = rng.choice([-1024, -1, 0, 1023])
            else:
                ops[name] = rng.choice([-32768, -1, 0, 5, 32767])
        elif name == "target":
            ops[name] = rng.randint(0, isa.MEM_WORDS - 1)
        elif name == "pos":
            ops[name] = rng.randint(0, 31)
        elif name == "width":
            ops[name] = rng.randint(1, 32)
        elif name == "bit":
            ops[name] = rng.randint(0, 31)
        elif name == "pin":
            ops[name] = rng.randint(0, 31)
        elif name == "cond":
            ops[name] = rng.randint(0, 3)
        elif name == "enable":
            ops[name] = rng.randint(0, 1)
        elif name == "nbits":
            ops[name] = rng.randint(1, 32)
        elif name == "n":
            ops[name] = rng.randint(1, 8)
        elif name == "shamt":
            ops[name] = rng.randint(0, 31)
        elif name in ("imm", "mask"):
            if d.imm_kind == "simm16":
                ops[name] = rng.randint(-32768, 32767)
            elif d.imm_kind == "uimm16":
                ops[name] = rng.randint(0, 65535)
            elif d.imm_kind == "uimm8":
                ops[name] = rng.randint(0, 255)
            elif d.imm_kind == "uimm5":
                ops[name] = rng.randint(0, 31)
            else:
                ops[name] = 0
        else:
            raise AssertionError(f"unhandled operand name {name!r}")
    return ops


@pytest.mark.parametrize("d", list(isa.OPCODE_TABLE), ids=lambda d: d.mnemonic)
def test_round_trip_random(d):
    rng = random.Random(f"seed-{d.mnemonic}")
    for _ in range(20):
        ops = _random_operands(d, rng)
        word = isa.encode(d.mnemonic, **ops)
        assert 0 <= word <= 0xFFFFFFFF
        dec = isa.decode(word)
        assert dec.mnemonic == d.mnemonic, (d.mnemonic, ops, dec)
        assert not dec.illegal
        for name, value in ops.items():
            assert dec.operands[name] == value, (d.mnemonic, name, ops, dec.operands)


def test_mnemonic_count():
    # 57 "core" opcodes (0x00-0x3F minus MOV, which is a pure pseudo) plus
    # OUTPB/OUTTB (f=1 broadcast variants of OUTP/OUTT, ISA.md v0.1.2) plus
    # the 19 SER/CRC/SYS group members (see the GROUP_OPCODES note in isa.py).
    assert len(isa.OPCODE_TABLE) == 85


def test_register_aliases():
    assert isa.REGISTERS["zero"] == 0
    assert isa.REGISTERS["lr"] == 7
    for i in range(8):
        assert isa.REGISTERS[f"r{i}"] == i
    assert isa.resolve_register("r3") == 3
    assert isa.resolve_register("ZERO") == 0
    assert isa.resolve_register(5) == 5
    with pytest.raises(isa.EncodeError):
        isa.resolve_register("r8")
    with pytest.raises(isa.EncodeError):
        isa.resolve_register("bogus")


def test_encode_unknown_mnemonic():
    with pytest.raises(isa.EncodeError):
        isa.encode("NOSUCH", rd=1)


def test_encode_missing_and_extra_operands():
    with pytest.raises(isa.EncodeError):
        isa.encode("ADD", rd=1, rs=2)  # missing rt
    with pytest.raises(isa.EncodeError):
        isa.encode("ADD", rd=1, rs=2, rt=3, extra=4)


@pytest.mark.parametrize(
    "mnemonic,kwargs",
    [
        ("ADDI", dict(rd=1, rs=0, imm=32768)),
        ("ADDI", dict(rd=1, rs=0, imm=-32769)),
        ("ANDI", dict(rd=1, rs=0, imm=-1)),
        ("ANDI", dict(rd=1, rs=0, imm=65536)),
        ("HALT", dict(imm=256)),
        ("SIGSET", dict(mask=256)),
        ("SEXT", dict(rd=1, rs=2, bit=32)),
        ("BFE", dict(rd=1, rs=2, pos=32, width=8)),
        ("BFE", dict(rd=1, rs=2, pos=0, width=33)),
        ("BFE", dict(rd=1, rs=2, pos=0, width=0)),
        ("BBS", dict(rs=1, bit=0, off=1024)),
        ("BBS", dict(rs=1, bit=0, off=-1025)),
        ("BBS", dict(rs=1, bit=32, off=0)),
        ("J", dict(target=isa.MEM_WORDS)),
        ("J", dict(target=-1)),
        ("SOUT", dict(u=0, rs=1, nbits=0)),
        ("SOUT", dict(u=0, rs=1, nbits=33)),
        ("SOUT", dict(u=2, rs=1, nbits=8)),
        ("CRCFEED", dict(rs=1, n=0)),
        ("CRCFEED", dict(rs=1, n=9)),
        ("WATCH", dict(pin=32, cond=0, enable=0)),
        ("WATCH", dict(pin=0, cond=4, enable=0)),
        ("WATCH", dict(pin=0, cond=0, enable=2)),
    ],
)
def test_encode_out_of_range_rejected(mnemonic, kwargs):
    with pytest.raises(isa.EncodeError):
        isa.encode(mnemonic, **kwargs)


def test_decode_undefined_opcode_is_illegal_nop():
    for op in (0x0F, 0x1B, 0x1C, 0x2F):
        d = isa.decode(op << 26)
        assert d.illegal
        assert d.mnemonic == "NOP"


def test_decode_undefined_sub_opcode_is_illegal():
    # ISA.md: undefined sub-opcodes 0x1D.7, 0x1E.5-7, 0x1F.7 are illegal.
    for op, subs in ((isa.SER_OP, [7]), (isa.CRC_OP, [5, 6, 7]), (isa.SYS_OP, [7])):
        for sub in subs:
            word = (op << 26) | (sub << 17)
            d = isa.decode(word)
            assert d.illegal, (op, sub)


# the defined pairs: the RTL reads f only for these (tempo_core.v:310, tempo_tio.v:175-183, 229,
# 455-459, tempo_sys.v:167, 199, 215, 226) and as SER's unit select (tempo_ser_block.v:49-50)
F_PAIRS = {("BTO", "BNTO"), ("OUTP", "OUTPB"), ("OUTT", "OUTTB"), ("SETP", "SETPT"), ("CLRP", "CLRPT"),
           ("PUSH", "PUSHNB"), ("POP", "POPNB"), ("WAITSIG", "WAITSIGC"), ("RDSTAT", "RDSTATC")}


def test_f_ignored_outside_the_pairs():
    # Every mnemonic outside the pairs and SER (f = the unit) ignores f on the RTL (VERIFICATION.md
    # section 8, findings 25 and 26): it decodes with either f to itself, with the same operands, and
    # encode() writes f = 0.
    paired = {m for p in F_PAIRS for m in p}
    ignored = [d for d in isa.OPCODE_TABLE if d.mnemonic not in paired and d.opcode != isa.SER_OP]
    assert len(ignored) == 60           # the 55 of finding 26 and the five CRC members (25)
    for d in ignored:
        assert d.f_value is None, d.mnemonic
        rt = d.sub if d.sub is not None else 3
        word = (d.opcode << 26) | (5 << 23) | (3 << 20) | (rt << 17) | 0x0024
        a, b = isa.decode(word), isa.decode(word | (1 << 16))
        assert not a.illegal and not b.illegal, d.mnemonic
        assert (a.mnemonic, a.operands) == (b.mnemonic, b.operands) == (d.mnemonic, a.operands)
    for mn in ("CRCFEED", "ADD", "HALT", "SIGSET"):
        d = isa.BY_MNEMONIC[mn]
        ops = {n: 1 for n in d.operand_names}
        assert (isa.encode(mn, **ops) >> 16) & 1 == 0, mn


def test_f_selects_only_in_the_pairs():
    got = {}
    for d in isa.OPCODE_TABLE:
        if d.f_value is not None:
            got.setdefault((d.opcode, d.sub), {})[d.f_value] = d.mnemonic
    assert {(v[0], v[1]) for v in got.values()} == F_PAIRS


def test_group_opcodes_share_op_but_differ_by_sub():
    scfg = isa.encode("SCFG", u=0, rs=1)
    crccfg = isa.encode("CRCCFG", rs=1)
    push = isa.encode("PUSH", rs=1)
    assert (scfg >> 26) & 0x3F == isa.SER_OP
    assert (crccfg >> 26) & 0x3F == isa.CRC_OP
    assert (push >> 26) & 0x3F == isa.SYS_OP
    assert isa.decode(scfg).mnemonic == "SCFG"
    assert isa.decode(crccfg).mnemonic == "CRCCFG"
    assert isa.decode(push).mnemonic == "PUSH"


def test_f_variants_share_opcode_distinguished_by_f():
    for a, b, op in (("BTO", "BNTO", 0x2B), ("SETP", "SETPT", 0x38),
                     ("CLRP", "CLRPT", 0x39), ("OUTP", "OUTPB", 0x36),
                     ("OUTT", "OUTTB", 0x37)):
        da, db = isa.BY_MNEMONIC[a], isa.BY_MNEMONIC[b]
        assert da.opcode == db.opcode == op
        assert {da.f_value, db.f_value} == {0, 1}


def test_mov_is_pseudo_not_a_real_opcode():
    assert "MOV" not in isa.BY_MNEMONIC
    d = isa.decode(0x0F << 26)
    assert d.illegal  # 0x0F is genuinely undefined hardware-side


def test_outpb_outtb_present():
    assert isa.BY_MNEMONIC["OUTPB"].operand_names == ("rs", "mask")
    assert isa.BY_MNEMONIC["OUTTB"].operand_names == ("rs", "rt", "mask")


def test_waitp_enable_bit_unused_matches_watch_layout():
    # WAITP's packed layout must match WATCH's (enable forced 0, matching
    # the "fields not used are 0" convention -- see isa.py's _pack_waitp).
    w1 = isa.encode_raw("WAITP", 0x05, rd=1, rs=2)   # pin=5, cond=0
    w2 = isa.encode("WAITP", rd=1, rs=2, pin=5, cond=0)
    assert w1 == w2
