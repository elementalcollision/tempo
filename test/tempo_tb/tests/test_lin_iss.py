"""ISS-level proof of fw/examples/lin_node.s, the LIN 2.x responder with automatic baud detection from the sync field
(post-freeze addition, 2026-10-18: the RTL is unchanged since 42399f0).
The firmware runs on tools.tempo.iss.Machine -- unmodified, read only through its public surface (load_words, push/pop,
step_cycle, mem, read_word/write_word, threads, _uio_driving/_pin_drive/_ext_drive), the pattern of test_can_iss.py and
test_spi_target_iss.py -- on a LIN transceiver's TXD/RXD interface in front of the independent bus and master of
tempo_tb.models.lin (written from the LIN Specification Package 2.2A: break, sync, PID, checksums, frame timing, wake up,
bit rate tolerances, bit sample timing) with its reference slave `SlaveRef` as the oracle (Figure 2.14).  The rig is
test/tempo_tb/tests/lin_iss_rig.py; test/system/test_fw_lin.py repeats the contract numbers on the RTL.

Every number the firmware header publishes holds at its published value, and each limit the contract rests on is also
tested from both sides (holds AT the measured bound, fails just BEYOND it), so the contract cannot drift unnoticed.
Time is in cycles of the 50 MHz clock; T = one bus bit time, K = the break threshold, S = eight bit times as measured.

  L01 reference frames   publish / subscribe, classic / enhanced, diagnostic 0x3C / 0x3D, all against SlaveRef
  L02 identifiers        pidchk for all 256 PID bytes (white box) against Table 2.4; parity-error headers end to end
  L03 checksum           chksum against the standard (2.8.3 example and random data); classic forced for 60 / 61;
                         wrong-kind checksums rejected
  L04 auto baud          bus rates 20 000 .. 4 800 bit/s, V_P = 32 S within a quarter cycle of the bus bit time,
                         the node answers at the bus rate: response bit time within 0.02 % of the master's, the response
                         starts exactly floor(11 S / 8) + 5 cycles after the PID's start edge
  L05 break threshold    11 local bit times, exact: K - 1 cycles dominant is not a break, K is, on the first frame
                         (K = 11 NOMT) and on the next (K = floor(11 S / 8)); the break delimiter from 29 cycles up to
                         2 x the break (a legal 13 T break + 14.6 T delimiter header is served), both ends exact
  L06 unsynchronised     FTOL_UNSYNC: the node's nominal bit time up to +-14 % off the bus works; limit +18.18 %
                         (13 T >= 11 NOMT), both sides
  L07 sync field         the four falling-edge intervals must match 2 T within +-6.25 % (|4 d - S| <= S/16): exact at
                         the bound, both signs; the 1 kbit/s .. 20.83 kbit/s range (S in [8 TMIN, 8 TMAX]), both sides
  L08 readback           a bus-dominant bit under a recessive transmitted one: transmission aborted by the end of the
                         byte, BITERR token, no further byte, the next frame served
  L09 new header         a break inside a response aborts the frame (SHORT / none), a break where the PID should be,
                         a header-only frame for a subscribed ID
  L10 framing            dominant stop bit in a subscribed response and in the PID
  L11 spaces             response space 0..30 bits, inter-byte spaces, sync and PID gaps, long and short delimiters
  L12 master deviation   bit time of the PID and response differing from the sync-measured one: +-2 % (FTOL_SYNC) holds,
                         the measured limits -4.97 % / +5.56 % are exact (both sides)
  L13 sample window      every data bit decodes right when it is valid only inside 7/16 T .. 9/16 T (6.4.3); the sample
                         point is within 2 cycles of the middle of the bit (a window of +-2 cycles decodes, moved 3 off it
                         does not)
  L14 wake up            host command: dominant pulse of exactly the requested cycles, clamped to 250 us .. 5 ms; a wake-up
                         pulse of another node is not reported (shorter than K: silent, K or longer: SYNC)
  L15 rate hop           slower and slightly faster steps are followed at once; a faster step beyond +18 % needs a bus
                         idle (IDLE_RST) to be followed; the idle time counts from the last frame (also after a subscribed one)
  L16 time               TIME near 2^31 / 2^32, odd start phase; thread 1 runs undisturbed beside the node
  L17 inter-frame space  a break right after the last stop bit of a published and of a subscribed frame
  L18 table and host     table and buffer changes at run time, length 0 / > 8 entries, C2H full (DROP counted)
  L19 random             seeded random frame sequences (rates, ids, data, faults) against SlaveRef
  L20 mutants            every mutant of the firmware must be killed (53 mutants; none survives, none is called equivalent)
  L21 BUS_IDLE           a frame waiting for a field ends after the bus-inactivity time (variant build with 8 ms)
  L22 loop delay         a transceiver's TXD-to-bus and bus-to-RXD delays of 6 us each (300 cycles): readback, response start

L* run on every push; S* only with --runslow (or TEMPO_RUN_SLOW=1, or the manual `tempo-slow` workflow):
  S1 rate sweep 1 .. 20.8 kbit/s   S2 break boundary at five rates   S3 unsynchronised tolerance sweep at three rates
  S4 master deviation limits at five rates   S5 twelve random sequences   S6 all 64 identifiers, published and subscribed
  S7 the shipped 100 ms IDLE_RST   S8 slow end of the rate range   S9 sync tolerance bound for each of the five edges
  S10 wake-up widths   S11 break / delimiter lengths   S12 sample window at four rates   S13 headroom (250 cycles per bit)

Run: pytest test/tempo_tb/tests/test_lin_iss.py -q [-s to see the numbers] [--runslow]
"""
from __future__ import annotations

import random

import pytest

from lin_iss_rig import (CMD_WAKEUP, NOMT, ST, V_ENT, V_FLAGS, V_HALF, V_P, V_PID, V_S, V_TBRK, Rig, call_sub, ent,
                         file_words, patched, patched_text, symbols, token, untoken)

from tempo_tb.models import lin as L

# the shrunken variant builds: each replaces ONLY the named `.equ` lines (test_l00_shipped_idle_constants_and_variants)
IDLE_EQUS = {"IDLE_RST": 300000}            # 6 ms
BUSIDLE_EQUS = {"BUS_IDLE": 400000}         # 8 ms
TMIN_EQUS = {"TMIN": 60}
VARIANT_EQUS = (IDLE_EQUS, BUSIDLE_EQUS, TMIN_EQUS)

BIT = L.bit_for_baud(19200)                 # 2604.1666... cycles: the node's nominal rate
F10 = 0x10                                  # a scratch frame id for the cases that configure their own table
RXTMP = 0xF60


def ptail(n: int) -> float:
    """Bit times from the end of the PID that a published response of n data bytes takes (space 1 + n+1 fields) + 2."""
    return 1 + 10 * (n + 1) + 2


def table_ref(table: dict, bufs: dict | None = None) -> L.SlaveRef:
    return L.SlaveRef({fid: (e & 15, bool(e & 0x10), bool(e & 0x20)) for fid, e in table.items()}, bufs)


def rx_fields(built) -> list[tuple[int, bool]]:
    """(value, framing_ok) of every response field the master drove (stop-bit errors are recorded by the caller)."""
    return [(v, True) for name, v, _, _ in built.fields if name.startswith("data") or name == "chk"]


def check_response(rep: dict, want: bytes, *, space=(0.99, 1.01), gap=0.01, dev=0.001):
    assert rep["n"] == len(want) and rep["framing_ok"], rep["values"]
    assert bytes(rep["values"]) == want, (bytes(rep["values"]).hex(), want.hex())
    assert space[0] <= rep["response_space"] <= space[1], rep["response_space"]
    assert all(abs(g) < gap for g in rep["gaps"]), rep["gaps"]
    assert rep["dev"] < dev, rep["dev"]
    assert rep["total"] <= rep["total_max"]


RESP_PAD = 5                                # cycles: pad, input synchroniser and bus model (d_tx = d_rx = 1) on the response start


def check_published_timing(rig, f, rep, extra=0):
    """The two published response numbers at their stated value: the response's start bit falls floor(11 S / 8) + 5 cycles
    after the PID's start bit on the bus (11 bit times of the measured rate plus the pad and synchroniser delay; `extra` =
    added loop delay of a slower transceiver), and every field of it has the master's bit time to 0.02 %."""
    bw = rig.lb.bus_wave()
    pid_edge = bw.first_fall_at_or_after(int(f.built.marks["pid_start"]) - 2)
    resp_edge = bw.first_fall_at_or_after(int(f.built.marks["pid_end"]))
    want = ((11 * rig.word(V_S)) >> 3) + RESP_PAD + extra
    assert resp_edge - pid_edge == want, (resp_edge - pid_edge, want)
    assert rep["dev"] < 0.0002, rep["dev"]


def pub(rig, fid, n, bit=BIT, **kw):
    """A header for a published frame; returns (Frame, response report)."""
    f = rig.frame(bit, fid, tail_bits=ptail(n), **kw)
    return f, f.response(n)


def sub(rig, fid, data, bit=BIT, enhanced=True, tail=3, **kw):
    return rig.frame(bit, fid, data=bytes(data), enhanced=enhanced, tail_bits=tail, **kw)


# ---------------------------------------------------------------------------
# L00 shipped constants
# ---------------------------------------------------------------------------
def test_l00_shipped_idle_constants_and_variants():
    """The shipped bus-idle constants are the standard's times at 50 MHz (no other test waits them out: they run
    shrunken builds), and every variant build differs from the shipped source in its own `.equ` lines only."""
    import re
    from lin_iss_rig import FW
    clk = 50_000_000
    shipped = FW.read_text()
    equs = dict(re.findall(r"^\.equ\s+(\w+),\s*([^;\n]*?)\s*(?:;.*)?$", shipped, re.M))
    assert int(equs["BUS_IDLE"]) == 4 * clk == 200_000_000          # LIN 2.2A 2.6.3: 4 s of bus inactivity
    assert int(equs["IDLE_RST"]) == clk // 10 == 5_000_000          # 100 ms without a falling edge
    assert patched_text() == shipped
    lines = shipped.splitlines()
    for var in VARIANT_EQUS:
        vlines = patched_text(var).splitlines()
        assert len(vlines) == len(lines)
        changed = [(a, b) for a, b in zip(lines, vlines) if a != b]
        assert len(changed) == len(var), (var, changed)
        for (a, b), (name, val) in zip(changed, var.items()):       # only the value moved; name and comment are kept
            assert b == re.sub(rf"^\.equ {name},\s*\S+", f".equ {name}, {val}", a), (a, b)
    assert IDLE_EQUS["IDLE_RST"] < 5_000_000 and BUSIDLE_EQUS["BUS_IDLE"] < 200_000_000


# ---------------------------------------------------------------------------
# L01 reference frames
# ---------------------------------------------------------------------------

def test_l01_reference_frames():
    """The shipped image's table: 0x01 subscribe 2 enhanced, 0x02 publish 4 enhanced, 0x3C subscribe 8 classic,
    0x3D publish 8 classic.  Each frame checked against the reference slave; the response space is one bit time and the
    node's response bit time agrees with the master's to 0.1 %; the host updating a buffer changes the next response."""
    r = Rig()
    assert r.lb.tx_edges == [] and r.tx_released()          # TXD recessive from reset through the boot (no PINCFG glitch)
    ref = L.SlaveRef({1: (2, False, True), 2: (4, True, True), 0x3C: (8, False, False), 0x3D: (8, True, False)},
                     {2: bytes([0x11, 0x22, 0x33, 0x44]), 0x3D: bytes(range(0xA0, 0xA8))})
    # publish 0x02
    f, rep = pub(r, 2, 4)
    check_response(rep, ref.tx_response(2))
    check_published_timing(r, f, rep)
    assert f.tokens == [token("TXOK", 2, 4)]
    # the host rewrites the buffer; the next response follows
    r.set_buf(2, bytes([0xDE, 0xAD, 0xBE, 0xEF]))
    ref.buffers[2] = bytes([0xDE, 0xAD, 0xBE, 0xEF])
    f, rep = pub(r, 2, 4)
    check_response(rep, ref.tx_response(2))
    # subscribe 0x01
    f = sub(r, 1, [0x5A, 0xC3])
    assert ref.rx_response(1, rx_fields(f.built)) == "rx_ok"
    assert f.tokens == [token("RXOK", 1, 2)] and r.buf(1, 2) == bytes([0x5A, 0xC3])
    # diagnostic frames: master request (subscribe) and slave response (publish), classic checksum
    d = bytes([0x00, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF])
    f = sub(r, 0x3C, d, enhanced=False)
    assert f.tokens == [token("RXOK", 0x3C, 8)] and r.buf(0x3C) == d
    f, rep = pub(r, 0x3D, 8)
    check_response(rep, ref.tx_response(0x3D))
    assert f.tokens == [token("TXOK", 0x3D, 8)]
    c = r.counters()
    assert (c["RXOK"], c["TXOK"]) == (2, 3) and sum(c.values()) == 5
    assert r.word(V_FLAGS) == 1                   # successful_transfer, no error_in_response
    assert not r.late
    print(f"L01 19200 bit/s: S={r.word(V_S)} V_P={r.word(V_P):#x} response space {rep['response_space']:.4f} bit, "
          f"bit time deviation {rep['dev'] * 100:.4f} %")


# ---------------------------------------------------------------------------
# L02 identifiers
# ---------------------------------------------------------------------------

