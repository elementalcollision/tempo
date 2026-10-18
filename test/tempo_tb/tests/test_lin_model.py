"""Self-tests of the LIN peer model (tempo_tb/models/lin.py): no TEMPO, no cocotb (post-freeze addition, 2026-10-18; the RTL is
unchanged since 42399f0).  The model is written from the LIN
Specification Package 2.2A, so these tests pin it to the standard's own numbers before any firmware is judged by it:
the 64-entry protected identifier table of 2.8.2 (Table 2.4, transcribed below), the checksum worked example of 2.8.3,
the frame geometry of 2.3 (break, sync, PID, nominal frame lengths), the synchronisation edge spacing of 6.4.2, and the
byte-field decode a master performs on a slave's response.  LinBusModel's wired-AND glue is checked against
FakePinBus.
"""

from __future__ import annotations

import asyncio
import random

import pytest

from fake_pins import FakePinBus

from tempo_tb.models import lin as L

def _rc(x: float) -> int:
    """The model's cycle rounding: half up."""
    return int(x + 0.5)


# LIN 2.2A 2.8.2, Table 2.4 "Valid frame identifiers": PID field (hex) for frame identifiers 0..63
SPEC_TABLE_2_4 = [
    0x80, 0xC1, 0x42, 0x03, 0xC4, 0x85, 0x06, 0x47, 0x08, 0x49, 0xCA, 0x8B, 0x4C, 0x0D, 0x8E, 0xCF,
    0x50, 0x11, 0x92, 0xD3, 0x14, 0x55, 0xD6, 0x97, 0xD8, 0x99, 0x1A, 0x5B, 0x9C, 0xDD, 0x5E, 0x1F,
    0x20, 0x61, 0xE2, 0xA3, 0x64, 0x25, 0xA6, 0xE7, 0xA8, 0xE9, 0x6A, 0x2B, 0xEC, 0xAD, 0x2E, 0x6F,
    0xF0, 0xB1, 0x32, 0x73, 0xB4, 0xF5, 0x76, 0x37, 0x78, 0x39, 0xBA, 0xFB, 0x3C, 0x7D, 0xFE, 0xBF,
]


# ---------------------------------------------------------------------------------------------------------------------
# Identifiers, parity, checksums
# ---------------------------------------------------------------------------------------------------------------------

def test_pid_matches_table_2_4_for_all_64_identifiers():
    assert [L.pid(i) for i in range(64)] == SPEC_TABLE_2_4


def test_parity_equations_against_a_second_formulation():
    """(1) P0 = ID0^ID1^ID2^ID4 and (2) P1 = ~(ID1^ID3^ID4^ID5), restated with popcounts of masks."""
    for i in range(64):
        p0 = bin(i & 0b010111).count("1") & 1
        p1 = (bin(i & 0b111010).count("1") & 1) ^ 1
        assert L.parity_bits(i) == (p0, p1), i


def test_fid_of_inverts_pid_and_rejects_every_single_bit_error():
    for i in range(64):
        assert L.fid_of(L.pid(i)) == i
        for b in range(8):
            assert L.fid_of(L.pid(i) ^ (1 << b)) is None, (i, b)


def test_fid_of_rejects_wrong_parity_pairs():
    for i in range(64):
        good = L.pid(i)
        for p in range(4):
            cand = i | (p << 6)
            assert (L.fid_of(cand) == i) == (cand == good)


def test_pid_range_checked():
    for bad in (-1, 64):
        with pytest.raises(ValueError):
            L.pid(bad)


def test_checksum_worked_example_2_8_3():
    """2.8.3: data 0x4A 0x55 0x93 0xE5: sum with carry 0x19, checksum 0xE6; sum + checksum = 0xFF."""
    d = [0x4A, 0x55, 0x93, 0xE5]
    assert L.checksum(d) == 0xE6
    assert (0x19 + 0xE6) == 0xFF


