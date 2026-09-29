"""Shared helpers for tempo_ser_block cocotb unit tests (test/unit/ser).

Reuses test/unit/tempo_bus.py (OP_SER, unit_op, start_clock, reset_dut,
idle_unit_bus, make_rng) for the group-opcode unit-bus protocol, and adds
everything specific to the serializers: SER sub-opcode constants (not in
tempo_bus.py, which only has CRC/SYS's), the SCFG bit-field builder, a
Python mirror of the hardware's fixed-point timeline accumulator (used to
compute expected transition times bit-for-bit, not via floating point), TX
bit-order/line-coding reference functions, and a change-triggered
(time_q, value) monitor.

Timing convention (verified against the RTL and cross-checked against
ARCH.md sec 4.5's OUTT description, which documents the same rule for
POUT): every registered action in tempo_ser gated by
`signed(time_q - target) >= 0` becomes OBSERVABLE (readable from outside,
in lock-step with time_q) starting at time_q == target + 1, not at
time_q == target. `observed()` below applies that +1. See NOTES-ser.md S7.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tempo_bus import (  # noqa: E402
    OP_SER,
    idle_unit_bus,
    make_rng,
    reset_dut,
    start_clock,
    unit_op,
)

import cocotb  # noqa: E402
from cocotb.triggers import ReadOnly, RisingEdge  # noqa: E402

MASK32 = 0xFFFFFFFF
BIG_ATTEMPTS = 200_000  # blocking SOUT/SIN can legitimately wait ~1 word * period

# ------------------------------------------------------------- sub-opcodes
# Mirrors src/tempo_defs.vh SUB_S*; not in tempo_bus.py (SER-only).
SUB_SCFG   = 0
SUB_SPER   = 1
SUB_SSTART = 2
SUB_SOUT   = 3
SUB_SIN    = 4
SUB_SSTAT  = 5
SUB_SSTOP  = 6
SUB_UNDEF  = 7

# ------------------------------------------------------------ linecode enum
LC_NRZ       = 0
LC_NRZI      = 1
LC_MANCH     = 2
LC_MANCH_INV = 3

# --------------------------------------------------------- status word bits
ST_RX_VALID    = 0
ST_RX_OVERRUN  = 1
ST_TX_BUSY     = 2
ST_HOLD_FULL   = 3
ST_RUNNING     = 4
ST_TX_UNDERRUN = 5
ST_MANCH_VIOL  = 6


def stbit(status, bit):
    return (status >> bit) & 1


def st_tx_bits_left(status):
    return (status >> 8) & 0xFF


def st_rx_bits_left(status):
    return (status >> 16) & 0xFF


# ------------------------------------------------------------- cfg builder
def make_cfg(out_pin=0, in_pin=0, clk_pin=0, tx_en=0, rx_en=0, clk_src=0,
             clk_gen=0, cpol=0, cpha=0, msb_first=0, linecode=0, diff=0,
             idle=0):
    """SCFG word per ISA.md sec 4.7's bit table."""
    v = 0
    v |= (out_pin & 0x1F) << 0
    v |= (in_pin & 0x1F) << 5
    v |= (clk_pin & 0x1F) << 10
    v |= (tx_en & 1) << 15
    v |= (rx_en & 1) << 16
    v |= (clk_src & 1) << 17
    v |= (clk_gen & 1) << 18
    v |= (cpol & 1) << 19
    v |= (cpha & 1) << 20
    v |= (msb_first & 1) << 21
    v |= (linecode & 0x3) << 22
    v |= (diff & 1) << 24
    v |= (idle & 1) << 25
    return v


def make_period(period_int, period_frac):
    return ((period_int & 0xFFFFFF) << 8) | (period_frac & 0xFF)


def period_words(period_float):
    """Split a float cycles/bit value into (integer, frac_256) for
    make_period. Asserts the fraction is exactly representable in 1/256ths
    (true of every period used in this test suite: .0/.25/.5/.75 etc)."""
    integer = int(period_float)
    frac = period_float - integer
    frac_256 = round(frac * 256)
    assert abs(frac_256 - frac * 256) < 1e-9, f"{period_float} not exact in 24.8"
    return integer, frac_256


# ------------------------------------------------------- op-level wrappers
async def scfg(dut, unit, cfg_word):
    return await unit_op(dut, OP_SER, sub=SUB_SCFG, f=unit, a=cfg_word)