def test_l02_pidchk_all_256_bytes_against_table_2_4():
    for b in range(256):
        regs, _ = call_sub("pidchk", {1: b})
        assert regs[6] == b & 0x3F
        assert (regs[3] == 0) == (L.fid_of(b) is not None), hex(b)
        if regs[3] == 0:
            assert b == L.pid(b & 0x3F)


@pytest.mark.parametrize("fid,flip", [(0x01, 6), (0x01, 7), (0x2A, 6), (0x3B, 7), (0x3C, 0), (0x00, 3)])
def test_l02_parity_error_header_is_dropped(fid, flip):
    """A header with a wrong parity bit (or a flipped ID bit) is ignored: no response, a PARITY token, and a good header
    for the same frame right after is served (Figure 2.14: processing resumes at the next break)."""
    r = Rig(table={fid: ent(1, True, True)}, bufs={fid: b"\x77"})
    bad = L.pid(fid) ^ (1 << flip)
    f = r.frame(BIT, fid, pid_byte=bad, tail_bits=ptail(1))
    assert f.response(1)["n"] == 0
    shown = bad & 0x3F
    if L.fid_of(bad) is None:
        assert f.tokens == [(ST["PARITY"] << 8) | shown]
    f2, rep = pub(r, fid, 1)
    check_response(rep, bytes([0x77, L.frame_checksum(fid, b"\x77", True)]))
    assert f2.tokens == [token("TXOK", fid, 1)]


def test_l02_unknown_and_zero_length_ids_are_ignored():
    r = Rig(table={0x20: ent(0, True, True), 0x21: ent(9, True, True)})
    for fid in (0x05, 0x20, 0x21):
        f = r.frame(BIT, fid, tail_bits=ptail(2))
        assert f.tokens == [] and f.response(1)["n"] == 0
    assert r.counters()["IGN"] == 3


# ---------------------------------------------------------------------------
# L03 checksum
# ---------------------------------------------------------------------------

def test_l03_chksum_matches_the_standard():
    # 2.8.3: data 0x4A 0x55 0x93 0xE5 -> 0xE6
    regs, _ = call_sub("chksum", {3: 0, 5: 4}, {RXTMP: int.from_bytes(bytes([0x4A, 0x55, 0x93, 0xE5]), "little")})
    assert regs[3] == 0xE6
    rnd = random.Random(1)
    for _ in range(400):
        n = rnd.randrange(0, 9)
        d = bytes(rnd.choice((0, 0xFF, rnd.randrange(256))) for _ in range(n))
        init = rnd.choice((0, rnd.randrange(256)))
        w = d + bytes(8 - n)
        regs, _ = call_sub("chksum", {3: init, 5: n}, {RXTMP: int.from_bytes(w[:4], "little"),
                                                       RXTMP + 4: int.from_bytes(w[4:], "little")})
        assert regs[3] == (L.checksum(d, init) if init else L.checksum(d)), (d.hex(), init)


def test_l03_csinit_enhanced_adds_the_pid():
    for ent_bits, want in ((0x20, 0x6A), (0x00, 0)):
        regs, _ = call_sub("csinit", mem={V_ENT: ent_bits, V_PID: 0x6A})
        assert regs[3] == want


def test_l03_diagnostic_ids_are_always_classic_and_other_kinds_are_checked():
    d = bytes([1, 2, 3, 4, 5, 6, 7, 8])
    # table says ENHANCED for both diagnostic ids: the wire is classic anyway (2.3.1.5)
    r = Rig(table={0x3C: ent(8, False, True), 0x3D: ent(8, True, True), 0x30: ent(2, False, True), 0x31: ent(2, True, False)},
            bufs={0x3D: d, 0x31: b"\x10\x20"})
    f = sub(r, 0x3C, d, enhanced=False)
    assert f.tokens == [token("RXOK", 0x3C, 8)]
    f = sub(r, 0x3C, d, enhanced=True)           # the model builds a classic checksum for 0x3C whatever is asked
    assert f.tokens == [token("RXOK", 0x3C, 8)]
    f, rep = pub(r, 0x3D, 8)
    check_response(rep, d + bytes([L.checksum(d)]))
    # an ordinary id with an enhanced entry: a classic checksum from the master is wrong
    f = sub(r, 0x30, [0x41, 0x42], enhanced=False)
    assert f.tokens == [token("CHK", 0x30, 2)] and r.buf(0x30, 2) == bytes(2)
    f = sub(r, 0x30, [0x41, 0x42], enhanced=True)
    assert f.tokens == [token("RXOK", 0x30, 2)] and r.buf(0x30, 2) == b"\x41\x42"
    # a classic entry publishes a classic checksum
    f, rep = pub(r, 0x31, 2)
    check_response(rep, b"\x10\x20" + bytes([L.checksum(b"\x10\x20")]))
    assert r.word(V_FLAGS) == 3                  # both successful_transfer and error_in_response were set on the way


# ---------------------------------------------------------------------------
# L04 auto baud
# ---------------------------------------------------------------------------

L04_RATES = [20000, 10417, 9600]


@pytest.mark.parametrize("baud", L04_RATES)
def test_l04_auto_baud(baud):
    """The node starts at its nominal rate (19200), measures the sync field of the first header and answers at the bus
    rate: V_P (24.8 cycles per bit) is 32 S, within a quarter cycle of the bus bit time; the response bit time is the
    master's within 0.02 % and starts exactly floor(11 S / 8) + 5 cycles after the PID; a subscribed frame is received
    at that rate too."""
    bit = L.bit_for_baud(baud)
    r = Rig(table={F10: ent(2, True, True), F10 + 1: ent(2, False, True)}, bufs={F10: b"\x5A\xC3"})
    f, rep = pub(r, F10, 2, bit=bit)
    check_response(rep, b"\x5A\xC3" + bytes([L.frame_checksum(F10, b"\x5A\xC3", True)]))
    check_published_timing(r, f, rep)
    assert f.tokens == [token("TXOK", F10, 2)]
    p = r.word(V_P)
    assert abs(p / 256 - bit) < 0.25, (p / 256, bit)
    assert r.word(V_S) * 32 == p
    assert abs(r.word(V_HALF) - bit / 2) < 1
    f = sub(r, F10 + 1, [0xA5, 0x5A], bit=bit)
    assert f.tokens == [token("RXOK", F10 + 1, 2)] and r.buf(F10 + 1, 2) == b"\xA5\x5A"
    print(f"L04 {baud} bit/s: T={bit:.3f} measured {p / 256:.4f}, dev {rep['dev'] * 100:.4f} %, space {rep['response_space']:.3f}")


# ---------------------------------------------------------------------------
# L05 break threshold
# ---------------------------------------------------------------------------

def _break_frame(rig, bit, brk_cycles, n=1, fid=F10):
    """A header whose break is exactly brk_cycles dominant, followed by the usual response window."""
    return rig.frame(bit, fid, break_bits=brk_cycles / bit, tail_bits=ptail(n))


def test_l05_break_threshold_first_frame_is_11_nominal_bits_exactly():
    """Before any sync the node uses K = 11 * NOMT: a break one cycle short is not one (the header is ignored), a break
    of K cycles is.  Both with the break measured by the node as the edge-to-edge dominant time."""
    K = 11 * NOMT
    r = Rig(table={F10: ent(1, True, True)}, bufs={F10: b"\x6B"})
    assert r.word(V_TBRK) == K
    f = _break_frame(r, BIT, K - 1)
    assert f.tokens == [] and f.response(1)["n"] == 0 and r.word(V_S) == 0
    f = _break_frame(r, BIT, K)
    assert f.tokens == [token("TXOK", F10, 1)]
    check_response(f.response(1), b"\x6B" + bytes([L.frame_checksum(F10, b"\x6B", True)]))
    print(f"L05 first frame: K = 11 * {NOMT} = {K}; {K - 1} cycles rejected, {K} accepted")


def test_l05_break_threshold_follows_the_measured_bit_time():
    """After a sync the threshold is K = floor(11 S / 8) (11 local bit times, 2.3.1.1): a break of K - 1 cycles is
    ignored, K cycles is a break.  At 10 000 bit/s, so that the nominal threshold (28 644) is not the one in force."""
    bit = L.bit_for_baud(10000)
    r = Rig(table={F10: ent(1, True, True)}, bufs={F10: b"\x6B"})
    f = r.frame(bit, F10, tail_bits=ptail(1))
    assert f.tokens == [token("TXOK", F10, 1)]
    S = r.word(V_S)
    K = (11 * S) >> 3
    assert r.word(V_TBRK) == K and K != 11 * NOMT
    f = _break_frame(r, bit, K - 1)
    assert f.tokens == [] and f.response(1)["n"] == 0
    assert r.word(V_TBRK) == K                    # the ignored header did not touch the measurement
    f = _break_frame(r, bit, K)
    assert f.tokens == [token("TXOK", F10, 1)]
    print(f"L05 measured: S={S}, K = floor(11 S / 8) = {K}; {K - 1} rejected, {K} accepted (10000 bit/s)")


def test_l05_long_breaks_and_short_delimiters_are_fine():
    """2.3.1.1: a break is 13 bit times or longer (the header maximum bounds it, the node does not check), the delimiter
    need not be checked (and note 1: a UART-based master may make it shorter than a bit time): any delimiter from 29
    cycles (0.58 us) up to twice the break works, the longest one 2.3.2 allows included: THeader_Maximum = 1.4 x 34 T has
    13.6 T of slack, so a 13 T break with a 14.6 T delimiter is a legal 47.6 T header."""
    r = Rig(table={F10: ent(1, True, True)}, bufs={F10: b"\x6B"})
    rows = ((13, 1), (14, 0.5), (20, 4), (40, 1), (13, 29 / BIT), (13, 14.6), (14, 13.6), (20, 7.6))
    for brk, dl in rows:
        f = r.frame(BIT, F10, break_bits=brk, delim_bits=dl, tail_bits=ptail(1))
        assert f.tokens == [token("TXOK", F10, 1)], (brk, dl)
    assert r.counters()["TXOK"] == len(rows) and r.counters()["SYNC"] == 0


def delim_bits_for(brk_bits, cycles):
    """The delim_bits that make the master's wave carry a delimiter of exactly `cycles` (the wave rounds to whole cycles)."""
    for adj in (0, 1, -1, 2, -2):
        w = L.build_frame(0, BIT, 0x20, break_bits=brk_bits, delim_bits=(cycles + adj) / BIT).wave
        if w.falls()[1] - w.rises()[0] == cycles:
            return (cycles + adj) / BIT
    raise AssertionError(cycles)


@pytest.mark.parametrize("brk_bits", [13, 14.6])
def test_l05_delimiter_maximum_is_twice_the_break_both_sides(brk_bits):
    """The first sync edge is awaited for up to two break lengths after the break (the break field of 2.3.2 may take the
    whole slack of THeader_Maximum): a delimiter of 2 x break - 1 cycles is served at both phases of the edge against the
    issue slots, 2 x break + 1 is a SYNC error (the node gave up), and 2 x break itself is served at exactly one of the
    two phases.  `break` = the break's dominant time as the node measures it."""
    w = L.build_frame(0, BIT, 0x20, break_bits=brk_bits).wave
    brk = w.rises()[0] - w.falls()[0]
    got = {}
    for lead in (3000, 3001):
        for off in (-1, 0, 1):
            r = Rig(table={}, clear_table=True)
            r.frame(BIT, 0x20, break_bits=brk_bits, delim_bits=delim_bits_for(brk_bits, 2 * brk + off), tail_bits=2, lead=lead)
            c = r.counters()
            got[(off, lead)] = (c["IGN"], c["SYNC"])                    # (served, gave up)
    assert got[(-1, 3000)] == got[(-1, 3001)] == (1, 0), got
    assert got[(1, 3000)] == got[(1, 3001)] == (0, 1), got
    assert {got[(0, 3000)], got[(0, 3001)]} == {(1, 0), (0, 1)}, got
    print(f"L05 delimiter maximum, break {brk} cycles ({brk_bits} T): {2 * brk - 1} served, {2 * brk + 1} SYNC error, {got}")


@pytest.mark.parametrize("fid", [0x10, 0x2A])
def test_l05_delimiter_minimum_is_29_cycles_both_sides(fid):
    """The sync field's start bit is latched from 29 cycles after the break's rising edge on, whatever the phase of the edge
    against the thread's issue slots (28 cycles work when the edge falls on one of the two slot phases, 27 never); the node
    needs that long to arm the edge watcher after the break.  A shorter delimiter loses the start bit, the sync then spans
    the PID's start bit instead and the header is garbled (here: not served)."""
    got = {}
    for lead in (3000, 3001):                        # the two parities of the edge against the slot phase
        for cyc in (29, 28, 27):
            r = Rig(table={fid: ent(1, False, True)})
            f = r.frame(BIT, fid, data=b"\x55", enhanced=True, delim_bits=cyc / BIT, tail_bits=3, lead=lead)
            got[(cyc, lead)] = f.tokens == [token("RXOK", fid, 1)]
    assert got[(29, 3000)] and got[(29, 3001)] and not got[(27, 3000)] and not got[(27, 3001)], got
    assert got[(28, 3000)] != got[(28, 3001)], got


