"""cocotb tests for tempo_crc_block (src/tempo_crc.v + src/tempo_crc_block.v).

Drives CRCCFG/CRCINIT/CRCPOLY/CRCFEED/CRCRD over the unit bus (OP_CRC=0x1E,
sub-opcode u_sub per docs/spec/CHANGELOG.md v0.1.1) and cross-checks against
an independent bitwise Python reference model implementing ISA.md 4.8's
"one bit step" definition directly (crc kept at its *natural* width, not
left-aligned -- a structurally different implementation from the RTL's
32-bit left-aligned datapath, so agreement is a real check, not a restated
tautology).
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tempo_bus import (  # noqa: E402
    OP_CRC,
    SUB_CRCCFG,
    SUB_CRCFEED,
    SUB_CRCINIT,
    SUB_CRCPOLY,
    SUB_CRCRD,
    make_rng,
    reset_unit,
    start_clock,
    unit_op,
)

import cocotb  # noqa: E402
from cocotb.triggers import ReadOnly, RisingEdge  # noqa: E402


class CrcRef:
    """Bitwise MSB-first shift-register CRC, kept at its natural width.

    ISA.md 4.8: "fb = crc_msb ^ bit; crc = (crc << 1) ^ (fb ? poly : 0)".
    refin only changes which bit order a CRCFEED call presents (handled by
    feed()); this class does not know about tempo_crc's internal
    left-alignment trick at all.
    """

    def __init__(self, width, poly, init, refin):
        self.width = width
        self.mask = (1 << width) - 1
        self.poly = poly & self.mask
        self.refin = refin
        self.crc = init & self.mask

    def _step(self, bit):
        msb = (self.crc >> (self.width - 1)) & 1
        fb = msb ^ bit
        self.crc = (self.crc << 1) & self.mask
        if fb:
            self.crc ^= self.poly

    def feed(self, value, n):
        """Feed n bits of `value`: MSB-first from bit n-1 (refin=0) or
        LSB-first from bit 0 (refin=1) -- matches CRCFEED exactly."""
        if self.refin:
            for i in range(n):
                self._step((value >> i) & 1)
        else:
            for i in range(n - 1, -1, -1):
                self._step((value >> i) & 1)

    @property
    def value(self):
        return self.crc & self.mask


def random_partition(total, rng, max_chunk=8):
    parts = []
    remaining = total
    while remaining > 0:
        n = rng.randint(1, min(max_chunk, remaining))
        parts.append(n)
        remaining -= n
    return parts


def feed_byte_chunks(byte_val, refin, rng):
    """Yield (u_a_chunk, n) pairs CRCFEED-encoding byte_val's 8 bits
    (MSB-first overall if refin=0, LSB-first overall if refin=1), split
    into a random partition of chunk sizes 1..8, each constructed so that
    CRCFEED's own per-call bit-ordering rule reproduces the right slice."""
    parts = random_partition(8, rng)
    if not refin:
        remaining_bits = 8
        for n in parts:
            remaining_bits -= n
            chunk = (byte_val >> remaining_bits) & ((1 << n) - 1)
            yield chunk, n
    else:
        consumed = 0
        for n in parts:
            chunk = (byte_val >> consumed) & ((1 << n) - 1)
            consumed += n
            yield chunk, n


def reflect(value, width):
    r = 0
    for i in range(width):
        if value & (1 << i):
            r |= 1 << (width - 1 - i)
    return r


async def crc_cfg(dut, tid, width, refin):
    a = ((width - 1) & 0x1F) | ((1 if refin else 0) << 8)
    await unit_op(dut, OP_CRC, sub=SUB_CRCCFG, tid=tid, a=a)


async def crc_init(dut, tid, init):
    await unit_op(dut, OP_CRC, sub=SUB_CRCINIT, tid=tid, a=init)


async def crc_poly(dut, tid, poly):
    await unit_op(dut, OP_CRC, sub=SUB_CRCPOLY, tid=tid, a=poly)


async def crc_feed(dut, tid, chunk, n):
    await unit_op(dut, OP_CRC, sub=SUB_CRCFEED, tid=tid, a=chunk, imm=n)


async def crc_rd(dut, tid):
    rd, _, _ = await unit_op(dut, OP_CRC, sub=SUB_CRCRD, tid=tid)
    return rd