async def sper(dut, unit, period_word):
    return await unit_op(dut, OP_SER, sub=SUB_SPER, f=unit, a=period_word)


async def sstart(dut, unit, t0):
    return await unit_op(dut, OP_SER, sub=SUB_SSTART, f=unit, a=t0)


async def sstop(dut, unit):
    return await unit_op(dut, OP_SER, sub=SUB_SSTOP, f=unit)


async def sout(dut, unit, data, nbits_m1, max_attempts=BIG_ATTEMPTS):
    return await unit_op(dut, OP_SER, sub=SUB_SOUT, f=unit, a=data, imm=nbits_m1,
                          max_attempts=max_attempts)


async def sin(dut, unit, nbits_m1, max_attempts=BIG_ATTEMPTS):
    rd, _flag, _flag_we = await unit_op(dut, OP_SER, sub=SUB_SIN, f=unit,
                                         imm=nbits_m1, max_attempts=max_attempts)
    return rd


async def sstat(dut, unit):
    rd, _flag, _flag_we = await unit_op(dut, OP_SER, sub=SUB_SSTAT, f=unit)
    return rd


async def setup(dut, seed=None):
    """Start the clock, reset, and idle both the unit bus and pins_q."""
    rng = make_rng(seed) if seed is not None else None
    await start_clock(dut)
    idle_unit_bus(dut)
    dut.pins_q.value = 0
    await reset_dut(dut)
    return rng


# --------------------------------------------------- timeline accumulator
# Bit-exact mirror of tempo_ser.v's {t_next,frac} += period accumulator and
# its half/quarter/three-quarter offsets (adder + shifts only, no
# multiply/divide -- see src/tempo_ser.v comments).
def gen_boundaries(t0, period_int, period_frac, n):
    """T_k for k = 0..n-1 (ISA.md sec 4.7: T_k = t0 + floor(k*period))."""
    out = []
    t = t0 & MASK32
    frac = 0
    for _ in range(n):
        out.append(t)
        s = frac + period_frac
        carry = 1 if s > 0xFF else 0
        frac = s & 0xFF
        t = (t + period_int + carry) & MASK32
    return out


def half_offset(period_int, period_frac):
    reg = (period_int << 8) | period_frac
    return reg >> 9


def quarter_offset(period_int, period_frac):
    reg = (period_int << 8) | period_frac
    return reg >> 10


def three_quarter_offset(period_int, period_frac):
    reg = (period_int << 8) | period_frac
    return (3 * reg) >> 10


def observed(target_time):
    """A registered action gated on signed(time_q - target) >= 0 becomes
    visible to an outside observer at time_q == target + 1 (see module
    docstring / NOTES-ser.md S7)."""
    return (target_time + 1) & MASK32


# --------------------------------------------------------- bit order / lines
def bit_order(data, nbits, msb_first):
    """List of `nbits` bit values (0/1), in transmission/reception order."""
    if msb_first:
        return [(data >> (nbits - 1 - i)) & 1 for i in range(nbits)]
    return [(data >> i) & 1 for i in range(nbits)]


def assemble(bits, msb_first):
    """Inverse of bit_order: right-aligned word from bits in arrival order."""
    nbits = len(bits)
    v = 0
    for i, b in enumerate(bits):
        pos = (nbits - 1 - i) if msb_first else i
        v |= (b & 1) << pos
    return v


def nrzi_levels(bits, start_level=0):
    levels = []
    lvl = start_level
    for b in bits:
        if b == 0:
            lvl ^= 1
        levels.append(lvl)
    return levels


def compress(pairs, initial=None):
    """Drop consecutive duplicate values from a (time, value) list -- what
    a change-triggered monitor would show for the same underlying signal.

    `initial` is the value the signal already held just before the first
    pair (e.g. cfg.idle, sitting on the pin since tx_en was set, well
    before t0): if the first computed value coincidentally equals it, no
    transition is visible and no entry is emitted for it, exactly like the
    real monitor. Defaults to None, which never matches a 0/1 level, so
    the first pair is always kept (the old, idle-agnostic behaviour)."""
    out = []
    last = initial
    for t, v in pairs:
        if v != last:
            out.append((t, v))
            last = v
    return out