# ---------------------------------------------------------------------------
# L06 unsynchronised tolerance
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("dev", [-0.14, -0.07, 0.07, 0.14])
def test_l06_nominal_bit_time_off_by_ftol_unsync(dev):
    """FTOL_UNSYNC (Table 6.1, Param 3): the node's own bit time (NOMT) up to 14 % away from the bus's still catches
    the break and synchronises on the first header."""
    nomt = round(BIT * (1 + dev))
    r = Rig(table={F10: ent(1, True, True)}, bufs={F10: b"\x6B"}, nomt=nomt)
    f, rep = pub(r, F10, 1)
    assert f.tokens == [token("TXOK", F10, 1)], dev
    check_response(rep, b"\x6B" + bytes([L.frame_checksum(F10, b"\x6B", True)]))


def test_l06_unsynchronised_limit_is_13_over_11_both_sides():
    """The break (13 T) must be at least 11 NOMT: NOMT up to floor(13 T / 11) (+18.18 % over the bus bit time)
    works, one more cycle does not."""
    w = L.build_frame(0, BIT, 1).wave
    brk = w.rises()[0] - w.falls()[0]
    nmax = brk // 11
    for nomt, ok in ((nmax, True), (nmax + 1, False)):
        r = Rig(table={F10: ent(1, True, True)}, bufs={F10: b"\x6B"}, nomt=nomt)
        f = r.frame(BIT, F10, tail_bits=ptail(1))
        assert (f.tokens == [token("TXOK", F10, 1)]) == ok, nomt
    print(f"L06 limit: break {brk} cycles, NOMT {nmax} ({(nmax / BIT - 1) * 100:.2f} % over T) works, {nmax + 1} does not")


# ---------------------------------------------------------------------------
# L07 sync field
# ---------------------------------------------------------------------------

def sync_rule(built) -> tuple[bool, int, list[int]]:
    """The published acceptance rule applied to the master's actual falling edges: S = t5 - t1 in the plausible range and
    every interval d with |4 d - S| <= S / 16 (integer S >> 4)."""
    sy = built.wave.falls(int(built.marks["sync_start"]) - 1000, int(built.marks["sync_end"]))
    assert len(sy) == 5
    S = sy[4] - sy[0]
    ds = [sy[i + 1] - sy[i] for i in range(4)]
    ok = 8 * 2400 <= S <= 8 * 52500 and all(abs(4 * d - S) <= S >> 4 for d in ds)
    return ok, S, ds


@pytest.mark.parametrize("k,delta", [(2, 0), (2, 150), (2, -150), (1, 300), (3, -300), (2, 325), (2, 326), (2, -325), (2, -326),
                                     (1, 330), (4, -330)])
def test_l07_sync_interval_tolerance(k, delta):
    """One falling edge of the sync field moved by delta cycles: accepted exactly while every interval satisfies
    |4 d - S| <= S >> 4 (at 19200 bit/s: the middle edge may move 325 cycles, 12.5 % of a bit time, either way)."""
    r = Rig(table={F10: ent(1, True, True)}, bufs={F10: b"\x6B"})
    shift = [0] * 5
    shift[k] = delta
    f = r.frame(BIT, F10, sync_shift=tuple(shift), tail_bits=ptail(1))
    ok, S, ds = sync_rule(f.built)
    if ok:
        assert f.tokens == [token("TXOK", F10, 1)], (k, delta, S, ds)
        assert r.word(V_S) == S
    else:
        assert f.tokens == [token("SYNC")] and f.response(1)["n"] == 0, (k, delta, S, ds)
        assert r.word(V_S) == 0
    print(f"L07 edge {k} moved {delta:+d}: {'accepted' if ok else 'SYNC error'}")


def test_l07_fast_end_of_the_rate_range_is_checked_on_s_both_sides():
    """S = 8 T must lie in [8 * 2400, 8 * 52500]: 20.83 kbit/s .. 952 bit/s.  The first cycle outside is a SYNC error
    (the slow end is S1 in the slow sweeps)."""
    for S, ok in ((8 * 2400, True), (8 * 2400 - 1, False)):
        bit = S / 8
        r = Rig(table={F10: ent(1, True, True)}, bufs={F10: b"\x6B"}, nomt=int(bit))
        f = r.frame(bit, F10, tail_bits=ptail(1))
        _, S_seen, _ = sync_rule(f.built)
        assert S_seen == S
        assert (f.tokens == [token("TXOK", F10, 1)]) == ok and (f.tokens == [token("SYNC")]) == (not ok), S


# ---------------------------------------------------------------------------
# L08 readback
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("byte,bitno,data", [(0, 3, b"\xFF\xFF"), (1, 0, b"\xFF\xFF"), (2, 7, b"\x00\x00"), (0, 8, b"\xFF\xFF")])
def test_l08_bus_dominant_under_a_recessive_bit_aborts_the_transmission(byte, bitno, data):
    """The master (any second node) holds the bus dominant for one bit time in bit `bitno` of response field `byte`
    (0..7 data bits, 8 the stop bit; field 2 is the checksum, 0xFF for zero data) while the node sends a recessive bit.
    The node's readback of that byte differs: the transmission is aborted no later than the end of that byte field
    (2.5), BITERR is reported with no further byte on the bus, the bus is released, and the next frame is served."""
    r = Rig(table={F10: ent(2, True, False)}, bufs={F10: data})
    # run the header once to learn where the response goes, then place the disturbance on the same frame
    t0 = r.cycle + 3000
    b = L.build_frame(t0, BIT, F10)
    start = b.marks["pid_end"] + BIT           # response space is one bit time
    g0 = start + byte * 10 * BIT + (1 + bitno) * BIT + 0.25 * BIT
    r.lb.add(b.wave)
    r.lb.add(L.force_low(L.Wave(), int(g0), int(g0 + BIT)))
    r.run_until(b.marks["pid_end"] + ptail(2) * BIT)
    toks = r.take()
    assert toks == [token("BITERR", F10, 2)], [hex(t) for t in toks]
    bw = r.lb.bus_wave()
    rep = L.response_report(bw, b.marks["pid_end"], BIT, 2)
    # nothing from the slave after the end of the byte field that was disturbed
    byte_end = start + (byte + 1) * 10 * BIT
    late_falls = [c for c in bw.falls(int(byte_end + 0.6 * BIT)) if c < b.marks["pid_end"] + ptail(2) * BIT]
    assert late_falls == [], late_falls
    assert r.tx_released()
    f2, rep2 = pub(r, F10, 2)
    check_response(rep2, data + bytes([L.frame_checksum(F10, data, False)]))
    assert r.counters()["BITERR"] == 1 and r.counters()["TXOK"] == 1
    assert r.word(V_FLAGS) == 3


# ---------------------------------------------------------------------------
# L09 a new header aborts the frame in progress
# ---------------------------------------------------------------------------

def _truncate(wave: L.Wave, t: float) -> L.Wave:
    """The waveform up to cycle t, the line recessive from then on."""
    return L.Wave([e for e in wave.edges if e[0] < t] + ([(int(t), 1)] if wave.level_at(int(t)) == 0 else []))


@pytest.mark.parametrize("k", [0, 1, 2], ids=["no_response", "one_field", "two_fields"])
def test_l09_break_inside_a_subscribed_response(k):
    """A subscriber of a 2-byte frame (3 fields) gets only k fields and then a new header (2.3.1.2: the break/sync sequence
    aborts the transfer in progress): k = 0 is "no response" (neither success nor error), k = 1, 2 a response too short
    (error_in_response, reported when the new break arrives); the new frame is served and its data are right."""
    r = Rig(table={1: ent(2, False, True), F10: ent(2, True, True)}, bufs={F10: b"\x31\x32"})
    ok = L.SlaveRef({1: (2, False, True)})
    f = r.frame(BIT, 1, data=bytes([0x41, 0x42]), enhanced=True, send=k, tail_bits=0)
    assert r.take() == []                                   # nothing yet: the node waits for the next field
    flags0 = r.word(V_FLAGS)
    f2, rep = pub(r, F10, 2)
    check_response(rep, b"\x31\x32" + bytes([L.frame_checksum(F10, b"\x31\x32", True)]))
    want = ([] if k == 0 else [token("SHORT", 1, 2)]) + [token("TXOK", F10, 2)]
    assert f2.tokens == want, [hex(t) for t in f2.tokens]
    assert r.buf(1, 2) == bytes(2)                          # nothing was committed
    c = r.counters()
    assert c["SHORT"] == (0 if k == 0 else 1) and c["TXOK"] == 1
    assert flags0 == 0
    assert r.word(V_FLAGS) == (1 if k == 0 else 3)


def test_l09_break_where_the_pid_should_be():
    """A header cut after the sync field and followed by a new header: the node treats the break as the start of the new
    frame (no PID error), and serves it."""
    r = Rig(table={F10: ent(2, True, True)}, bufs={F10: b"\x31\x32"})
    t0 = r.cycle + 3000
    a = L.build_frame(t0, BIT, F10)
    r.lb.add(_truncate(a.wave, a.marks["pid_start"] - 0.5 * BIT))        # break, sync, then silence ... and
    f, rep = pub(r, F10, 2)                                               # ... the real header
    check_response(rep, b"\x31\x32" + bytes([L.frame_checksum(F10, b"\x31\x32", True)]))
    assert f.tokens == [token("TXOK", F10, 2)] and r.counters()["PIDFRM"] == 0 and r.counters()["SYNC"] == 0


@pytest.mark.parametrize("edges", [1, 2, 3], ids=lambda e: f"{e}_sync_edges")
def test_l09_header_cut_inside_the_sync_field_is_a_sync_error_and_recovers(edges):
    """A header that stops after `edges` falling edges of its sync field: the node gives up one break length after the
    last edge (SYNC token; a stuck-edge loop that took the timeouts for edges would calibrate on 4 x that length), keeps
    its previous bit time, and serves the next header."""
    r = Rig(table={F10: ent(2, True, True)}, bufs={F10: b"\x31\x32"})
    t0 = r.cycle + 3000
    a = L.build_frame(t0, BIT, F10)
    r.lb.add(_truncate(a.wave, a.marks["sync_start"] + (2 * edges - 1.5) * BIT))
    r.run_until(a.marks["pid_end"] + 14 * BIT)
    f, rep = pub(r, F10, 2)
    assert f.tokens == [token("SYNC"), token("TXOK", F10, 2)]       # the SYNC report comes one break length after the last edge
    check_response(rep, b"\x31\x32" + bytes([L.frame_checksum(F10, b"\x31\x32", True)]))


# ---------------------------------------------------------------------------
# L10 framing errors
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("idx", [0, 1, 2], ids=["data0", "data1", "checksum"])
def test_l10_dominant_stop_bit_in_a_subscribed_response(idx):
    """A dominant stop bit in any response field is a framing error (Figure 2.14: Rx data / Rx checksum -> Error): FRAMING
    token, nothing committed, error_in_response set, the next frame served."""
    r = Rig(table={1: ent(2, False, True), F10: ent(1, True, True)}, bufs={F10: b"\x31"})
    f = r.frame(BIT, 1, data=bytes([0x41, 0x42]), enhanced=True, stop_err=(idx,), byte_gaps=[1.0, 1.0], tail_bits=3)
    assert f.tokens == [token("FRAMING", 1, 2)] and r.buf(1, 2) == bytes(2)
    assert r.word(V_FLAGS) == 2
    f2, rep = pub(r, F10, 1)
    check_response(rep, b"\x31" + bytes([L.frame_checksum(F10, b"\x31", True)]))
    assert f2.tokens == [token("TXOK", F10, 1)]


def test_l10_dominant_stop_bit_in_the_pid():
    r = Rig(table={F10: ent(1, True, True)}, bufs={F10: b"\x31"})
    t0 = r.cycle + 3000
    a = L.build_frame(t0, BIT, F10)
    r.lb.add(a.wave)
    r.lb.add(L.force_low(L.Wave(), int(a.marks["pid_end"] - BIT + 0.2 * BIT), int(a.marks["pid_end"] + 0.3 * BIT)))
    r.run_until(a.marks["pid_end"] + ptail(1) * BIT)
    assert r.take() == [token("PIDFRM")]
    f2, rep = pub(r, F10, 1)
    assert f2.tokens == [token("TXOK", F10, 1)]


@pytest.mark.parametrize("field", [0, 1], ids=["first", "second"])
def test_l10_zero_byte_with_a_dominant_stop_bit_is_a_framing_error_not_a_break(field):
    """Ten dominant bit times -- start bit, eight zero bits, a dominant stop bit -- look like the start of a break until the
    line rises after less than 11 bit times: that is a framing error (FRAMING token), not a short response."""
    r = Rig(table={1: ent(2, False, True), F10: ent(1, True, True)}, bufs={F10: b"\x31"})
    data = [0x41, 0x42]
    data[field] = 0
    f = r.frame(BIT, 1, data=bytes(data), enhanced=True, stop_err=(field,), byte_gaps=[1.0, 1.0], tail_bits=3)
    assert f.tokens == [token("FRAMING", 1, 2)] and r.buf(1, 2) == bytes(2)
    f2, rep = pub(r, F10, 1)
    assert f2.tokens == [token("TXOK", F10, 1)]


def test_l10_zero_pid_with_a_dominant_stop_bit_is_a_pid_framing_error():
    r = Rig(table={F10: ent(1, True, True)}, bufs={F10: b"\x31"})
    a = r.frame_at(r.cycle + 3000, BIT, F10, pid_byte=0x00)
    r.lb.add(L.force_low(L.Wave(), int(a.built.marks["pid_end"] - BIT + 0.5 * BIT), int(a.built.marks["pid_end"] + 0.3 * BIT)))
    r.run_until(a.built.marks["pid_end"] + 3 * BIT)
    assert r.take() == [token("PIDFRM")]