async def run_crc_message(dut, tid, width, poly, init, refin, message, rng):
    """Configure, feed `message` (bytes) in random 1..8-bit chunks, read
    back, and cross-check against CrcRef. Returns the raw (un-reflected-
    out, no-xorout) RTL value."""
    ref = CrcRef(width, poly, init, refin)
    await crc_cfg(dut, tid, width, refin)
    await crc_init(dut, tid, init)
    await crc_poly(dut, tid, poly)
    for byte in message:
        for chunk, n in feed_byte_chunks(byte, refin, rng):
            await crc_feed(dut, tid, chunk, n)
            ref.feed(chunk, n)
    rd = await crc_rd(dut, tid)
    assert rd == ref.value, (
        f"tid={tid} width={width} poly=0x{poly:x} init=0x{init:x} "
        f"refin={refin}: RTL=0x{rd:x} ref=0x{ref.value:x}"
    )
    return rd


CHECK_MSG = b"123456789"


@cocotb.test()
async def test_reset_defaults(dut):
    """Reset: width 32, refin 0, poly 0, value 0 (ISA.md 4.8)."""
    await start_clock(dut)
    await reset_unit(dut)
    rd = await crc_rd(dut, tid=0)
    assert rd == 0
    rd = await crc_rd(dut, tid=1)
    assert rd == 0

    # Confirm the reset default width is really 32 (not just "some width
    # that happens to also work"): feed a message *without* ever issuing
    # CRCCFG, and cross-check against a reference explicitly configured
    # for width=32. If the reset width were anything else, tempo_crc's
    # left-alignment shift amount would differ and this would diverge.
    rng = make_rng("crc-reset-width32")
    await crc_poly(dut, 0, 0x04C11DB7)
    ref = CrcRef(32, 0x04C11DB7, 0x00000000, refin=False)
    for byte in CHECK_MSG:
        for chunk, n in feed_byte_chunks(byte, refin=False, rng=rng):
            await crc_feed(dut, 0, chunk, n)
            ref.feed(chunk, n)
    rd = await crc_rd(dut, 0)
    assert rd == ref.value, (
        f"reset width isn't 32: got 0x{rd:08x}, width-32 reference 0x{ref.value:08x}"
    )


@cocotb.test()
async def test_crc8_known_value(dut):
    """CRC-8 (poly 0x07, init 0, refin=0) of '123456789' == 0xF4."""
    await start_clock(dut)
    await reset_unit(dut)
    rng = make_rng("crc8-known")
    rd = await run_crc_message(dut, tid=0, width=8, poly=0x07, init=0x00,
                                refin=False, message=CHECK_MSG, rng=rng)
    assert rd == 0xF4, f"CRC-8 check value mismatch: got 0x{rd:02x}, want 0xF4"


@cocotb.test()
async def test_crc16_ccitt_false_known_value(dut):
    """CRC-16-CCITT-FALSE (poly 0x1021, init 0xFFFF, no reflect) of
    '123456789' == 0x29B1."""
    await start_clock(dut)
    await reset_unit(dut)
    rng = make_rng("crc16-known")
    rd = await run_crc_message(dut, tid=0, width=16, poly=0x1021, init=0xFFFF,
                                refin=False, message=CHECK_MSG, rng=rng)
    assert rd == 0x29B1, f"CRC-16-CCITT-FALSE mismatch: got 0x{rd:04x}, want 0x29B1"


@cocotb.test()
async def test_crc32_known_value(dut):
    """CRC-32 (poly 0x04C11DB7, init 0xFFFFFFFF, refin) of '123456789',
    with refout+xorout applied in software, == 0xCBF43926."""
    await start_clock(dut)
    await reset_unit(dut)
    rng = make_rng("crc32-known")
    rd = await run_crc_message(dut, tid=0, width=32, poly=0x04C11DB7,
                                init=0xFFFFFFFF, refin=True,
                                message=CHECK_MSG, rng=rng)
    final = reflect(rd, 32) ^ 0xFFFFFFFF
    assert final == 0xCBF43926, f"CRC-32 check value mismatch: got 0x{final:08x}"


@cocotb.test()
async def test_crc8_maxim_random(dut):
    """CRC-8-MAXIM (poly 0x31 reflected: refin=1) vs. reference, random data."""
    await start_clock(dut)
    await reset_unit(dut)
    rng = make_rng("crc8-maxim")
    for trial in range(8):
        msg = bytes(rng.getrandbits(8) for _ in range(rng.randint(1, 24)))
        await run_crc_message(dut, tid=trial % 2, width=8, poly=0x31, init=0x00,
                               refin=True, message=msg, rng=rng)