def expected_nrz_nrzi(words_bits, boundaries, idle, linecode, start_level=0):
    """Full (observed_time, level) list, one entry per boundary. linecode
    0=NRZ (level==bit), 1=NRZI (0 toggles, 1 holds)."""
    out = []
    lvl = start_level if linecode == LC_NRZI else idle
    for bit, tk in zip(words_bits, boundaries):
        if linecode == LC_NRZ:
            lvl = bit
        else:
            if bit == 0:
                lvl ^= 1
        out.append((observed(tk), lvl))
    return out


def expected_master_clock(boundaries, half_off, cpol, n_active_cells):
    """Full per-event (observed_time, level) list for a master-generated
    clock active for the first n_active_cells cells of `boundaries`
    (leading edge -> ~cpol at boundaries[k], trailing edge -> cpol at
    boundaries[k]+half_off, for k=0..n_active_cells-1), idling at cpol
    once the word(s) run out."""
    out = []
    for k in range(n_active_cells):
        out.append((observed(boundaries[k]), 1 - cpol))
        out.append((observed(boundaries[k] + half_off), cpol))
    return out


def expected_manchester(words_bits, boundaries, half_off, inverted):
    """Full (observed_time, level) list, two entries per bit (boundary
    phase then mid-bit phase)."""
    out = []
    for bit, tk in zip(words_bits, boundaries):
        b_lvl = bit if inverted else (1 - bit)
        m_lvl = (1 - bit) if inverted else bit
        out.append((observed(tk), b_lvl))
        out.append((observed(tk + half_off), m_lvl))
    return out


# ---------------------------------------------------------------- monitor
class Monitor:
    """Samples getter() every RisingEdge (at ReadOnly) and records
    (time_q, value) whenever the value changes -- a change-triggered
    compression of a full per-cycle sample stream, directly comparable
    against compress()-ed expected lists."""

    def __init__(self, dut, getter):
        self.dut = dut
        self.getter = getter
        self.events = []
        self._last = None
        self._task = None

    async def _run(self):
        while True:
            await RisingEdge(self.dut.clk)
            await ReadOnly()
            v = self.getter()
            if v != self._last:
                self.events.append((int(self.dut.time_q.value), v))
                self._last = v

    def start(self):
        self._task = cocotb.start_soon(self._run())
        return self

    def stop(self):
        if self._task is not None:
            self._task.cancel()
            self._task = None

    def since(self, t0):
        return [(t, v) for (t, v) in self.events if t >= t0]


def ovr_val_bit_getter(dut, pin):
    return lambda: (int(dut.ovr_val.value) >> pin) & 1


def ovr_mask_bit_getter(dut, pin):
    return lambda: (int(dut.ovr_mask.value) >> pin) & 1


async def wait_cycles(dut, n):
    for _ in range(n):
        await RisingEdge(dut.clk)


async def read_word(dut, signal_name):
    """Like read_bit, but returns the signal's full integer value instead
    of a single bit -- for comparisons against a multi-bit constant."""
    await ReadOnly()
    v = int(getattr(dut, signal_name).value)
    await wait_cycles(dut, 1)
    return v


async def read_bit(dut, signal_name, pin):
    """Safely read bit `pin` of dut.<signal_name> (e.g. "ovr_val"): syncs
    to ReadOnly first so a value that changed on the most recent edge is
    never sampled stale (Icarus does not guarantee a bare post-RisingEdge
    Normal-phase read already reflects that edge's NBA updates -- the same
    reason Monitor/wait_until_time always resync this way), then steps
    forward one cycle so the caller can safely write again afterward
    (writing is forbidden while still in the ReadOnly phase)."""
    await ReadOnly()
    v = (int(getattr(dut, signal_name).value) >> pin) & 1
    await wait_cycles(dut, 1)
    return v


async def wait_until_time(dut, target_time, limit=2_000_000):
    """Advance the clock until dut.time_q >= target_time (plain 32-bit
    compare; fine for the small deltas these tests use, no wraparound
    handling needed). Always returns one RisingEdge past the ReadOnly
    sample that detected the condition, so it is always safe for the
    caller to write signals immediately after (cocotb forbids writing
    during ReadOnly)."""
    n = 0
    while True:
        await RisingEdge(dut.clk)
        await ReadOnly()
        reached = int(dut.time_q.value) >= target_time
        await RisingEdge(dut.clk)
        if reached:
            return
        n += 1
        assert n < limit, "wait_until_time: exceeded limit"