def test_l10_a_glitch_before_a_response_field_is_a_framing_error():
    """A dominant glitch of a few cycles in the response space is taken for a start bit; the byte it starts has recessive
    samples (start bit 1): FRAMING, nothing committed, and the node is ready for the next header."""
    r = Rig(table={1: ent(2, False, True), F10: ent(1, True, True)}, bufs={F10: b"\x31"})
    a = r.frame_at(r.cycle + 3000, BIT, 1, data=bytes([0x41, 0x42]), enhanced=True, resp_space=30)
    g = a.built.marks["pid_end"] + 1.0 * BIT
    r.lb.add(L.force_low(L.Wave(), int(g), int(g + 6)))
    r.run_until(a.built.marks["frame_end"] + 3 * BIT)
    assert r.take() == [token("FRAMING", 1, 2)] and r.buf(1, 2) == bytes(2)
    f2, rep = pub(r, F10, 1)
    assert f2.tokens == [token("TXOK", F10, 1)]


# ---------------------------------------------------------------------------
# L11 spaces
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("space,gaps", [(0, [0, 0]), (3, [10, 0]), (30, [0, 30]), (62, [64, 80])])
def test_l11_response_and_inter_byte_spaces_of_a_master_response(space, gaps):
    """The node takes a response whatever its spaces are, also far beyond TResponse_Maximum (2.3.2: nodes shall not check
    that time; only a gap of BUS_IDLE = 4 s ends a frame)."""
    r = Rig(table={1: ent(2, False, True)})
    f = r.frame(BIT, 1, data=bytes([0x41, 0x42]), enhanced=True, resp_space=space, byte_gaps=gaps, tail_bits=3)
    assert f.tokens == [token("RXOK", 1, 2)] and r.buf(1, 2) == bytes([0x41, 0x42])


@pytest.mark.parametrize("sg", [0, 13.6, 60])
def test_l11_header_spaces_up_to_and_beyond_the_header_maximum(sg):
    """13.6 bit times is the whole slack of THeader_Maximum = 1.4 x 34 T; the node serves headers with 60 bit times too."""
    r = Rig(table={F10: ent(1, True, True)}, bufs={F10: b"\x31"})
    f, rep = pub(r, F10, 1, sync_gap=sg)
    assert f.tokens == [token("TXOK", F10, 1)]
    check_response(rep, b"\x31" + bytes([L.frame_checksum(F10, b"\x31", True)]))


# ---------------------------------------------------------------------------
# L12 bit time of the master after the sync field
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("scale", [1.0, 0.98, 1.02, 0.9505, 1.0553], ids=lambda s: f"{(s - 1) * 100:+.2f}pct")
def test_l12_master_bit_time_after_the_sync_inside_the_limits(scale):
    """FTOL_SYNC: every field after the sync field may differ from the sync-measured bit time by 2 % (Table 6.2); the
    node decodes the PID, the data and the checksum right to -4.95 % / +5.53 %."""
    r = Rig(table={1: ent(2, False, True)})
    f = r.frame(BIT, 1, data=bytes([0xA5, 0x3C]), enhanced=True, post_sync_scale=scale, tail_bits=3)
    assert f.tokens == [token("RXOK", 1, 2)] and r.buf(1, 2) == bytes([0xA5, 0x3C]), scale


@pytest.mark.parametrize("scale", [0.9495, 1.0558, 0.93, 1.08], ids=lambda s: f"{(s - 1) * 100:+.2f}pct")
def test_l12_master_bit_time_after_the_sync_beyond_the_limits(scale):
    """Just past the bound the stop bit (9.5 T after the start edge) is no longer sampled inside the field."""
    r = Rig(table={1: ent(2, False, True)})
    f = r.frame(BIT, 1, data=bytes([0xA5, 0x3C]), enhanced=True, post_sync_scale=scale, tail_bits=3)
    assert r.buf(1, 2) == bytes(2) and token("RXOK", 1, 2) not in f.tokens, scale


# ---------------------------------------------------------------------------
# L13 bit sample window (6.4.3)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("win", [(7 / 16, 9 / 16), (0.47, 0.53)], ids=["tEBS_9_16", "narrow"])
def test_l13_every_bit_is_sampled_inside_the_window(win):
    """Every data bit of the PID and of the response is right only from 7/16 T to 9/16 T (tBFS = 1/16 T, typical) -- or
    0.47 T .. 0.53 T -- of its bit time: the node decodes all of them, so its sampling instants lie inside."""
    r = Rig(table={1: ent(4, False, True)})
    d = bytes([0xA5, 0x5A, 0xFF, 0x00])
    f = r.frame(BIT, 1, data=d, enhanced=True, window=win, tail_bits=3)
    assert f.tokens == [token("RXOK", 1, 4)] and r.buf(1, 4) == d


@pytest.mark.parametrize("win", [(0.55, 0.70), (0.30, 0.45), (0.0, 0.40)], ids=["late", "early", "first_40pct"])
def test_l13_control_the_window_instrument_sees_a_sample_outside(win):
    """Control: with the valid part moved away from the middle of the bit the frame is not decoded (so the check above
    really measures where the node samples)."""
    r = Rig(table={1: ent(4, False, True)})
    d = bytes([0xA5, 0x5A, 0xFF, 0x00])
    f = r.frame(BIT, 1, data=d, enhanced=True, window=win, tail_bits=3)
    assert token("RXOK", 1, 4) not in f.tokens and r.buf(1, 4) == bytes(4)


@pytest.mark.parametrize("off,ok", [(0, True), (3, False), (-3, False)], ids=["centred", "3_cycles_late", "3_cycles_early"])
def test_l13_sample_point_is_within_2_cycles_of_the_middle_of_the_bit(off, ok):
    """Every data bit of the PID and of the response is right only from 2 cycles before to 2 cycles after the middle of the
    bit (a 4-cycle window; moved `off` cycles): all of them decode when it is centred -- every sample lies within 2 cycles of
    the middle of the bit -- and none of the frames decodes when it is moved 3 cycles either way (the node samples neither
    3 cycles early nor 3 cycles late of that)."""
    r = Rig(table={1: ent(4, False, True)})
    d = bytes([0xA5, 0x5A, 0xFF, 0x00])
    win = (0.5 + (off - 2) / BIT, 0.5 + (off + 2) / BIT)
    f = r.frame(BIT, 1, data=d, enhanced=True, window=win, tail_bits=3)
    assert (f.tokens == [token("RXOK", 1, 4)] and r.buf(1, 4) == d) == ok, (off, f.tokens)


# ---------------------------------------------------------------------------
# L14 wake up
# ---------------------------------------------------------------------------

def wake(rig, width_word, settle=40000):
    """Push the host command, run until the pulse has ended, return (pulses on TXD, pulses on the bus, tokens)."""
    t0 = rig.cycle
    assert rig.m.push((CMD_WAKEUP << 24) | width_word)
    w = min(max(width_word, 12500), 250000)
    rig.run_until(t0 + 30000 + w + settle)
    txp = [p for p in L.wake_pulses(rig.lb.tx_wave(), 100) if p[0] >= t0]
    assert not txp or txp[0][0] - t0 <= 25000 + 300          # the host FIFO is looked at every 0.5 ms (POLL)
    busp = [p for p in L.wake_pulses(rig.lb.bus_wave(), 100) if p[0] >= t0]
    return txp, busp, rig.take()


@pytest.mark.parametrize("req,exact", [(12500, 12500), (12501, 12501), (100000, 100000), (250000, 250000), (100, 12500),
                                       (0, 12500), (12499, 12500), (250001, 250000), (0xFFFFFF, 250000)])
def test_l14_wake_up_pulse_is_exact_and_clamped(req, exact):
    """The host command 0x01 << 24 | width makes TXD dominant for exactly `width` cycles by two timed writes (timed
    outputs, ISA 4.5), clamped to the 250 us .. 5 ms of 2.6.2; the WAKEUP token follows; the node serves frames after it."""
    r = Rig(table={F10: ent(1, True, True)}, bufs={F10: b"\x31"})
    txp, busp, toks = wake(r, req)
    assert len(txp) == 1 and txp[0][1] == exact, txp
    assert [p[1] for p in busp] == [exact]
    assert toks == [token("WAKEUP")]
    assert L.WAKE_MIN_S * L.CLK_HZ <= exact <= L.WAKE_MAX_S * L.CLK_HZ
    assert not r.late
    if req in (12500, 0xFFFFFF):
        f, rep = pub(r, F10, 1)
        assert f.tokens == [token("TXOK", F10, 1)]
        check_response(rep, b"\x31" + bytes([L.frame_checksum(F10, b"\x31", True)]))


@pytest.mark.parametrize("width,token_wanted", [(12500, False), (28643, False), (28644, True), (100000, True)])
def test_l14_a_wake_up_pulse_from_another_node_is_not_reported(width, token_wanted):
    """The node reports no received wake-up (the host learns of it from the transceiver): a dominant pulse shorter than the
    break threshold (K = 11 NOMT = 28644 cycles = 573 us at the default nominal bit time) is silent, one of K or more
    cycles is taken for a break and ends as a SYNC error (no sync field follows); the next header is served."""
    r = Rig(table={F10: ent(1, True, True)}, bufs={F10: b"\x6B"})
    t0 = r.cycle + 3000
    r.lb.add(L.force_low(L.Wave(), t0, t0 + width))
    r.run_until(t0 + 3 * width + 60000)               # a break is given up two break lengths after its end
    assert r.take() == ([token("SYNC")] if token_wanted else [])
    f, rep = pub(r, F10, 1)
    assert f.tokens == [token("TXOK", F10, 1)]


def test_l14_unknown_host_command_is_counted_and_harmless():
    r = Rig(table={F10: ent(1, True, True)}, bufs={F10: b"\x31"})
    for w in (0x7F000001, 0x02000000, 0):
        assert r.m.push(w)
    r.tick(80000)
    assert r.take() == [] and r.counters()["CMD"] == 3
    assert L.wake_pulses(r.lb.tx_wave(), 100) == []
    f, rep = pub(r, F10, 1)
    assert f.tokens == [token("TXOK", F10, 1)]


# ---------------------------------------------------------------------------
# L15 bit rate steps
# ---------------------------------------------------------------------------

def _hop_rig(words=None):
    """ID 0x20 is not served: a header for it parses completely (sync, PID, table) and counts IGN -- 34 bit times."""
    return Rig(words=words, table={}, clear_table=True)


def _hdr(r, bit, fid=0x20, **kw):
    n0 = r.counters()["IGN"]
    r.frame(bit, fid, tail_bits=2, **kw)
    return r.counters()["IGN"] - n0


def test_l15_steps_to_a_slower_rate_and_to_slightly_faster_rates_are_followed_at_once():
    """K = 11 local bit times of the previous frame: a step to a slower rate (any), or to a faster one up to
    13 T_new >= 11 T_old (+18.18 %), is followed without waiting for the bus to go idle; a step beyond that is not (the
    break is shorter than K), and the node then keeps K until the next header it does see."""
    r = _hop_rig()
    seq = [9600, 4800, 5600, 6500, 7500, 8600]       # slower, then four steps of +15.6 .. +16.7 % each
    assert [_hdr(r, L.bit_for_baud(b)) for b in seq] == [1] * 6
    assert r.word(V_S) == pytest.approx(8 * L.bit_for_baud(8600), abs=2)
    assert _hdr(r, L.bit_for_baud(12000)) == 0       # +39.5 %: 13 T_new < 11 T_old
    assert _hdr(r, L.bit_for_baud(9000)) == 1        # +4.7 %
    assert r.word(V_S) == pytest.approx(8 * L.bit_for_baud(9000), abs=2)


def test_l15_a_step_to_a_much_faster_rate_is_followed_after_the_idle_time():
    """Variant with IDLE_RST = 6 ms: after the bus has been quiet that long the threshold is the nominal one again, so a
    break at any LIN rate is detected (the shipped 100 ms is S7)."""
    words = patched(IDLE_EQUS)
    r = _hop_rig(words)
    assert _hdr(r, L.bit_for_baud(4800)) == 1
    assert _hdr(r, L.bit_for_baud(20000), lead=3000) == 0           # K = 11 * 10417 -> missed
    r.tick(300000 + 30000)                                          # idle: back to K = 11 * NOMT
    assert r.word(V_TBRK) == 11 * NOMT
    assert _hdr(r, L.bit_for_baud(20000), lead=3000) == 1
    assert r.word(V_TBRK) == (11 * r.word(V_S)) >> 3