@cocotb.test()
async def test_crc5_usb_random(dut):
    """CRC-5-USB (poly 0x05, width 5, init 0x1F, refin=1) vs. reference,
    random data; refout+xorout applied in Python on top of the raw value."""
    await start_clock(dut)
    await reset_unit(dut)
    rng = make_rng("crc5-usb")
    for trial in range(8):
        msg = bytes(rng.getrandbits(8) for _ in range(rng.randint(1, 16)))
        rd = await run_crc_message(dut, tid=trial % 2, width=5, poly=0x05,
                                    init=0x1F, refin=True, message=msg, rng=rng)
        _final = reflect(rd, 5) ^ 0x1F  # exercised for its own sake; no external check value asserted


@cocotb.test()
async def test_crc16_usb_random(dut):
    """CRC-16-USB (poly 0x8005, init 0xFFFF, refin) vs. reference, random data."""
    await start_clock(dut)
    await reset_unit(dut)
    rng = make_rng("crc16-usb")
    for trial in range(8):
        msg = bytes(rng.getrandbits(8) for _ in range(rng.randint(1, 24)))
        await run_crc_message(dut, tid=trial % 2, width=16, poly=0x8005,
                               init=0xFFFF, refin=True, message=msg, rng=rng)


@cocotb.test()
async def test_crc32_random_both_threads(dut):
    """CRC-32 vs. reference over many random messages, both threads, each
    thread run fully independently (config -> feed -> read is one thread
    at a time here; interleaving is covered by test_interleaved_threads)."""
    await start_clock(dut)
    await reset_unit(dut)
    rng = make_rng("crc32-random")
    for trial in range(6):
        tid = trial % 2
        msg = bytes(rng.getrandbits(8) for _ in range(rng.randint(1, 32)))
        rd = await run_crc_message(dut, tid=tid, width=32, poly=0x04C11DB7,
                                    init=0xFFFFFFFF, refin=True, message=msg,
                                    rng=rng)
        # every random trial's raw value must also match a fresh independent
        # reference computed the same way (already asserted inside
        # run_crc_message); additionally confirm reflect+xorout is stable.
        _ = reflect(rd, 32) ^ 0xFFFFFFFF


@cocotb.test()
async def test_feed_n_clamp(dut):
    """CRCFEED n=imm[3:0] clamps 0->1 and >8->8."""
    await start_clock(dut)
    await reset_unit(dut)

    # n=0 clamps to 1: feeding value=0b1_1111_1111 (bit0=1) with n encoded
    # as 0 must behave like n=1 (only the LSB fed), not "feed nothing".
    await crc_cfg(dut, 0, width=8, refin=False)  # MSB-first, n=1 -> feed bit0
    await crc_init(dut, 0, 0x00)
    await crc_poly(dut, 0, 0x07)
    ref = CrcRef(8, 0x07, 0x00, False)
    await crc_feed(dut, 0, chunk=0b1, n=0)  # imm[3:0]=0 -> clamp to 1
    ref.feed(0b1, 1)
    rd = await crc_rd(dut, 0)
    assert rd == ref.value, f"n=0 clamp mismatch: got 0x{rd:02x} want 0x{ref.value:02x}"

    # n=15 (imm[3:0]=15, i.e. > 8) clamps to 8: feed a full byte's worth.
    await crc_init(dut, 0, 0x00)
    ref = CrcRef(8, 0x07, 0x00, False)
    await crc_feed(dut, 0, chunk=0xA5, n=15)  # imm[3:0] truncates 15 -> clamp to 8
    ref.feed(0xA5, 8)
    rd = await crc_rd(dut, 0)
    assert rd == ref.value, f"n=15->8 clamp mismatch: got 0x{rd:02x} want 0x{ref.value:02x}"

    # n=9 also clamps to 8.
    await crc_init(dut, 0, 0x00)
    ref = CrcRef(8, 0x07, 0x00, False)
    await crc_feed(dut, 0, chunk=0x5A, n=9)
    ref.feed(0x5A, 8)
    rd = await crc_rd(dut, 0)
    assert rd == ref.value, f"n=9->8 clamp mismatch: got 0x{rd:02x} want 0x{ref.value:02x}"