async def drive_pin(dut, pin, value, cur=0):
    """Set bit `pin` of pins_q to `value`, preserving other bits of `cur`
    (the caller's tracked pins_q shadow). Returns the new shadow value."""
    new = (cur & ~(1 << pin)) | ((value & 1) << pin)
    dut.pins_q.value = new
    return new


async def rx_arm_only(dut, unit, nbits_m1, tid=0):
    """Fire a single-cycle SIN request (u_first=1) and drop u_req again
    immediately, WITHOUT waiting for rx_valid -- arms the receiver but
    never pops. A real re-issued SIN (sin() above) always pops the instant
    rx_valid goes high, so it can never observe an overrun that completes
    within its ~2-cycle re-issue latency; this lets a test hold off popping
    for as long as it likes, e.g. to let a second word land on top of an
    unpopped first one and prove the overrun/drop-new rule."""
    dut.u_req.value   = 1
    dut.u_first.value = 1
    dut.u_op.value    = OP_SER
    dut.u_sub.value   = SUB_SIN
    dut.u_f.value     = unit
    dut.u_tid.value   = tid
    dut.u_imm.value   = nbits_m1
    dut.u_a.value     = 0
    dut.u_b.value     = 0
    await RisingEdge(dut.clk)
    dut.u_req.value   = 0
    await RisingEdge(dut.clk)


async def spi_master_exchange(dut, clk_pin, in_pin, out_pin, cpol, cpha,
                               bits_to_rx, half_period=8, settle=3, shadow=0):
    """Drive `len(bits_to_rx)` SPI clock cycles as an external master
    against a tempo_ser instance configured as a clocked slave
    (clk_src=1), presenting bits_to_rx[k] on in_pin for the DUT to sample
    as RX bit k, and sampling ovr_val[out_pin] for the DUT's TX bit k.

    cpha=0: DUT samples on the leading edge (so the RX bit must already be
    on in_pin before it), drives on the trailing edge, and (per ARCH.md
    sec 7) shows its first TX bit as soon as SOUT loads it, before any
    edge at all -- so the very first bit is captured before pulsing
    anything. cpha=1: DUT drives on the leading edge (captured right
    after it) and samples on the trailing edge (bit presented before it).

    Assumes pins_q[clk_pin] is already idle at cpol. Returns
    (got_tx_bits, updated pins_q shadow).
    """
    got_tx_bits = []
    if cpha == 0:
        # bit0 is already on out_pin the moment SOUT loads it (no edge
        # needed); later bits are captured just after each trailing edge,
        # below.
        got_tx_bits.append(await read_bit(dut, "ovr_val", out_pin))

    for i, bit_in in enumerate(bits_to_rx):
        if cpha == 0:
            shadow = await drive_pin(dut, in_pin, bit_in, shadow)
            await wait_cycles(dut, settle)

        shadow = await drive_pin(dut, clk_pin, 1 - cpol, shadow)  # leading edge
        await wait_cycles(dut, settle)

        if cpha == 1:
            got_tx_bits.append(await read_bit(dut, "ovr_val", out_pin))
            shadow = await drive_pin(dut, in_pin, bit_in, shadow)
            await wait_cycles(dut, max(half_period - settle - 1, settle))
        else:
            await wait_cycles(dut, max(half_period - settle, 0))

        shadow = await drive_pin(dut, clk_pin, cpol, shadow)      # trailing edge
        await wait_cycles(dut, settle)

        if cpha == 0 and i != len(bits_to_rx) - 1:
            got_tx_bits.append(await read_bit(dut, "ovr_val", out_pin))
            await wait_cycles(dut, max(half_period - settle - 1, 0))
        else:
            await wait_cycles(dut, max(half_period - settle, 0))

    return got_tx_bits, shadow


async def drive_rx_bit_pattern(dut, in_pin, bits, boundaries, shadow=0):
    """Drive pins_q[in_pin] to bits[0] immediately, then to each later
    bits[k] roughly midway between boundaries[k-1] and boundaries[k] --
    "changes mid-way between sample points" so the value is unambiguously
    settled at every actual sample instant regardless of the +1 observed()
    latency of anything reacting to it. Returns the updated pins_q shadow.
    """
    shadow = await drive_pin(dut, in_pin, bits[0], shadow)
    for k in range(1, len(bits)):
        mid = (boundaries[k - 1] + boundaries[k]) // 2
        await wait_until_time(dut, mid)
        shadow = await drive_pin(dut, in_pin, bits[k], shadow)
    return shadow