def test_l15_the_idle_time_counts_from_the_last_frame_after_a_subscribed_one():
    """The shipped IDLE_RST (100 ms) with TIME already past it when a subscribed frame ends: the break threshold stays
    K = floor(11 S / 8) of that frame while the bus idles for 1.2 ms (the idle clock restarted at the frame's end), so a
    dominant pulse of 7.7 bit times at 9600 bit/s is no break and no SYNC error (the node once read the checksum byte as
    the time of the last bus activity and fell back to 11 NOMT at the next poll)."""
    bit = L.bit_for_baud(9600)
    r = Rig(table={1: ent(2, False, True)}, time0=6_000_000)
    f = sub(r, 1, [0x41, 0x42], bit=bit, tail=3)
    assert f.tokens == [token("RXOK", 1, 2)]
    K = (11 * r.word(V_S)) >> 3
    assert r.word(V_TBRK) == K
    r.tick(60000)                                   # 1.2 ms of silence: two polls
    assert r.word(V_TBRK) == K and K > 11 * NOMT
    t0 = r.cycle + 1000
    r.lb.add(L.force_low(L.Wave(), t0, t0 + 40000))
    r.run_until(t0 + 40000 + 60 * 5208)
    assert r.take() == [] and r.counters()["SYNC"] == 0


# ---------------------------------------------------------------------------
# L16 TIME and the second thread
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("time0", [0x7FFF_E000, 0xFFFF_E000, 1], ids=["through_2e31", "through_2e32", "odd_phase"])
def test_l16_time_wrap_and_start_phase(time0):
    """TIME crossing 2^31 or 2^32 inside a frame, and an odd TIME at the first issue slot: the frame is served as at 0."""
    r = Rig(table={1: ent(2, False, True), F10: ent(2, True, True)}, bufs={F10: b"\x31\x32"}, time0=time0)
    f, rep = pub(r, F10, 2)
    assert f.tokens == [token("TXOK", F10, 2)]
    check_response(rep, b"\x31\x32" + bytes([L.frame_checksum(F10, b"\x31\x32", True)]))
    f = sub(r, 1, [0x41, 0x42])
    assert f.tokens == [token("RXOK", 1, 2)]


def test_l16_thread_1_runs_undisturbed_beside_the_node():
    """A counting loop on thread 1 (its stores take the memory port every other slot): the node's frames are exact and the
    loop keeps counting."""
    t1 = tasm_words("""
        li      r2, 0x900
loop:   addi    r1, r1, 1
        sw      r1, [r2 + 0]
        b       loop
""")
    r = Rig(table={1: ent(2, False, True), F10: ent(2, True, True)}, bufs={F10: b"\x31\x32"}, thread1=0x200,
            extra=[(0x200, t1)])
    f, rep = pub(r, F10, 2)
    check_response(rep, b"\x31\x32" + bytes([L.frame_checksum(F10, b"\x31\x32", True)]), dev=0.001)
    c1 = r.word(0x900)
    f = sub(r, 1, [0x41, 0x42])
    assert f.tokens == [token("RXOK", 1, 2)]
    assert r.word(0x900) > c1 > 1000
    assert not r.late and not r.m.threads[1].late


def tasm_words(text):
    from tools.tempo import asm as tasm
    return tasm.assemble(text)


# ---------------------------------------------------------------------------
# L17 no inter-frame space
# ---------------------------------------------------------------------------

def test_l17_break_right_after_the_last_stop_bit_of_a_published_frame():
    """Inter-frame space 0 (2.4.1: non-negative): the next break starts at the nominal end of the node's checksum stop bit."""
    r = Rig(table={F10: ent(2, True, True), F10 + 1: ent(2, True, True)}, bufs={F10: b"\x31\x32", F10 + 1: b"\x51\x52"})
    t0 = r.cycle + 3000
    a = r.frame_at(t0, BIT, F10)
    end_a = a.built.marks["pid_end"] + (1 + 30) * BIT
    b = r.frame_at(end_a, BIT, F10 + 1)
    r.run_until(b.built.marks["pid_end"] + ptail(2) * BIT)
    assert r.take() == [token("TXOK", F10, 2), token("TXOK", F10 + 1, 2)]
    rep = L.response_report(r.lb.bus_wave(), b.built.marks["pid_end"], BIT, 2)
    check_response(rep, b"\x51\x52" + bytes([L.frame_checksum(F10 + 1, b"\x51\x52", True)]))


def test_l17_break_right_after_the_last_stop_bit_of_a_subscribed_frame():
    r = Rig(table={1: ent(2, False, True), F10: ent(2, True, True)}, bufs={F10: b"\x31\x32"})
    t0 = r.cycle + 3000
    a = r.frame_at(t0, BIT, 1, data=bytes([0x41, 0x42]), enhanced=True)
    b = r.frame_at(a.built.marks["frame_end"], BIT, F10)
    r.run_until(b.built.marks["pid_end"] + ptail(2) * BIT)
    assert r.take() == [token("RXOK", 1, 2), token("TXOK", F10, 2)]
    assert r.buf(1, 2) == b"\x41\x42"


# ---------------------------------------------------------------------------
# L18 table, buffers and the host port
# ---------------------------------------------------------------------------

def test_l18_the_table_is_read_at_every_header():
    r = Rig(table={}, clear_table=True)
    d = bytes([1, 2, 3])
    f = sub(r, 0x20, d)
    assert f.tokens == [] and r.counters()["IGN"] == 1 and r.buf(0x20, 3) == bytes(3)
    r.set_table(0x20, ent(3, False, True))
    f = sub(r, 0x20, d)
    assert f.tokens == [token("RXOK", 0x20, 3)] and r.buf(0x20, 3) == d
    r.set_table(0x20, ent(0, False, True))
    f = sub(r, 0x20, d)
    assert f.tokens == [] and r.counters()["IGN"] == 2
    r.set_table(0x20, ent(9, False, True))                    # length 9 is no valid entry
    f = sub(r, 0x20, d)
    assert f.tokens == [] and r.counters()["IGN"] == 3
    r.set_table(0x20, ent(3, True, False))                    # now published, classic
    r.set_buf(0x20, d)
    f, rep = pub(r, 0x20, 3)
    check_response(rep, d + bytes([L.checksum(d)]))
    assert f.tokens == [token("TXOK", 0x20, 3)]


def test_l18_c2h_full_drops_tokens_and_counts_them():
    """The host does not drain: the 4-entry C2H FIFO fills, further tokens are dropped (PUSHNB) and counted in DROP, the
    frames themselves are all served."""
    r = Rig(table={1: ent(1, False, True)}, drain=False)
    bit = L.bit_for_baud(20000)
    for i in range(6):
        f = r.frame(bit, 1, data=bytes([i + 1]), enhanced=True, tail_bits=3)
        assert r.buf(1, 1) == bytes([i + 1])
    c = r.counters()
    assert c["RXOK"] == 6 and c["DROP"] == 2
    assert len(r.m.c2h) == 4
    assert [untoken(w) for w in r.m.c2h] == [("RXOK", 1, 1)] * 4


# ---------------------------------------------------------------------------
# L19 random sequences against the reference slave
# ---------------------------------------------------------------------------

def random_session(seed: int, nframes: int, rates=(10000, 20000), faults: bool = True):
    """A seeded random table and `nframes` random master frames (rate, id, data, spaces, break length, deviation after the
    sync, and faults: wrong checksum, dominant stop bit, truncated response, bit error under a transmitted bit, bad PID
    parity, ids nobody serves).  The expected tokens, buffers and responses come from L.SlaveRef.  Returns the rig."""
    rnd = random.Random(seed)
    table = {}
    for fid in rnd.sample(range(0x3C), 5):
        table[fid] = ent(rnd.randrange(1, 9), rnd.random() < 0.5, rnd.random() < 0.7)
    table[0x3C] = ent(8, False, rnd.random() < 0.5)
    table[0x3D] = ent(8, True, rnd.random() < 0.5)
    bufs = {fid: bytes(rnd.choice((0, 0xFF, rnd.randrange(256))) for _ in range(8)) if e & 0x10 else bytes(8)
            for fid, e in table.items()}
    r = Rig(table=table, bufs=bufs, clear_table=True)
    ref = table_ref(table, bufs)
    served = sorted(table)
    expected: list[int] = []
    got: list[int] = []
    base = rnd.uniform(*rates)                  # one cluster rate; per frame +-7 % so no step exceeds the +18 % of L15
    for i in range(nframes):
        bit = L.bit_for_baud(base * rnd.uniform(0.93, 1.07))
        common = dict(break_bits=rnd.choice((13, 13, 14, 17)), delim_bits=rnd.choice((1, 1, 2, 3)),
                      sync_gap=rnd.choice((0, 0, 1.5, 5)), post_sync_scale=1 + rnd.uniform(-0.015, 0.015))
        scale = common["post_sync_scale"]
        roll = rnd.random() if faults else 1.0
        if roll < 0.08:                                                     # an id nobody serves
            fid = rnd.choice([x for x in range(64) if x not in table])
            got += r.frame(bit, fid, tail_bits=2, **common).tokens
            continue
        fid = rnd.choice(served)
        n, publishes, enh = ref.table[fid]
        if roll < 0.14:                                                     # bad PID parity: ignored, reported
            bad = L.pid(fid) ^ (1 << rnd.randrange(8))
            assert L.fid_of(bad) is None
            got += r.frame(bit, fid, pid_byte=bad, tail_bits=2, **common).tokens
            expected.append((ST["PARITY"] << 8) | (bad & 0x3F))
            continue
        if publishes:
            want = ref.tx_response(fid)
            b = L.build_frame(r.cycle + 3000, bit, fid, **common)
            r.lb.add(b.wave)
            force = None
            if roll < 0.22:                                                 # a bit error under a recessive bit
                k = rnd.randrange(len(want))
                force = (k, rnd.choice([j for j in range(8) if (want[k] >> j) & 1] + [8]))
                g0 = b.marks["pid_end"] + bit + force[0] * 10 * bit + (1 + force[1]) * bit + 0.25 * bit
                r.lb.add(L.force_low(L.Wave(), int(g0), int(g0 + bit)))
            r.run_until(b.marks["pid_end"] + ptail(n) * bit)
            got += r.take()
            if force:
                expected.append(token("BITERR", fid, n))
                ref.tx_done(fid, False)
            else:
                rep = L.response_report(r.lb.bus_wave(), b.marks["pid_end"], bit * scale, n)
                check_response(rep, want, space=(0.8, 1.2), gap=0.21, dev=L.FTOL_SYNC)   # master drift <= 1.5 % after sync
                ref.tx_done(fid, True)
                expected.append(token("TXOK", fid, n))
            continue
        data = bytes(rnd.choice((0, 0xFF, rnd.randrange(256))) for _ in range(n))
        stop_err, send, chk_xor = (), None, 0
        if roll < 0.40:
            kind = rnd.choice(("chk", "stop", "short", "none"))
            if kind == "chk":
                chk_xor = rnd.randrange(1, 256)
            elif kind == "stop":
                stop_err = (rnd.randrange(n + 1),)
            elif kind == "short":
                send = rnd.randrange(1, n + 1)
            else:
                send = 0
        gaps = [rnd.choice((0, 0, 1, 2)) for _ in range(n)]
        for e in stop_err:                                                  # a dominant stop bit needs a recovery bit
            if e < n:
                gaps[e] = max(gaps[e], 1.0)
        b = L.build_frame(r.cycle + 3000, bit, fid, data=data, byte_gaps=gaps, chk_xor=chk_xor, stop_err=stop_err,
                          send=send, resp_space=rnd.choice((0, 0, 1, 3)), enhanced=enh, **common)
        r.lb.add(b.wave)
        r.run_until(b.marks["frame_end"] + 3 * bit)
        got += r.take()
        sent = [x for x in b.fields if x[0].startswith("data") or x[0] == "chk"]
        out = ref.rx_response(fid, [(v, i not in stop_err) for i, (_, v, _, _) in enumerate(sent)])
        want_tok = {"rx_ok": "RXOK", "checksum": "CHK", "framing": "FRAMING", "short": "SHORT"}.get(out)
        if want_tok:
            expected.append(token(want_tok, fid, n))
    got += r.frame(L.bit_for_baud(base), 0x3F if 0x3F not in table else 0x3E, tail_bits=2).tokens   # flush a pending SHORT
    assert got == expected, ([hex(t) for t in got], [hex(t) for t in expected])
    for fid, e in table.items():
        assert r.buf(fid, e & 15) == (ref.buffers.get(fid, bytes(8)) + bytes(8))[:e & 15], fid
    assert not r.late
    return r


@pytest.mark.parametrize("seed", [9, 22])
def test_l19_random_sequence(seed):
    """Seeds 9 and 22 between them produce every status of the standard's frame processor (RXOK, TXOK, CHK, FRAMING, SHORT,
    BITERR, PARITY) and unserved identifiers."""
    r = random_session(seed, 10)
    print(f"L19 seed {seed}: {r.counters()}")


# ---------------------------------------------------------------------------
# L21 BUS_IDLE
# ---------------------------------------------------------------------------

def test_l21_a_frame_waiting_for_a_field_ends_after_bus_idle():
    """Variant with BUS_IDLE = 8 ms (the shipped 4 s of 2.6.3 is pinned by test_l00_shipped_idle_constants_and_variants; no test waits it out): the master stops after the first field of a three-field
    response and never sends a header again; BUS_IDLE after the last edge the node reports SHORT, goes back to hunting
    and serves the next header.  Within the time (a gap of 5 ms here) the same response completes."""
    words = patched(BUSIDLE_EQUS)
    r = Rig(words=words, table={1: ent(2, False, True), F10: ent(1, True, True)}, bufs={F10: b"\x31"})
    f = r.frame(BIT, 1, data=bytes([0x41, 0x42]), enhanced=True, byte_gaps=[250000 / BIT, 0], tail_bits=3)
    assert f.tokens == [token("RXOK", 1, 2)]                                  # a 5 ms gap is inside BUS_IDLE
    a = r.frame_at(r.cycle + 3000, BIT, 1, data=bytes([0x41, 0x42]), enhanced=True, send=1)
    r.run_until(a.built.marks["resp_end"] + 300000)
    assert r.take() == []                                                     # not yet: 6 ms of silence
    r.run_until(a.built.marks["resp_end"] + 400000 + 4000)
    assert r.take() == [token("SHORT", 1, 2)]
    f2, rep = pub(r, F10, 1)
    assert f2.tokens == [token("TXOK", F10, 1)]