def test_checksum_carry_rule_is_subtract_255():
    """"sum all values and subtract 255 every time the sum is greater or equal to 256" (2.3.1.5), done longhand."""
    rnd = random.Random(5)
    for _ in range(300):
        d = [rnd.randrange(256) for _ in range(rnd.randrange(1, 9))]
        s = 0
        for v in d:
            s = s + v
            if s >= 256:
                s -= 255
        assert L.checksum(d) == 0xFF - s
        # the receiver's consistency check: the sum of data and checksum is 0xFF
        t = s + L.checksum(d)
        if t >= 256:
            t -= 255
        assert t == 0xFF


def test_checksum_edge_values():
    assert L.checksum([]) == 0xFF
    assert L.checksum([0xFF]) == 0x00
    assert L.checksum([0xFF, 0xFF]) == 0x00          # 0x1FE -> 0xFF
    assert L.checksum([0x00] * 8) == 0xFF
    assert L.checksum([0x01, 0xFF]) == 0xFE          # 0x100 -> 0x01 (carry) -> inverted 0xFE


def test_enhanced_checksum_includes_the_pid_and_classic_does_not():
    d = [0x4A, 0x55]
    assert L.checksum(d, L.pid(0x01)) == L.checksum([L.pid(0x01)] + d)
    assert L.checksum(d, L.pid(0x01)) != L.checksum(d)


def test_diagnostic_identifiers_always_classic():
    d = bytes(range(8))
    for fid in (0x3C, 0x3D):
        assert L.uses_classic(fid)
        assert L.frame_checksum(fid, d, True) == L.frame_checksum(fid, d, False) == L.checksum(d)
    for fid in (0, 0x10, 0x3B, 0x3E):
        assert not L.uses_classic(fid)
        assert L.frame_checksum(fid, d, True) == L.checksum(d, L.pid(fid))
        assert L.frame_checksum(fid, d, False) == L.checksum(d)


def test_nominal_times_2_3_2():
    assert L.t_header_nominal(1) == 34
    assert L.t_response_nominal(8, 1) == 90
    assert L.t_header_max(1) == pytest.approx(47.6)
    assert L.t_response_max(8, 1) == pytest.approx(126.0)
    assert L.t_header_nominal(1) + L.t_response_nominal(0, 1) == 44


def test_the_break_field_may_take_all_the_header_slack():
    """THeader_Maximum = 1.4 x 34 T = 47.6 T leaves 13.6 T over the nominal header, and 2.3.2 puts no bound on how the slack is
    spent: a 13 T break with a 14.6 T delimiter, 14 T + 13.6 T and 20 T + 7.6 T are headers of exactly the maximum; a tenth of
    a bit time more is not.  (The firmware tests use these headers for the delimiter's upper end.)"""
    bit = 2604.0
    for brk, dl, ok in ((13, 14.6, True), (13, 14.7, False), (14, 13.6, True), (20, 7.6, True), (20, 7.7, False), (13, 1, True)):
        b = L.build_frame(0, bit, 0x10, break_bits=brk, delim_bits=dl)
        hdr = (b.marks["pid_end"] - b.marks["break_start"]) / bit
        assert (round(hdr, 6) <= round(L.t_header_max(1), 6)) == ok, (brk, dl, hdr)


# ---------------------------------------------------------------------------------------------------------------------
# Waveforms
# ---------------------------------------------------------------------------------------------------------------------

def test_wave_normalises_and_evaluates():
    w = L.Wave([(10, 0), (10, 0), (12, 1), (12, 1), (30, 0), (31, 1)])
    assert w.edges == [(10, 0), (12, 1), (30, 0), (31, 1)]
    assert [w.level_at(c) for c in (-5, 9, 10, 11, 12, 29, 30, 31, 99)] == [1, 1, 0, 0, 1, 1, 0, 1, 1]
    assert w.falls() == [10, 30] and w.rises() == [12, 31]
    assert w.first_fall_at_or_after(11) == 30 and w.first_fall_at_or_after(31) is None


def test_wave_later_transition_in_a_cycle_wins():
    assert L.Wave([(5, 0), (5, 1)]).edges == []
    assert L.Wave([(5, 1), (5, 0)]).edges == [(5, 0)]