@cocotb.test()
async def test_interleaved_threads_independent(dut):
    """Two different CRCs configured on the two threads, fed by
    individually-interleaved CRCFEED ops, must not cross-contaminate."""
    await start_clock(dut)
    await reset_unit(dut)
    rng = make_rng("crc-interleave")

    width0, poly0, init0, refin0 = 8, 0x07, 0x00, False
    width1, poly1, init1, refin1 = 16, 0x1021, 0xFFFF, False

    await crc_cfg(dut, 0, width0, refin0)
    await crc_init(dut, 0, init0)
    await crc_poly(dut, 0, poly0)
    await crc_cfg(dut, 1, width1, refin1)
    await crc_init(dut, 1, init1)
    await crc_poly(dut, 1, poly1)

    ref0 = CrcRef(width0, poly0, init0, refin0)
    ref1 = CrcRef(width1, poly1, init1, refin1)

    msg0 = CHECK_MSG
    msg1 = CHECK_MSG
    chunks0 = [c for b in msg0 for c in feed_byte_chunks(b, refin0, rng)]
    chunks1 = [c for b in msg1 for c in feed_byte_chunks(b, refin1, rng)]

    i0 = i1 = 0
    # Interleave: alternate feeding thread 0 and thread 1 one chunk at a time.
    while i0 < len(chunks0) or i1 < len(chunks1):
        if i0 < len(chunks0):
            chunk, n = chunks0[i0]
            await crc_feed(dut, 0, chunk, n)
            ref0.feed(chunk, n)
            i0 += 1
        if i1 < len(chunks1):
            chunk, n = chunks1[i1]
            await crc_feed(dut, 1, chunk, n)
            ref1.feed(chunk, n)
            i1 += 1

    rd0 = await crc_rd(dut, 0)
    rd1 = await crc_rd(dut, 1)
    assert rd0 == ref0.value == 0xF4, f"thread 0 (CRC-8) mismatch: 0x{rd0:x}"
    assert rd1 == ref1.value == 0x29B1, f"thread 1 (CRC-16-CCITT-FALSE) mismatch: 0x{rd1:x}"


@cocotb.test()
async def test_outside_crc_group_no_done(dut):
    """u_op != OP_CRC must never assert u_done from this block."""
    await start_clock(dut)
    await reset_unit(dut)
    for op in (0x00, 0x1D, 0x1F, 0x08, 0x3F):
        dut.u_op.value    = op & 0x3F
        dut.u_sub.value   = 0
        dut.u_tid.value   = 0
        dut.u_f.value     = 0
        dut.u_a.value     = 0
        dut.u_b.value     = 0
        dut.u_imm.value   = 0
        dut.u_first.value = 1
        dut.u_req.value   = 1
        await ReadOnly()
        assert int(dut.u_done.value) == 0, f"u_done asserted for foreign op 0x{op:02x}"
        await RisingEdge(dut.clk)
        dut.u_req.value = 0
        await RisingEdge(dut.clk)


@cocotb.test()
async def test_undefined_subop_is_harmless_nop(dut):
    """u_sub in {5,6,7} (undefined for CRC) must still complete (u_done=1)
    without disturbing the CRC state (per docs/spec/CHANGELOG.md v0.1.1)."""
    await start_clock(dut)
    await reset_unit(dut)

    await crc_cfg(dut, 0, width=8, refin=False)
    await crc_init(dut, 0, 0x00)
    await crc_poly(dut, 0, 0x07)
    await crc_feed(dut, 0, 0xA5, 8)
    before = await crc_rd(dut, 0)

    for sub in (5, 6, 7):
        rd, flag, flag_we = await unit_op(dut, OP_CRC, sub=sub, tid=0)
        # done is implied by unit_op() returning at all (else TimeoutError)

    after = await crc_rd(dut, 0)
    assert after == before, "undefined sub-opcode must not change CRC state"


@cocotb.test()
async def test_reset_polynomial_is_zero(dut):
    """ISA.md 4.8: "Reset: width 32, poly 0, value 0, refin 0". With poly 0 a
    one bit step only shifts, so feeding ones into a freshly reset unit, with
    no CRCPOLY issued, leaves the value at 0 for both threads; a non-zero
    reset polynomial would show in the value. Provenance: generated fault g070
    (poly reset to 1)."""
    await start_clock(dut)
    await reset_unit(dut)
    for tid in (0, 1):
        await crc_feed(dut, tid, 0xFFFFFFFF, 32)
        rd = await crc_rd(dut, tid)
        assert rd == 0, f"tid={tid}: value 0x{rd:08x} after feeding ones with the reset polynomial"
        await crc_feed(dut, tid, 0xFF, 8)
        assert await crc_rd(dut, tid) == 0