# ---------------------------------------------------------------------------
# L22 a transceiver's loop delay
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("baud", [20000, 19200])
def test_l22_transceiver_loop_delay(baud):
    """A LIN transceiver delays TXD to the bus and the bus to RXD by up to 6 us each (300 cycles): the node's own response
    is read back through the 600-cycle loop and compares right, the response leaves exactly the loop delay later than with
    the 2-cycle ideal pad of the other tests, a subscribed frame is received, and a header is served."""
    d = 300
    bit = L.bit_for_baud(baud)
    r = Rig(table={F10: ent(4, True, True), F10 + 1: ent(2, False, True)}, bufs={F10: b"\x11\x22\x33\x44"}, d_tx=d, d_rx=d)
    f, rep = pub(r, F10, 4, bit=bit)
    assert f.tokens == [token("TXOK", F10, 4)], [untoken(x) for x in f.tokens]
    assert bytes(rep["values"]) == b"\x11\x22\x33\x44" + bytes([L.frame_checksum(F10, b"\x11\x22\x33\x44", True)])
    check_published_timing(r, f, rep, extra=2 * (d - 1))
    f = sub(r, F10 + 1, [0xA5, 0x5A], bit=bit)
    assert f.tokens == [token("RXOK", F10 + 1, 2)] and r.buf(F10 + 1, 2) == b"\xA5\x5A"
    print(f"L22 {baud} bit/s, TXD-to-bus and bus-to-RXD {d} cycles each: response space {rep['response_space']:.4f} bit")


# ---------------------------------------------------------------------------
# L20 mutants of the firmware, each killed by a designated check
# ---------------------------------------------------------------------------

def _problems(fn):
    """Wrap a killer written with asserts: the list of problems it finds (a raise counts as one)."""
    def run(words):
        try:
            fn(words)
        except (AssertionError, TimeoutError) as e:     # a failed assertion, or the rig's own timeout (lin_iss_rig); anything else propagates
            return [f"{type(e).__name__}: {str(e)[:160]}"]
        return []
    return run


def _hdr_only(r, bit, **kw):
    """A header for the unserved id 0x20 (34 bit times): returns the IGN count it added and the SYNC count."""
    c0 = r.counters()
    r.frame(bit, 0x20, tail_bits=2, **kw)
    c1 = r.counters()
    return c1["IGN"] - c0["IGN"], c1["SYNC"] - c0["SYNC"]


def k_ref(words):
    r = Rig(words=words, clear_table=True, table={2: ent(2, True, True), 1: ent(2, False, True)}, bufs={2: b"\x5A\xC3"})
    f, rep = pub(r, 2, 2)
    check_response(rep, b"\x5A\xC3" + bytes([L.frame_checksum(2, b"\x5A\xC3", True)]))
    assert f.tokens == [token("TXOK", 2, 2)]
    f = sub(r, 1, [0xA5, 0x3C])
    assert f.tokens == [token("RXOK", 1, 2)] and r.buf(1, 2) == bytes([0xA5, 0x3C])
    assert r.word(V_FLAGS) == 1 and not r.late


def k_diag(words):
    d = bytes([1, 2, 3, 4, 5, 6, 7, 8])
    r = Rig(words=words, clear_table=True, table={0x3C: ent(8, False, True), 0x3D: ent(8, True, True), 0x30: ent(2, False, True),
                                                   0x31: ent(2, True, False)}, bufs={0x3D: d, 0x31: b"\x10\x20"})
    assert sub(r, 0x3C, d, enhanced=False).tokens == [token("RXOK", 0x3C, 8)]
    f, rep = pub(r, 0x3D, 8)
    check_response(rep, d + bytes([L.checksum(d)]))
    assert sub(r, 0x30, [0x41, 0x42], enhanced=False).tokens == [token("CHK", 0x30, 2)]
    f, rep = pub(r, 0x31, 2)
    check_response(rep, b"\x10\x20" + bytes([L.checksum(b"\x10\x20")]))


def k_pidchk(words):
    for b in range(256):
        regs, _ = call_sub("pidchk", {1: b}, words=words)
        assert regs[6] == b & 0x3F and (regs[3] == 0) == (L.fid_of(b) is not None), hex(b)


def k_chksum(words):
    rnd = random.Random(11)
    for _ in range(120):
        n = rnd.randrange(0, 9)
        d = bytes(rnd.choice((0, 0xFF, rnd.randrange(256))) for _ in range(n))
        init = rnd.choice((0, rnd.randrange(256)))
        w = d + bytes(8 - n)
        regs, _ = call_sub("chksum", {3: init, 5: n}, {RXTMP: int.from_bytes(w[:4], "little"),
                                                       RXTMP + 4: int.from_bytes(w[4:], "little")}, words=words)
        assert regs[3] == (L.checksum(d, init) if init else L.checksum(d)), (d.hex(), init)


def k_parity_hdr(words):
    r = Rig(words=words, clear_table=True, table={F10: ent(1, True, True)}, bufs={F10: b"\x77"})
    f = r.frame(BIT, F10, pid_byte=L.pid(F10) ^ 0x40, tail_bits=ptail(1))
    assert f.tokens == [(ST["PARITY"] << 8) | F10] and f.response(1)["n"] == 0


def k_break(words):
    K = 11 * NOMT
    r = Rig(words=words, clear_table=True, table={F10: ent(1, True, True)}, bufs={F10: b"\x6B"})
    assert _break_frame(r, BIT, K - 1).tokens == []
    assert _break_frame(r, BIT, K).tokens == [token("TXOK", F10, 1)]
    bit = L.bit_for_baud(10000)                          # the measured threshold, not the nominal one
    r = Rig(words=words, clear_table=True)
    assert _hdr_only(r, bit) == (1, 0)
    Km = (11 * r.word(V_S)) >> 3
    assert _hdr_only(r, bit, break_bits=(Km - 1) / bit) == (0, 0)
    assert _hdr_only(r, bit, break_bits=Km / bit) == (1, 0)


def k_sync_tol(words):
    r = Rig(words=words, clear_table=True)
    assert _hdr_only(r, BIT, sync_shift=(0, 0, 325, 0, 0)) == (1, 0)
    assert _hdr_only(r, BIT, sync_shift=(0, 0, 326, 0, 0)) == (0, 1)


def k_sync_cut(words):
    r = Rig(words=words, clear_table=True, table={F10: ent(2, True, True)}, bufs={F10: b"\x31\x32"})
    a = L.build_frame(r.cycle + 3000, BIT, F10)
    r.lb.add(_truncate(a.wave, a.marks["sync_start"] + 0.5 * BIT))
    r.run_until(a.marks["pid_end"] + 14 * BIT)
    f, rep = pub(r, F10, 2)
    assert f.tokens == [token("SYNC"), token("TXOK", F10, 2)]


def k_range(words):
    bit = 2400.0 - 0.125
    r = Rig(words=words, clear_table=True, nomt=2400)
    assert _hdr_only(r, bit) == (0, 1)
    assert _hdr_only(r, 2400.0) == (1, 0)


def _bit_error(words):
    """A published frame of two 0xFF bytes with the bus held dominant under a recessive data bit of the first byte."""
    r = Rig(words=words, clear_table=True, table={F10: ent(2, True, False)}, bufs={F10: b"\xFF\xFF"})
    b = L.build_frame(r.cycle + 3000, BIT, F10)
    r.lb.add(b.wave)
    g0 = b.marks["pid_end"] + BIT + (1 + 3) * BIT + 0.25 * BIT
    r.lb.add(L.force_low(L.Wave(), int(g0), int(g0 + BIT)))
    r.run_until(b.marks["pid_end"] + ptail(2) * BIT)
    assert r.take() == [token("BITERR", F10, 2)]
    return r, b


def _wake_reaches_the_bus(r):
    """A wake-up request right after a frame: TXD is released, so the 20000-cycle pulse is on TXD and on the bus."""
    txp, busp, toks = wake(r, 20000)
    assert len(txp) == 1 and txp[0][1] == 20000 and [p[1] for p in busp] == [20000] and toks == [token("WAKEUP")], \
        (txp, busp, [untoken(x) for x in toks])


def k_biterr_wake(words):
    r, _ = _bit_error(words)
    _wake_reaches_the_bus(r)


def k_tx_wake(words):
    r = Rig(words=words, clear_table=True, table={F10: ent(2, True, True)}, bufs={F10: b"\x31\x32"})
    f, rep = pub(r, F10, 2)
    assert f.tokens == [token("TXOK", F10, 2)]
    _wake_reaches_the_bus(r)


def k_biterr(words):
    r, b = _bit_error(words)
    byte_end = b.marks["pid_end"] + BIT + 10 * BIT
    assert [c for c in r.lb.bus_wave().falls(int(byte_end + 0.6 * BIT)) if c < b.marks["pid_end"] + ptail(2) * BIT] == []
    f2, rep = pub(r, F10, 2)
    assert f2.tokens == [token("TXOK", F10, 2)]


def k_short(words):
    r = Rig(words=words, clear_table=True, table={1: ent(2, False, True), F10: ent(2, True, True)}, bufs={F10: b"\x31\x32"})
    r.frame(BIT, 1, data=bytes([0x41, 0x42]), enhanced=True, send=1, tail_bits=0)
    f2, rep = pub(r, F10, 2)
    assert f2.tokens == [token("SHORT", 1, 2), token("TXOK", F10, 2)]
    f3, rep = pub(r, F10, 2)
    assert f3.tokens == [token("TXOK", F10, 2)]            # the abort is reported once


def k_framing(words):
    r = Rig(words=words, clear_table=True, table={1: ent(2, False, True), F10: ent(1, True, True)}, bufs={F10: b"\x31"})
    f = r.frame(BIT, 1, data=bytes([0x41, 0x42]), enhanced=True, stop_err=(1,), byte_gaps=[0.0, 1.0], tail_bits=3)
    assert f.tokens == [token("FRAMING", 1, 2)] and r.buf(1, 2) == bytes(2)
    f = r.frame(BIT, 1, data=bytes([0x00, 0x42]), enhanced=True, stop_err=(0,), byte_gaps=[1.0, 1.0], tail_bits=3)
    assert f.tokens == [token("FRAMING", 1, 2)]                # eight zero bits and a dominant stop bit: not a break
    a = r.frame_at(r.cycle + 3000, BIT, 1, data=bytes([0x41, 0x42]), enhanced=True, resp_space=30)
    g = a.built.marks["pid_end"] + 1.0 * BIT
    r.lb.add(L.force_low(L.Wave(), int(g), int(g + 6)))      # a glitch in the response space
    r.run_until(a.built.marks["frame_end"] + 3 * BIT)
    assert r.take() == [token("FRAMING", 1, 2)] and r.buf(1, 2) == bytes(2)


def k_window(words):
    r = Rig(words=words, clear_table=True, table={1: ent(4, False, True)})
    d = bytes([0xA5, 0x5A, 0xFF, 0x00])
    f = r.frame(BIT, 1, data=d, enhanced=True, window=(0.47, 0.53), tail_bits=3)
    assert f.tokens == [token("RXOK", 1, 4)] and r.buf(1, 4) == d


def k_deviation(words):
    for scale, ok in ((0.9505, True), (0.9495, False), (1.0553, True), (1.0558, False)):
        r = Rig(words=words, clear_table=True, table={1: ent(2, False, True)})
        f = r.frame(BIT, 1, data=bytes([0xA5, 0x3C]), enhanced=True, post_sync_scale=scale, tail_bits=3)
        assert (f.tokens == [token("RXOK", 1, 2)]) == ok, scale


def k_wake(words):
    for req, exact in ((100, 12500), (250001, 250000), (12501, 12501)):
        r = Rig(words=words, clear_table=True)
        txp, busp, toks = wake(r, req)
        assert len(txp) == 1 and txp[0][1] == exact and toks == [token("WAKEUP")], (req, txp, toks)


def k_ifs0(words):
    r = Rig(words=words, clear_table=True, table={F10: ent(2, True, True), F10 + 1: ent(2, True, True)},
            bufs={F10: b"\x31\x32", F10 + 1: b"\x51\x52"})
    a = r.frame_at(r.cycle + 3000, BIT, F10)
    b = r.frame_at(a.built.marks["pid_end"] + (1 + 30) * BIT, BIT, F10 + 1)
    r.run_until(b.built.marks["pid_end"] + ptail(2) * BIT)
    assert r.take() == [token("TXOK", F10, 2), token("TXOK", F10 + 1, 2)]


def k_table(words):
    r = Rig(words=words, clear_table=True, table={0x20: ent(0, False, True), 0x21: ent(9, False, True)})
    for fid in (0x20, 0x21):
        assert sub(r, fid, [1, 2, 3]).tokens == []
    assert r.counters()["IGN"] == 2