def test_and_waves_dominant_wins_and_force_low():
    a = L.Wave([(10, 0), (20, 1)])
    b = L.Wave([(15, 0), (30, 1)])
    m = L.and_waves(a, b)
    assert m.edges == [(10, 0), (30, 1)]
    f = L.force_low(L.Wave(), 100, 160)
    assert f.edges == [(100, 0), (160, 1)]


def test_frame_geometry_follows_clause_2_3():
    """Nominal header: break 13 + delimiter 1 + sync 10 + PID 10 = 34 bit times (2.3.2), first falling edge at t0."""
    bit = 2604.1666
    b = L.build_frame(1000, bit, 0x2A)
    m = b.marks
    assert m["break_start"] == 1000
    assert m["break_end"] - m["break_start"] == pytest.approx(13 * bit)
    assert m["sync_start"] - m["break_end"] == pytest.approx(1 * bit)
    assert m["pid_end"] - m["break_start"] == pytest.approx(34 * bit)
    w = b.wave
    assert w.edges[0] == (1000, 0)
    assert w.edges[1][0] == _rc(1000 + 13 * bit) and w.edges[1][1] == 1


def test_sync_falling_edges_are_2_4_6_8_bit_times_apart_6_4_2():
    bit = 3333.25
    b = L.build_frame(0, bit, 1)
    t_sync = b.marks["sync_start"]
    sync_falls = [c for c in b.wave.falls(int(t_sync) - 2, int(b.marks["sync_end"]))]
    assert len(sync_falls) == 5
    for k, c in enumerate(sync_falls):
        assert c == _rc(t_sync + 2 * k * bit)
    ds = [sync_falls[i] - sync_falls[0] for i in range(1, 5)]
    for i, d in enumerate(ds, start=1):
        assert d == pytest.approx(2 * i * bit, abs=1.0)


def test_byte_field_is_start_zero_lsb_first_stop_one():
    """2.3.1: start bit 0, LSB first, stop bit 1 (Figure 2.4); PID bit order ID0..ID5, P0, P1 (Figure 2.7)."""
    bit = 100.0
    b = L.build_frame(0, bit, 0x3D)           # PID 0x7D: 0111 1101
    t = b.marks["pid_start"]
    lv = [b.wave.level_at(int(t + (k + 0.5) * bit)) for k in range(10)]
    assert lv[0] == 0 and lv[9] == 1
    assert sum(lv[1 + i] << i for i in range(8)) == 0x7D
    sync = [b.wave.level_at(int(b.marks["sync_start"] + (k + 0.5) * bit)) for k in range(10)]
    assert sync == [0, 1, 0, 1, 0, 1, 0, 1, 0, 1]          # start, 0x55 LSB first, stop


def test_response_geometry_and_nominal_frame_time():
    bit = 5000.0
    data = bytes([1, 2, 3, 4])
    b = L.build_frame(0, bit, 0x10, data=data, resp_space=0)
    m = b.marks
    assert m["resp_end"] - m["pid_end"] == pytest.approx(10 * (len(data) + 1) * bit)
    assert m["frame_end"] - m["break_start"] == pytest.approx((34 + 10 * 5) * bit)
    # with spaces: response space 1, byte gaps 0.5 each
    b2 = L.build_frame(0, bit, 0x10, data=data, resp_space=1, byte_gaps=0.5)
    assert b2.marks["resp_end"] - b2.marks["pid_end"] == pytest.approx((1 + 50 + 4 * 0.5) * bit)