def k_c2h(words):
    r = Rig(words=words, clear_table=True, table={1: ent(1, False, True)}, drain=False)
    bit = L.bit_for_baud(20000)
    for i in range(5):
        r.frame(bit, 1, data=bytes([i + 1]), enhanced=True, tail_bits=3)
    assert r.counters()["DROP"] == 1 and len(r.m.c2h) == 4


def k_idle(words):
    r = _hop_rig(words)
    assert _hdr(r, L.bit_for_baud(4800)) == 1
    assert _hdr(r, L.bit_for_baud(20000), lead=3000) == 0
    r.tick(300000 + 30000)
    assert _hdr(r, L.bit_for_baud(20000), lead=3000) == 1


def k_bus_idle(words):
    r = Rig(words=words, clear_table=True, table={1: ent(2, False, True)})
    a = r.frame_at(r.cycle + 3000, BIT, 1, data=bytes([0x41, 0x42]), enhanced=True, send=1)
    r.run_until(a.built.marks["resp_end"] + 400000 + 4000)
    assert r.take() == [token("SHORT", 1, 2)]


def k_idle_after_frames(words):
    """IDLE_RST = 300000 build, TIME already past it: after a subscribed, a checksum-error and a published frame the break
    threshold stays floor(11 S / 8) through 1.2 ms of silence (the idle clock starts at the end of the frame), and is
    11 NOMT after IDLE_RST of silence."""
    bit = L.bit_for_baud(9600)
    r = Rig(words=words, clear_table=True, table={1: ent(2, False, True), F10: ent(1, True, True)}, bufs={F10: b"\x31"},
            time0=400000)
    for kind in ("rx", "chk", "tx"):
        if kind == "tx":
            f = r.frame(bit, F10, tail_bits=ptail(1))
        else:
            f = r.frame(bit, 1, data=b"\x41\x42", enhanced=True, chk_xor=1 if kind == "chk" else 0, tail_bits=3)
        assert len(f.tokens) == 1, (kind, f.tokens)
        K = (11 * r.word(V_S)) >> 3
        r.tick(60000)
        assert r.word(V_TBRK) == K, (kind, r.word(V_TBRK), K)
    r.tick(300000 + 30000)
    assert r.word(V_TBRK) == 11 * NOMT


def k_long_delimiter(words):
    """2.3.2: the break field may take the whole 13.6 T of THeader_Maximum slack: a 13 T break with a 14.6 T delimiter is a
    legal header and is served."""
    r = Rig(words=words, clear_table=True, table={F10: ent(1, True, True)}, bufs={F10: b"\x6B"})
    f = r.frame(BIT, F10, break_bits=13, delim_bits=14.6, tail_bits=ptail(1))
    assert f.tokens == [token("TXOK", F10, 1)], [untoken(x) for x in f.tokens]


def k_delimiter_max(words):
    """The delimiter's upper end: 2 x break - 1 cycles served, 2 x break + 1 a SYNC error (at both issue-slot phases)."""
    w = L.build_frame(0, BIT, 0x20).wave
    brk = w.rises()[0] - w.falls()[0]
    for lead in (3000, 3001):
        for off, want in ((-1, (1, 0)), (1, (0, 1))):
            r = Rig(words=words, clear_table=True)
            c0 = r.counters()
            r.frame(BIT, 0x20, delim_bits=delim_bits_for(13, 2 * brk + off), tail_bits=2, lead=lead)
            c1 = r.counters()
            assert (c1["IGN"] - c0["IGN"], c1["SYNC"] - c0["SYNC"]) == want, (lead, off)


def k_idle_reset_keeps_a_latched_edge(words):
    """IDLE_RST = 300000 build.  A break whose falling edge falls around the idle reset is served: the reset must not
    re-arm (clear) the edge watcher.  The reset is located on a reference run (a header at 20000 bit/s sets K = 27500, the
    reset sets 11 NOMT = 28644): `poll` is the entry the idle check hangs on; breaks are placed from 12 cycles before to 66 cycles after
    the last poll before the reset (the mutant that re-arms the watcher loses 0 .. 30), every one must be served."""
    poll_pc = symbols(words)["poll"] >> 2
    bit20 = L.bit_for_baud(20000)
    ref = Rig(words=words, clear_table=True)
    _hdr(ref, bit20)
    assert ref.word(V_TBRK) != 11 * NOMT
    c_poll = None
    while ref.word(V_TBRK) != 11 * NOMT:
        if ref.m.threads[0].pc == poll_pc:
            c_poll = ref.cycle
        ref.tick(1)
        assert ref.cycle < 2_000_000, "no idle reset"
    assert c_poll is not None
    lost = []
    for k in range(-12, 72, 6):
        r = Rig(words=words, clear_table=True, table={F10: ent(1, True, True)}, bufs={F10: b"\x6B"})
        _hdr(r, bit20)
        f = r.frame_at(c_poll + k, BIT, F10)
        r.run_until(f.built.marks["pid_end"] + ptail(1) * BIT)
        if r.take() != [token("TXOK", F10, 1)]:
            lost.append(k)
    assert lost == [], f"breaks starting {lost} cycles after the idle-reset poll are lost"


KILLERS = {name[2:]: _problems(fn) for name, fn in list(globals().items()) if name.startswith("k_") and callable(fn)}
IDLE_KILLERS = ("idle", "idle_after_frames", "idle_reset_keeps_a_latched_edge")      # built with IDLE_EQUS

# (name, [(old, new), ...], killers, equs the killers are built with)
MUTANTS = [
    ("break_thr_one_short", [("        bltu    r4, r5, brk_no", "        addi    r4, r4, 1\n        bltu    r4, r5, brk_no")], ("break",)),
    ("break_thr_one_long", [("        bltu    r4, r5, brk_no", "        addi    r5, r5, 1\n        bltu    r4, r5, brk_no")], ("break",)),
    ("nominal_thr_10_bits", [("        add     r1, r1, r2\n        sw      r1, [r0 + V_TBRK]", "        mov     r1, r2\n        sw      r1, [r0 + V_TBRK]")],
     ("break",)),
    ("thr_not_adaptive", [("        sw      r1, [r0 + V_TBRK]\n\n; ---- protected identifier", "        nop\n\n; ---- protected identifier")],
     ("break",)),
    ("sync_span_6_bits", [("        lw      r2, [r0 + V_SYN + 16]", "        lw      r2, [r0 + V_SYN + 12]")], ("ref",)),
    ("period_half", [("        slli    r3, r2, 5                ; period", "        slli    r3, r2, 4                ; period")], ("ref",)),
    ("tx_period_not_set", [("        sper    0, r3                    ; the serializers take the bus bit time", "        nop")], ("ref",)),
    ("sample_at_bit_end", [("        srli    r3, r2, 4                ; half a bit time", "        srli    r3, r2, 3                ; half a bit time")],
     ("window",)),
    ("sample_late", [("        add     r3, r3, r2\n        sstart  1, r3", "        add     r3, r3, r2\n        addi    r3, r3, 300\n        sstart  1, r3")],
     ("window",)),
    ("sample_early", [("        add     r3, r3, r2\n        sstart  1, r3", "        add     r3, r3, r2\n        addi    r3, r3, -300\n        sstart  1, r3")],
     ("window", "deviation")),
    ("stop_bit_unchecked", [("        bbc     r1, 9, rxb_fe", "        nop")], ("framing",)),
    ("start_bit_unchecked", [("        bnz     r3, rxb_fe", "        nop")], ("framing",)),
    ("rx_checksum_unchecked", [("        bne     r3, r6, rx_cserr", "        nop")], ("diag",)),
    ("chksum_no_end_around_carry", [("        srli    r4, r3, 8\n        andi    r3, r3, 0xFF\n        add     r3, r3, r4", "        andi    r3, r3, 0xFF")],
     ("chksum",)),
    ("chksum_not_inverted", [("cs2:    xori    r3, r3, 0xFF", "cs2:    nop")], ("chksum",)),
    ("never_enhanced", [("        bbc     r4, 5, ci1", "        b       ci1")], ("diag", "ref")),
    ("always_enhanced", [("        bbc     r4, 5, ci1", "        nop")], ("diag",)),
    ("diag_ids_not_forced_classic", [("        andi    r4, r4, 0xFFDF", "        nop")], ("diag",)),
    ("p1_not_inverted", [("        xori    r3, r3, 1                ; P1", "        nop                      ; P1")], ("pidchk",)),
    ("p0_mask_wrong", [("        andi    r3, r6, 0x17", "        andi    r3, r6, 0x07")], ("pidchk",)),
    ("p1_mask_wrong", [("        andi    r3, r6, 0x3A", "        andi    r3, r6, 0x38")], ("pidchk",)),
    ("pid_parity_unchecked", [("        bnz     r3, pid_parity", "        nop")], ("parity_hdr",)),
    ("length_9_accepted", [("        bltu    r3, r5, ignore", "        nop")], ("table",)),
    ("length_0_accepted", [("        beq     r5, r0, ignore", "        nop")], ("table",)),
    ("response_space_300_short",
     [("        srli    r1, r1, 3                ; 11 bit times after the PID's start bit = its end + 1 bit",
       "        srli    r1, r1, 3\n        addi    r1, r1, -300")], ("ref",)),
    ("response_starts_in_the_pid",
     [("        srli    r1, r1, 3                ; 11 bit times after the PID's start bit = its end + 1 bit",
       "        srli    r1, r1, 3\n        addi    r1, r1, -4000")], ("ref",)),
    ("readback_unchecked", [("        bne     r2, r3, tx_bit", "        nop")], ("biterr",)),
    ("readback_at_bit_boundary", [("        sstart  1, r1                    ; read back in the middle of each bit", "        sstart  1, r6")], ("ref",)),
    ("no_early_break_watch", [("        watch   RXD, W_FALL              ; the next break may follow the last stop bit at once", "        nop")],
     ("ifs0",)),
    ("rx_no_start_edge_rearm", [("        watch   RXD, W_FALL              ; latch the next field's start bit", "        nop")], ("ref",)),
    ("break_in_response_not_seen", [("        beq     r1, r0, rxb_brk", "        nop")], ("short",)),
    ("short_response_not_reported",
     [("        li      r1, ST_SHORT\n        call    report\n        lw      r3, [r0 + V_EDGE]", "        nop\n        nop\n        lw      r3, [r0 + V_EDGE]")],
     ("short",)),
    ("break_context_not_cleared", [("        sw      r0, [r0 + V_CTX]\n        li      r5, 3", "        nop\n        li      r5, 3")], ("short",)),
    ("zero_byte_framing_error_lost",
     [("        li      r1, ST_FRAMING           ; a response field of eight dominant bits and a dominant stop bit\n        call    report\n        b       hunt",
       "        b       hunt")], ("framing",)),
    ("wake_min_clamp_missing", [("        mov     r1, r3\npw1:", "        nop\npw1:")], ("wake",)),
    ("wake_max_clamp_missing", [("        mov     r1, r3\npw2:", "        nop\npw2:")], ("wake",)),
    ("wake_one_cycle_long", [("        add     r3, r2, r1", "        add     r3, r2, r1\n        addi    r3, r3, 1")], ("wake",)),
    ("sync_interval_unchecked", [("sv2:    bltu    r5, r3, sync_bad", "sv2:    nop")], ("sync_tol",)),
    ("sync_range_min_unchecked", [("        bltu    r2, r3, sync_bad", "        nop")], ("range",)),
    ("sync_edge_timeout_taken_for_an_edge", [("        bto     sync_bad\n        sw      r2, [r1 + 0]", "        nop\n        sw      r2, [r1 + 0]")],
     ("sync_cut",)),
    ("idle_reset_missing", [("        bltu    r1, r2, hw\n        lw      r1, [r0 + V_NOMT]", "        b       hw\n        lw      r1, [r0 + V_NOMT]")],
     ("idle",), IDLE_EQUS),
    ("idle_reset_rearms_the_watcher", [("        sw      r1, [r0 + V_TBRK]\n        b       huntk", "        sw      r1, [r0 + V_TBRK]\n        b       hunt")],
     ("idle_reset_keeps_a_latched_edge",), IDLE_EQUS),
    ("idle_clock_not_restarted_after_a_frame", [("huntk:  rdtime  r6", "huntk:  nop")], ("idle_after_frames",), IDLE_EQUS),
    ("first_sync_edge_within_one_break", [("        add     r2, r3, r4               ; first window", "        mov     r2, r3                   ; first window")],
     ("long_delimiter", "delimiter_max")),
    ("first_sync_edge_within_three_breaks",
     [("        add     r2, r3, r4               ; first window", "        add     r2, r3, r4\n        add     r2, r2, r4               ; first window")],
     ("delimiter_max",)),
    ("tx_not_stopped_on_bit_error", [("tx_bit: sstop   0", "tx_bit: nop")], ("biterr_wake",)),
    ("tx_not_released_after_txok",
     [("        sstop   0\n        sstop   1\n        li      r1, ST_TXOK", "        nop\n        sstop   1\n        li      r1, ST_TXOK")],
     ("tx_wake",)),
    ("bus_idle_not_checked", [("        bto     rx_quiet", "        nop")], ("bus_idle",), BUSIDLE_EQUS),
    ("c2h_drop_not_counted", [("        bnto    rp4\n        lw      r3, [r0 + CNT + 4*ST_DROP]", "        b       rp4\n        lw      r3, [r0 + CNT + 4*ST_DROP]")],
     ("c2h",)),
    ("success_flag_not_set", [("        ori     r4, r4, 1                ; successful_transfer", "        nop")], ("ref",)),
    ("published_treated_as_subscribed", [("        bbs     r4, 4, txf", "        nop")], ("ref",)),
    ("checksum_staged_in_the_wrong_byte", [("        sb      r3, [r5 + RXTMP]", "        sb      r3, [r0 + RXTMP + 8]")], ("ref",)),
    ("data_committed_to_the_wrong_buffer", [("        add     r4, r1, r2\n        sb      r3, [r4 + BUF]", "        add     r4, r0, r2\n        sb      r3, [r4 + BUF]")],
     ("ref",)),
]
NAMES = [m[0] for m in MUTANTS]