def test_master_response_checksum_choice_and_fault_injection():
    bit = 400.0
    data = bytes([0x4A, 0x55, 0x93, 0xE5])
    for enh in (False, True):
        b = L.build_frame(0, bit, 0x1F, data=data, enhanced=enh)
        rep = L.response_report(b.wave, b.marks["pid_end"], bit, 4)
        want = L.checksum(data, L.pid(0x1F) if enh else None)
        assert rep["checksum"] == want and rep["data"] == data and rep["framing_ok"]
    b = L.build_frame(0, bit, 0x3C, data=data, enhanced=True)           # diagnostic: classic whatever is asked
    assert L.response_report(b.wave, b.marks["pid_end"], bit, 4)["checksum"] == 0xE6
    b = L.build_frame(0, bit, 0x1F, data=data, enhanced=False, chk_xor=0x10)
    assert L.response_report(b.wave, b.marks["pid_end"], bit, 4)["checksum"] == 0xE6 ^ 0x10
    b = L.build_frame(0, bit, 0x1F, data=data, pid_byte=L.pid(0x1F) ^ 0x40)
    pidf = L.decode_fields(b.wave, b.marks["pid_start"] - 1, bit, 1)[0]
    assert L.fid_of(pidf.value) is None


def test_decode_roundtrip_random_rates_gaps_and_scales():
    rnd = random.Random(2024)
    for _ in range(200):
        baud = rnd.uniform(1000, 20000)
        bit = L.bit_for_baud(baud)
        fid = rnd.randrange(64)
        n = rnd.randrange(1, 9)
        data = bytes(rnd.randrange(256) for _ in range(n))
        space = rnd.uniform(0, 3)
        gaps = [rnd.uniform(0, 2) for _ in range(n)]
        t0 = rnd.randrange(0, 5000)
        b = L.build_frame(t0, bit, fid, data=data, resp_space=space, byte_gaps=gaps, enhanced=rnd.random() < .5)
        rep = L.response_report(b.wave, b.marks["pid_end"], bit, n)
        assert rep["n"] == n + 1 and rep["framing_ok"] and rep["data"] == data
        assert rep["response_space"] == pytest.approx(space, abs=1.5 / bit)
        for g, want in zip(rep["gaps"], gaps):
            assert g == pytest.approx(want, abs=2.0 / bit)
        hdr = L.decode_fields(b.wave, t0, bit, 3)       # break (a framing error), sync, PID
        assert [f.value for f in hdr[1:]] == [0x55, L.pid(fid)] and not hdr[0].ok and hdr[0].value == 0
        assert L.fid_of(L.decode_fields(b.wave, b.marks["pid_start"] - 1, bit, 1)[0].value) == fid


def test_decode_flags_a_dominant_stop_bit_and_continues():
    bit = 600.0
    data = bytes([7, 8, 9])
    b = L.build_frame(0, bit, 0x05, data=data, stop_err=(1,), byte_gaps=1.0)    # a dominant stop merges with an adjacent start
    rep = L.response_report(b.wave, b.marks["pid_end"], bit, 3)
    assert [f.ok for f in rep["fields"]] == [True, False, True, True]
    assert rep["values"] == [7, 8, 9, L.frame_checksum(0x05, data, True)]


def test_bit_time_deviation_measures_a_scaled_field():
    bit = 2604.0
    for scale in (1.0, 1.003, 0.985, 1.02):
        b = L.build_frame(0, bit, 0x2A, data=bytes([0x55, 0x00, 0xA5]), post_sync_scale=scale)
        rep = L.response_report(b.wave, b.marks["pid_end"], bit * scale, 3)
        assert rep["dev"] < 0.0005
        f = rep["fields"][0]
        assert L.bit_time_deviation(b.wave, f.t_start, bit) == pytest.approx(abs(scale - 1), abs=0.0007), scale


def test_sync_shift_moves_only_the_falling_edges():
    bit = 3000.0
    b = L.build_frame(0, bit, 3, sync_shift=(0, 7, 0, -9, 0))
    falls = b.wave.falls(int(b.marks["sync_start"]) - 2, int(b.marks["sync_end"]))
    base = b.marks["sync_start"]
    assert [f - _rc(base + 2 * k * bit) for k, f in enumerate(falls)] == [0, 7, 0, -9, 0]


def test_break_and_delimiter_lengths_are_parameters():
    bit = 1000.0
    b = L.build_frame(0, bit, 3, break_bits=11.0, delim_bits=2.5)
    assert b.wave.rises()[0] == 11000
    assert b.wave.falls()[1] == 13500
    b = L.build_frame(0, bit, 3, post_sync_scale=1.05)
    assert b.marks["pid_end"] - b.marks["pid_start"] == pytest.approx(10 * bit * 1.05)


def test_response_report_total_against_tresponse_maximum():
    bit = 1000.0
    n = 2
    ok = L.build_frame(0, bit, 9, data=bytes(n), resp_space=2, byte_gaps=[1, 1])
    rep = L.response_report(ok.wave, ok.marks["pid_end"], bit, n)
    assert rep["total"] == pytest.approx(10 * 3 + 2 + 2) and rep["total"] <= rep["total_max"]
    slow = L.build_frame(0, bit, 9, data=bytes(n), resp_space=6, byte_gaps=[6, 6])
    rep = L.response_report(slow.wave, slow.marks["pid_end"], bit, n)
    assert rep["total"] > rep["total_max"]          # 30 + 18 = 48 > 42


def test_wake_pulses_reports_dominant_widths():
    w = L.Wave([(1000, 0), (13500, 1), (50000, 0), (50100, 1), (90000, 0), (340000, 1)])
    assert L.wake_pulses(w) == [(1000, 12500), (50000, 100), (90000, 250000)]
    assert L.wake_pulses(w, min_cycles=12500) == [(1000, 12500), (90000, 250000)]
    assert L.WAKE_MIN_S * L.CLK_HZ == 12500 and L.WAKE_MAX_S * L.CLK_HZ == 250000


# ---------------------------------------------------------------------------------------------------------------------
# LinBusModel against FakePinBus
# ---------------------------------------------------------------------------------------------------------------------

def test_bus_model_wired_and_with_delays_and_logs():
    TX, RX = 0, 19

    async def main():
        pins = FakePinBus(who="chip")
        bus = L.LinBusModel(pins, TX, RX, d_tx=1, d_rx=1)
        bus.add(L.Wave([(20, 0), (30, 1)]))                     # the master is dominant on 20..29
        task = asyncio.create_task(bus.run())
        rx = []
        try:
            pins.set_input(TX, 1)
            for c in range(60):
                if c == 40:
                    pins.set_input(TX, 0)                       # the chip pulls TXD low on 40..49
                if c == 50:
                    pins.set_input(TX, 1)
                await pins.run_cycles(1)
                rx.append(pins.resolved(RX))
        finally:
            task.cancel()
        return bus, rx

    bus, rx = asyncio.run(main())
    # the bus (ANDed level) follows the master at once and the chip's TXD one cycle (d_tx) late
    be = bus.bus_edges
    assert [lv for _, lv in be] == [0, 1, 0, 1]
    assert be[1][0] - be[0][0] == 10 and be[3][0] - be[2][0] == 10
    assert be[2][0] - 40 in (1, 2)
    assert [lv for _, lv in bus.tx_edges] == [0, 1]
    # RXD is the bus delayed by d_rx more
    first_low = rx.index(0)
    assert first_low + 1 - be[0][0] == 1              # list index i is tick i + 1; d_rx = 1
    assert rx[-1] == 1 and rx.count(0) == 20


def test_bus_model_add_merges_overlapping_master_waves():
    pins = FakePinBus(who="chip")
    bus = L.LinBusModel(pins, 0, 19)
    bus.add(L.Wave([(10, 0), (20, 1)]))
    bus.add(L.Wave([(15, 0), (40, 1)]))
    assert bus.master.edges == [(10, 0), (40, 1)]


# ---------------------------------------------------------------------------------------------------------------------
# SlaveRef: the frame processor of Figure 2.14
# ---------------------------------------------------------------------------------------------------------------------

def _ref():
    return L.SlaveRef({0x01: (2, False, True), 0x02: (4, True, True), 0x3C: (8, False, False),
                       0x3D: (8, True, False), 0x20: (1, False, False), 0x21: (0, False, True)},
                      {0x02: bytes([1, 2, 3, 4]), 0x3D: bytes(range(8))})