def _equs_of(row):
    return row[3] if len(row) > 3 else None


def mutant_words(name):
    row = next(m for m in MUTANTS if m[0] == name)
    return patched(_equs_of(row), row[1])


def base_words(equs):
    return patched(equs, ()) if equs else file_words()


def test_l20_every_mutant_builds_and_differs_from_the_firmware():
    seen = set()
    for row in MUTANTS:
        w = mutant_words(row[0])
        assert w != base_words(_equs_of(row)) and w not in seen, row[0]
        seen.add(w)
    assert len(set(NAMES)) == len(NAMES)
    for row in MUTANTS:
        for k in row[2]:
            assert k in KILLERS, (row[0], k)


@pytest.mark.parametrize("equs_key", ["default", "idle", "bus_idle"])
def test_l20_unmutated_firmware_passes_every_killer(equs_key):
    equs = {"default": None, "idle": IDLE_EQUS, "bus_idle": BUSIDLE_EQUS}[equs_key]
    names = {"default": [k for k in KILLERS if k not in IDLE_KILLERS + ("bus_idle",)], "idle": list(IDLE_KILLERS),
             "bus_idle": ["bus_idle"]}[equs_key]
    w = base_words(equs)
    for k in names:
        assert KILLERS[k](w) == [], k


@pytest.mark.parametrize("name", NAMES)
def test_l20_mutant_is_killed(name):
    row = next(m for m in MUTANTS if m[0] == name)
    words = mutant_words(name)
    for killer in row[2]:
        probs = KILLERS[killer](words)
        print(f"L20 {name}: {killer} -> {'KILLED: ' + probs[0] if probs else 'SURVIVED'}")
        assert probs, f"{name} survives {killer}"


# ---------------------------------------------------------------------------
# Slow sweeps (S1-S13): --runslow / TEMPO_RUN_SLOW=1 / the tempo-slow workflow
# ---------------------------------------------------------------------------

S1_RATES = [1000, 1200, 1500, 2000, 2400, 3300, 4000, 6000, 7200, 8000, 12000, 14400, 16000, 17200, 20000, 20800]


@pytest.mark.slow
@pytest.mark.parametrize("baud", S1_RATES)
def test_s1_rate_sweep(baud):
    """The whole LIN rate range (1 .. 20 kbit/s, and the 20.8 kbit/s of the TMIN bound), nominal bit time left at 19200:
    a published and a subscribed frame, V_P within a quarter cycle of the bus bit time, response bit time within 0.02 %,
    the response starts exactly floor(11 S / 8) + 5 cycles after the PID."""
    bit = L.bit_for_baud(baud)
    r = Rig(table={F10: ent(1, True, True), F10 + 1: ent(1, False, True)}, bufs={F10: b"\x5A"})
    f, rep = pub(r, F10, 1, bit=bit)
    check_response(rep, b"\x5A" + bytes([L.frame_checksum(F10, b"\x5A", True)]))
    check_published_timing(r, f, rep)
    assert f.tokens == [token("TXOK", F10, 1)]
    p = r.word(V_P)
    assert abs(p / 256 - bit) < 0.25
    f = sub(r, F10 + 1, [0xA5], bit=bit)
    assert f.tokens == [token("RXOK", F10 + 1, 1)] and r.buf(F10 + 1, 1) == b"\xA5"
    print(f"S1 {baud} bit/s: T={bit:.3f} V_P/256={p / 256:.4f}, response dev {rep['dev'] * 100:.4f} %, "
          f"space {rep['response_space']:.4f} bit")


@pytest.mark.slow
@pytest.mark.parametrize("baud", [1000, 2400, 5000, 12000, 20000])
def test_s2_break_boundary_at_each_rate(baud):
    """K - 1 / K cycles on the first frame (K = 11 NOMT, NOMT = this rate's bit time) and on the next (K = floor(11 S / 8))."""
    bit = L.bit_for_baud(baud)
    nomt = int(bit)
    r = Rig(table={}, clear_table=True, nomt=nomt)
    K0 = 11 * nomt
    assert _hdr_only(r, bit, break_bits=(K0 - 1) / bit) == (0, 0)
    assert _hdr_only(r, bit, break_bits=K0 / bit) == (1, 0)
    K = (11 * r.word(V_S)) >> 3
    assert r.word(V_TBRK) == K
    assert _hdr_only(r, bit, break_bits=(K - 1) / bit) == (0, 0)
    assert _hdr_only(r, bit, break_bits=K / bit) == (1, 0)
    print(f"S2 {baud} bit/s: K0={K0}, K={K}")


@pytest.mark.slow
@pytest.mark.parametrize("baud", [20000, 9600, 4800])
def test_s3_unsynchronised_tolerance_sweep(baud):
    """NOMT from -14 % to the +18.18 % limit around the bus bit time: all work; one cycle beyond the limit does not."""
    bit = L.bit_for_baud(baud)
    w = L.build_frame(0, bit, 0x20).wave
    brk = w.rises()[0] - w.falls()[0]
    nmax = brk // 11
    for d in (-0.14, -0.10, -0.05, 0.0, 0.05, 0.10, 0.14, 0.16, 0.18):
        nomt = min(round(bit * (1 + d)), nmax)
        r = Rig(table={}, clear_table=True, nomt=nomt)
        assert _hdr_only(r, bit) == (1, 0), (baud, d, nomt)
    r = Rig(table={}, clear_table=True, nomt=nmax + 1)
    assert _hdr_only(r, bit) == (0, 0)
    print(f"S3 {baud} bit/s: NOMT limit {nmax} = {(nmax / bit - 1) * 100:.3f} % over the bus bit time")


@pytest.mark.slow
@pytest.mark.parametrize("baud", [20000, 12000, 9600, 5000, 2400])
def test_s4_master_deviation_limits_at_each_rate(baud):
    """-4.97 % / +5.56 % hold at every rate: just inside decodes, just outside does not (N = 2, a 10-bit field)."""
    bit = L.bit_for_baud(baud)
    for scale, ok in ((0.9505, True), (0.9495, False), (1.0553, True), (1.0558, False)):
        r = Rig(table={1: ent(2, False, True)}, nomt=int(bit))
        f = r.frame(bit, 1, data=bytes([0xA5, 0x3C]), enhanced=True, post_sync_scale=scale, tail_bits=3)
        assert (f.tokens == [token("RXOK", 1, 2)]) == ok, (baud, scale)


@pytest.mark.slow
@pytest.mark.parametrize("seed", range(1, 13))
def test_s5_random_sequences(seed):
    r = random_session(100 + seed, 12, rates=(4000, 20000))
    print(f"S5 seed {100 + seed}: {r.counters()}")


@pytest.mark.slow
@pytest.mark.parametrize("pubsub", ["subscribe", "publish"])
def test_s6_all_64_identifiers(pubsub):
    """Every frame identifier 0..63 end to end at 20 kbit/s with the standard's own protected identifiers, enhanced and
    classic alternating (60 / 61 forced classic), one data byte."""
    publish = pubsub == "publish"
    table = {i: ent(1, publish, i % 2 == 0) for i in range(64)}
    bufs = {i: bytes([(i * 37 + 5) & 0xFF]) for i in range(64)}
    r = Rig(table=table, bufs=bufs, clear_table=True)
    bit = L.bit_for_baud(20000)
    for i in range(64):
        if publish:
            f, rep = pub(r, i, 1, bit=bit)
            check_response(rep, bufs[i] + bytes([L.frame_checksum(i, bufs[i], i % 2 == 0)]))
            assert f.tokens == [token("TXOK", i, 1)], i
        else:
            d = bytes([(i * 91 + 7) & 0xFF])
            f = sub(r, i, d, bit=bit, enhanced=(i % 2 == 0))
            assert f.tokens == [token("RXOK", i, 1)] and r.buf(i, 1) == d, i


@pytest.mark.slow
def test_s7_shipped_idle_time_100_ms():
    """The shipped IDLE_RST (100 ms): a step to a much faster rate is missed after 90 ms of silence and followed after 101."""
    r = _hop_rig()
    assert _hdr(r, L.bit_for_baud(4800)) == 1
    r.tick(4_500_000)                                                 # 90 ms
    assert _hdr(r, L.bit_for_baud(20000), lead=3000) == 0
    r.tick(5_050_000)                                                 # 101 ms
    assert _hdr(r, L.bit_for_baud(20000), lead=3000) == 1


@pytest.mark.slow
def test_s8_slow_end_of_the_rate_range_both_sides():
    for S, ok in ((8 * 52500, True), (8 * 52500 + 1, False)):
        bit = S / 8
        r = Rig(table={}, clear_table=True, nomt=int(bit))
        f = r.frame(bit, 0x20, tail_bits=2)
        _, S_seen, _ = sync_rule(f.built)
        assert S_seen == S
        assert (r.counters()["SYNC"] == 1) == (not ok) and (r.counters()["IGN"] == 1) == ok, S


@pytest.mark.slow
@pytest.mark.parametrize("k", range(5))
def test_s9_sync_tolerance_bound_for_every_edge(k):
    """The acceptance rule at its bound for each of the five falling edges, both signs (the end edges move S itself)."""
    r = Rig(table={}, clear_table=True)
    for sign in (1, -1):
        base = None
        for delta in (0, 200, 300, 322, 323, 324, 325, 326, 327, 330, 400):
            shift = [0] * 5
            shift[k] = sign * delta
            b = L.build_frame(0, BIT, 0x20, sync_shift=tuple(shift))
            ok, S, ds = sync_rule(b)
            got = _hdr_only(r, BIT, sync_shift=tuple(shift))
            assert got == ((1, 0) if ok else (0, 1)), (k, sign * delta, S, ds)


@pytest.mark.slow
def test_s10_wake_up_widths():
    rnd = random.Random(7)
    r = Rig(table={}, clear_table=True)
    for _ in range(6):
        w = rnd.randrange(12500, 250001)
        txp, busp, toks = wake(r, w)
        assert [p[1] for p in txp][-1] == w and toks == [token("WAKEUP")], w
        r.take()


@pytest.mark.slow
@pytest.mark.parametrize("brk,dl", [(13, 1), (13, 0.3), (15, 2.5), (19.5, 1), (31.7, 0.5), (40, 4), (13, 14.6), (13, 25.9), (20, 39.5)])
def test_s11_break_and_delimiter_lengths(brk, dl):
    r = Rig(table={F10: ent(1, True, True)}, bufs={F10: b"\x6B"})
    f = r.frame(BIT, F10, break_bits=brk, delim_bits=dl, tail_bits=ptail(1))
    assert f.tokens == [token("TXOK", F10, 1)]


@pytest.mark.slow
@pytest.mark.parametrize("baud", [20000, 9600, 2400, 1200])
def test_s12_sample_window_at_each_rate(baud):
    """The 0.47 T .. 0.53 T window decodes, and so does the 4-cycle window around the middle of the bit; the 4-cycle window
    moved 3 cycles either way does not."""
    bit = L.bit_for_baud(baud)
    d = bytes([0xA5, 0x5A, 0xFF, 0x00])
    for win, ok in (((0.47, 0.53), True), ((0.5 - 2 / bit, 0.5 + 2 / bit), True), ((0.5 + 1 / bit, 0.5 + 5 / bit), False),
                    ((0.5 - 5 / bit, 0.5 - 1 / bit), False)):
        r = Rig(table={1: ent(4, False, True)}, nomt=int(bit))
        f = r.frame(bit, 1, data=d, enhanced=True, window=win, tail_bits=3)
        assert (f.tokens == [token("RXOK", 1, 4)] and r.buf(1, 4) == d) == ok, (baud, win)


@pytest.mark.slow
@pytest.mark.parametrize("T,ok", [(400, True), (250, True), (200, False)])
def test_s13_headroom_the_code_follows_250_cycles_per_bit(T, ok):
    """Not part of the contract (LIN stops at 20 kbit/s = 2500 cycles): with the TMIN bound lowered, a published and a
    subscribed frame work down to 250 cycles per bit (200 kbit/s) and a published one fails at 200 -- the response then
    starts a bit late.  Ten times the LIN maximum."""
    words = patched(TMIN_EQUS)
    r = Rig(words=words, table={F10: ent(3, True, True), F10 + 1: ent(3, False, True)}, bufs={F10: b"\x5A\xC3\x11"}, nomt=T)
    f, rep = pub(r, F10, 3, bit=float(T))
    good = (f.tokens == [token("TXOK", F10, 3)] and rep["framing_ok"] and rep["response_space"] < 1.05)
    assert good == ok, (T, f.tokens, rep["response_space"])
    f = sub(r, F10 + 1, [0x5A, 0xC3, 0x11], bit=float(T))
    assert f.tokens == [token("RXOK", F10 + 1, 3)]