def test_slaveref_classifies_headers():
    r = _ref()
    assert r.classify(L.pid(0x01)) == ("rx", 0x01)
    assert r.classify(L.pid(0x02)) == ("tx", 0x02)
    assert r.classify(L.pid(0x05)) == ("ignored", None)               # unknown PID: quit
    assert r.classify(L.pid(0x21)) == ("ignored", None)               # length 0 = not served
    assert r.classify(L.pid(0x01) ^ 0x80) == ("ignored", None)        # parity error


def test_slaveref_tx_response_bytes_and_checksum_kinds():
    r = _ref()
    assert r.tx_response(0x02) == bytes([1, 2, 3, 4, L.checksum([1, 2, 3, 4], L.pid(0x02))])
    assert r.tx_response(0x3D) == bytes(range(8)) + bytes([L.checksum(bytes(range(8)))])


def test_slaveref_rx_outcomes():
    r = _ref()
    good = [(0x11, True), (0x22, True), (L.frame_checksum(0x01, bytes([0x11, 0x22]), True), True)]
    assert r.rx_response(0x01, good) == "rx_ok" and r.buffers[0x01] == bytes([0x11, 0x22])
    assert r.successful_transfer and not r.error_in_response
    r2 = _ref()
    assert r2.rx_response(0x01, []) == "none"
    assert not r2.successful_transfer and not r2.error_in_response       # no response: neither
    assert r2.rx_response(0x01, good[:2]) == "short" and r2.error_in_response
    r3 = _ref()
    assert r3.rx_response(0x01, [good[0], good[1], (good[2][0] ^ 1, True)]) == "checksum"
    assert 0x01 not in r3.buffers
    r4 = _ref()
    assert r4.rx_response(0x01, [good[0], (0, False), good[2]]) == "framing"
    r5 = _ref()
    assert r5.tx_done(0x02, False) == "bit_error" and r5.error_in_response


def test_slaveref_diag_frame_checksum_is_classic_even_if_table_says_enhanced():
    r = L.SlaveRef({0x3C: (8, False, True)})
    d = bytes(range(8))
    ok = [(v, True) for v in d] + [(L.checksum(d), True)]
    assert r.rx_response(0x3C, ok) == "rx_ok"


def test_window_option_gates_the_data_bits_of_pid_and_response():
    """window=(lo, hi): a data bit carries its value only from lo to hi of its bit time and the opposite level otherwise;
    start and stop bits are untouched."""
    bit = 1000.0
    d = bytes([0xA5])
    b = L.build_frame(0, bit, 0x05, data=d, window=(0.4, 0.6))
    for name, value, t_start, _ in b.fields:
        if name == "sync":
            continue
        for i in range(8):
            t = t_start + (1 + i) * bit
            v = (value >> i) & 1
            assert b.wave.level_at(int(t + 0.5 * bit)) == v, (name, i)
            assert b.wave.level_at(int(t + 0.1 * bit)) == 1 - v, (name, i)
            assert b.wave.level_at(int(t + 0.9 * bit)) == 1 - v, (name, i)
        assert b.wave.level_at(int(t_start + 0.5 * bit)) == 0                      # start bit
        assert b.wave.level_at(int(t_start + 9.5 * bit)) == 1                      # stop bit
    # a receiver that samples in the window decodes the frame; one that samples outside gets the complement of every bit
    fl = L.decode_fields(b.wave, b.marks["pid_start"] - 1, bit, 3)
    assert [f.value for f in fl] == [L.pid(5), 0xA5, L.frame_checksum(5, d, True)]


def test_send_option_truncates_the_response():
    bit = 500.0
    data = bytes([1, 2, 3])
    for k in range(5):
        b = L.build_frame(0, bit, 0x10, data=data, send=k)
        rep = L.response_report(b.wave, b.marks["pid_end"], bit, 3)
        assert rep["n"] == min(k, 4)
    assert L.build_frame(0, bit, 0x10, data=data, send=0).wave.edges[-1][0] <= L.build_frame(0, bit, 0x10).wave.edges[-1][0] + 1
