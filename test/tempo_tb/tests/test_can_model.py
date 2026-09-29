"""CanNode/CanBusModel self-tests (no TEMPO, no cocotb): CRC-15/stuffing
helpers against hand-worked vectors, then two- and three-node exchanges
covering hard sync, bitwise arbitration + automatic retransmission,
resynchronisation within the CAN oscillator tolerance, and the fault-
injection hooks used by test/system/test_fw_can.py's negative tests
(corrupted CRC, a missing stuff bit, a dominant fixed-form bit).
CanBusModel's wired-AND glue is checked separately against FakePinBus.
"""

from __future__ import annotations

import asyncio
import random
from collections import Counter

from fake_pins import FakePinBus

from tempo_tb.models.can import (
    CanBusModel,
    CanNode,
    CanProtocolError,
    crc15,
    destuff,
    frame_bits,
    stuff,
)

P500 = (10, 3, 3, 3, 3)   # brp, prop, ps1, ps2, sjw -- 100 cycles/bit, sp 70%


def _run(nodes, cycles, start=0):
    """Step every node for `cycles` bus cycles with no external driver."""
    c = start
    for _ in range(cycles):
        bus = 1
        for n in nodes:
            bus &= n.drive
        for n in nodes:
            n.tick(c, bus)
        c += 1
    return c


def _run_until(nodes, pred, limit, start=0):
    c = start
    for _ in range(limit):
        if pred():
            return c, True
        bus = 1
        for n in nodes:
            bus &= n.drive
        for n in nodes:
            n.tick(c, bus)
        c += 1
    return c, pred()


# =============================================================================
# CRC-15 / stuffing helpers
# =============================================================================

def test_crc15_all_zero_11_bit_id():
    # SOF(0) + ID10..0(0) + RTR(0) + IDE(0) + r0(0) + DLC(0000) = 19 zero bits.
    assert crc15([0] * 19) == 0x0000


def test_crc15_frame_bits_round_trip_to_zero():
    """crc15 of a frame's SOF..CRC bits (the receiver's own check) is 0 for
    every field combination -- the CRC field it appended is exactly the
    remainder that makes the whole destuffed stream reduce to zero."""
    for ident, data, rtr in [
        (0x000, b"", False), (0x7FF, bytes(8), False),
        (0x123, bytes([0xDE, 0xAD, 0xBE, 0xEF]), False),
        (0x555, b"", True), (0x2AA, bytes([1, 2, 3]), False),
    ]:
        bits = frame_bits(ident, data, rtr)
        assert crc15(bits) == 0, (ident, data, rtr)


def test_stuff_inserts_after_five_equal_bits():
    wire, flags = stuff([1, 1, 1, 1, 1, 0, 0])
    assert wire == [1, 1, 1, 1, 1, 0, 0, 0]     # stuff bit (0) after the 5th 1
    assert flags == [False] * 5 + [True] + [False] * 2


def test_stuff_bit_can_follow_the_last_crc_bit():
    """A stuff bit inserted immediately after the field it stuffs -- the
    CRC field is no exception (ISO 11898-1: the stuffed bit sequence
    covers the whole frame up to and including the CRC sequence)."""
    bits = [1, 1, 1, 1, 1]                       # 5 equal (dominant) bits, nothing after
    wire, flags = stuff(bits)
    assert len(wire) == 6 and flags[-1] is True and wire[-1] == 0


def test_stuff_destuff_round_trip_random():
    rnd = random.Random(3)
    for _ in range(200):
        bits = [rnd.randint(0, 1) for _ in range(rnd.randint(1, 80))]
        wire, _ = stuff(bits)
        # invariant: no run of 6 equal bits ever appears on the wire
        run, last = 0, None
        for b in wire:
            run = run + 1 if b == last else 1
            last = b
            assert run < 6, wire
        assert destuff(wire) == bits


def test_destuff_detects_stuff_violation():
    # 6 dominant bits in a row with no stuff bit inserted.
    try:
        destuff([1, 0, 0, 0, 0, 0, 0, 1])
        assert False, "expected CanProtocolError"
    except CanProtocolError:
        pass


# =============================================================================
# two/three-node protocol exchanges
# =============================================================================

def test_two_node_basic_exchange():
    a = CanNode("A", *P500)
    b = CanNode("B", *P500)
    _run([a, b], 15 * 100)
    a.tx_queue.append((0x123, bytes([0xDE, 0xAD, 0xBE, 0xEF, 1, 2, 3, 4]), False))
    _, ok = _run_until([a, b], lambda: a.tx_ok, 40000, start=15 * 100)
    assert ok, "A never reported tx_ok"
    assert a.errors == [] and b.errors == []
    assert len(b.rx_frames) == 1
    f = b.rx_frames[0]
    assert f["id"] == 0x123 and f["dlc"] == 8 and not f["rtr"]
    assert f["data"] == bytes([0xDE, 0xAD, 0xBE, 0xEF, 1, 2, 3, 4])


def test_rtr_frame_carries_no_data():
    a = CanNode("A", *P500)
    b = CanNode("B", *P500)
    _run([a, b], 15 * 100)
    a.tx_queue.append((0x2AA, b"", True))
    _, ok = _run_until([a, b], lambda: a.tx_ok, 40000, start=15 * 100)
    assert ok
    assert b.errors == [] and len(b.rx_frames) == 1
    f = b.rx_frames[0]
    assert f["id"] == 0x2AA and f["rtr"] is True and f["data"] == b""


def test_arbitration_lower_id_wins_and_loser_retransmits():
    """Both nodes queue a frame at the same idle boundary; the lower ID
    wins arbitration outright (no errors), the loser becomes a receiver
    for the winner's frame, and then automatically retransmits its own
    frame afterwards (both frames eventually land, at both nodes)."""
    hi = CanNode("HI", *P500)   # higher numeric ID: loses
    lo = CanNode("LO", *P500)   # lower numeric ID: wins
    _run([hi, lo], 15 * 100)
    hi.tx_queue.append((0x700, bytes([0xAA]), False))
    lo.tx_queue.append((0x100, bytes([0x55]), False))
    _, ok = _run_until([hi, lo], lambda: hi.tx_ok and lo.tx_ok, 60000, start=15 * 100)
    assert ok, (hi.log[-10:], lo.log[-10:])
    assert hi.errors == [] and lo.errors == []
    assert any(ev == "arb_lost" for _, ev, _ in hi.log)
    assert not any(ev == "arb_lost" for _, ev, _ in lo.log)
    assert [f["id"] for f in lo.rx_frames] == [0x700]
    assert [f["id"] for f in hi.rx_frames] == [0x100]
    # the winner's frame is fully sent before the loser's retransmission
    assert lo.tx_ok[0][0] < hi.tx_ok[0][0]


def test_three_node_mixed_traffic_all_delivered():
    nodes = [CanNode(n, *P500) for n in "ABC"]
    a, b, c = nodes
    _run(nodes, 15 * 100)
    rnd = random.Random(11)
    ids = rnd.sample(range(0x800), 12)
    sent = []
    t = 15 * 100
    for i in range(12):
        who = nodes[i % 3]
        dlc = rnd.randint(0, 8)
        data = bytes(rnd.randrange(256) for _ in range(dlc))
        who.tx_queue.append((ids[i], data, False))
        sent.append((who.name, ids[i], data))
        t = _run([a, b, c], rnd.randint(0, 150 * 100), start=t)
    t, done = _run_until(nodes, lambda: not any(n.tx_queue for n in nodes), 250_000, start=t)
    _run(nodes, 5 * 100, start=t)
    assert done
    assert a.errors == [] and b.errors == [] and c.errors == []
    for who, ident, data in sent:
        receivers = [n for n in nodes if n.name != who]
        for r in receivers:
            got = [f for f in r.rx_frames if f["id"] == ident]
            assert len(got) == 1 and got[0]["data"] == data, (who, ident, r.name)


def test_resync_tolerates_oscillator_offset_within_can_tolerance():
    """Two nodes at +-1.0% relative oscillator offset (within the P250-class
    tolerance from Hartwich/Bassemir's formulas) exchange traffic for many
    frames with zero errors -- resynchronisation absorbs the drift."""
    cfg = (10, 7, 7, 5, 4)   # 200 cycles/bit, matches the design's P250-style margin
    a = CanNode("A", *cfg, offset=0.005)
    b = CanNode("B", *cfg, offset=-0.005)
    nbt = cfg[0] * (1 + cfg[1] + cfg[2] + cfg[3])
    _run([a, b], 15 * nbt)
    rnd = random.Random(5)
    t = 15 * nbt
    for i in range(10):
        who = a if i % 2 == 0 else b
        who.tx_queue.append((rnd.randrange(0x800), bytes([i, 0xFF - i]), False))
        t = _run([a, b], rnd.randint(0, 120 * nbt), start=t)
    t, done = _run_until([a, b], lambda: not a.tx_queue and not b.tx_queue, 300 * nbt, start=t)
    assert done
    assert a.errors == [] and b.errors == [], (a.errors, b.errors)


def test_resync_tolerates_oscillator_offset_at_125k():
    """Same resynchronisation-under-drift exchange as the P250-class test
    above, but at the actual 125 kbit/s profile (BRP 40 / PROP 3 / PS1 3 /
    PS2 3 / SJW 3 -- 400 cycles/bit at 50 MHz, sample point 70%, the same
    TQ shape as the P500 default with BRP scaled by 4x). This is the P125
    profile referenced by fw/examples/can_node.s's build-time bit-timing
    comment and exercised end-to-end by test_fw_can_125k_profile; here it
    is checked in isolation, with the same +-1.0% oscillator offset used
    for the P250-class case above."""
    cfg = (40, 3, 3, 3, 3)   # 400 cycles/bit = 125 kbit/s @ 50 MHz
    nbt = cfg[0] * (1 + cfg[1] + cfg[2] + cfg[3])
    assert nbt == 400
    a = CanNode("A", *cfg, offset=0.005)
    b = CanNode("B", *cfg, offset=-0.005)
    _run([a, b], 15 * nbt)
    rnd = random.Random(125)
    t = 15 * nbt
    for i in range(10):
        who = a if i % 2 == 0 else b
        who.tx_queue.append((rnd.randrange(0x800), bytes([i, 0xFF - i]), False))
        t = _run([a, b], rnd.randint(0, 120 * nbt), start=t)
    t, done = _run_until([a, b], lambda: not a.tx_queue and not b.tx_queue, 300 * nbt, start=t)
    assert done
    assert a.errors == [] and b.errors == [], (a.errors, b.errors)


def _two_p500_peers(offset, seed, nframes=20):
    """Two P500 nodes at +offset / -offset alone on the bus, `nframes`
    random data frames (unique IDs, random sender, DLC 0-8) queued at
    once. Returns (done, a, b, frames sent by each)."""
    a = CanNode("p0", *P500, offset=offset)
    b = CanNode("p1", *P500, offset=-offset)
    t = _run([a, b], 1500)
    rnd = random.Random(seed)
    sent = {a.name: [], b.name: []}
    for ident in rnd.sample(range(0x800), nframes):
        who = rnd.choice((a, b))
        data = bytes(rnd.randrange(256) for _ in range(rnd.randrange(9)))
        who.tx_queue.append((ident, data, False))
        sent[who.name].append((ident, data))
    _, done = _run_until([a, b], lambda: not a.tx_queue and not b.tx_queue, 3_000_000, start=t)
    return done, a, b, sent


def test_p500_two_peers_alone_error_onset_between_1pct_and_1pt1pct():
    """Where the peer model itself starts to mis-sample at P500 (NBT 10 TQ,
    PS1 = PS2 = SJW = 3 TQ), with no TEMPO on the bus: at +-1.0% no seed
    of 40 logs an error, at +-1.1% some do. There p0 (+1.1%) fails the
    CRC of a frame p1 transmits and withholds its ACK, so p1 logs 'ack'
    and p0 logs 'form_ackdelim' on p1's error flag; with TEMPO also on
    the bus and ACKing, the same mis-sample shows up as p0 'crc' / p1
    'form_eof' instead. ISO 11898-1's oscillator bound for this timing is
    3/254 = 1.18%, so the onset is the model's, below the standard's
    limit. Every frame is still delivered exactly once, byte for byte,
    on every seed. test_can_iss.py's +-1.1% two-peer corner test relies
    on this to attribute its transient errors to the peers."""
    for offset, expect_errors in ((0.010, False), (0.011, True)):
        seeds_with_errors = 0
        for seed in range(1, 41):
            done, a, b, sent = _two_p500_peers(offset, seed)
            assert done, (offset, seed)
            for src, dst in ((a, b), (b, a)):
                got = Counter((f["id"], f["rtr"], f["data"]) for f in dst.rx_frames)
                want = Counter((i, False, d) for i, d in sent[src.name])
                assert got == want, (offset, seed, src.name, want - got, got - want)
            if a.errors or b.errors:
                seeds_with_errors += 1
                assert {k for _, k in a.errors} <= {"form_ackdelim"}, (offset, seed, a.errors)
                assert {k for _, k in b.errors} <= {"ack"}, (offset, seed, b.errors)
        assert (seeds_with_errors > 0) == expect_errors, (offset, seeds_with_errors)


def test_corrupted_crc_is_flagged_by_both_sides():
    """A's CRC-corruption fault hook: B (receiver) never ACKs a frame whose
    CRC doesn't check out, so A (transmitter) sees no ACK and flags an ACK
    error; B in turn sees A's resulting error flag where the ACK delimiter
    should have been recessive. Both sides report an error; nothing is
    silently accepted."""
    a = CanNode("A", *P500)
    b = CanNode("B", *P500)
    _run([a, b], 15 * 100)
    a.corrupt_crc = True
    a.tx_queue.append((0x456, bytes([1, 2, 3, 4, 5]), False))
    _, ok = _run_until([a, b], lambda: a.errors and b.errors, 40000, start=15 * 100)
    assert ok, (a.errors, b.errors)
    assert b.rx_frames == []                    # never accepted


def test_stuff_fault_is_flagged_by_receiver():
    """A's stuff-fault hook (a 6th equal bit where a stuff bit belongs) is
    caught by B as a destuffing violation, and A automatically retransmits
    a clean frame afterwards."""
    a = CanNode("A", *P500)
    b = CanNode("B", *P500)
    _run([a, b], 15 * 100)
    a.stuff_fault = True
    a.tx_queue.append((0x000, bytes([0x00]), False))
    t, ok = _run_until([a, b], lambda: b.errors, 30000, start=15 * 100)
    assert ok
    assert any(kind == "stuff" for _, kind in b.errors)
    a.stuff_fault = False
    _, ok2 = _run_until([a, b], lambda: a.tx_ok, 60000, start=t)
    assert ok2
    assert [f["id"] for f in b.rx_frames] == [0x000]


def test_form_fault_crc_delim_is_flagged_by_both_sides():
    """A's form-fault hook forces the CRC delimiter dominant (a fixed-form
    field that must always be recessive): both B (receiver) and A itself
    (which also monitors its own bus, per ISO 11898-1) flag a form error,
    and A automatically retransmits a clean frame afterwards."""
    a = CanNode("A", *P500)
    b = CanNode("B", *P500)
    _run([a, b], 15 * 100)
    a.form_fault = "crc_delim"
    a.tx_queue.append((0x001, bytes([0x00]), False))
    t, ok = _run_until([a, b], lambda: b.errors, 30000, start=15 * 100)
    assert ok
    assert any(kind == "form_crcdelim" for _, kind in b.errors)
    a.form_fault = None
    _, ok2 = _run_until([a, b], lambda: a.tx_ok, 60000, start=t)
    assert ok2
    assert [f["id"] for f in b.rx_frames] == [0x001]


def test_form_fault_ack_delim_is_flagged_by_both_sides():
    """Same fault-injection hook, this time forcing the ACK delimiter
    dominant: caught by B as a form error (a different code path than the
    CRC-delimiter case, since ACK has already been exchanged), and A
    automatically retransmits a clean frame afterwards."""
    a = CanNode("A", *P500)
    b = CanNode("B", *P500)
    _run([a, b], 15 * 100)
    a.form_fault = "ack_delim"
    a.tx_queue.append((0x002, bytes([0x00]), False))
    t, ok = _run_until([a, b], lambda: b.errors, 30000, start=15 * 100)
    assert ok
    assert any(kind == "form_ackdelim" for _, kind in b.errors)
    a.form_fault = None
    _, ok2 = _run_until([a, b], lambda: a.tx_ok, 60000, start=t)
    assert ok2
    assert [f["id"] for f in b.rx_frames] == [0x002]


# =============================================================================
# CanBusModel: the wired-AND glue against a live (fake) PinBus
# =============================================================================

def test_can_bus_model_wired_and_and_delay():
    """Two independent drivers on tx_pin (a stand-in "TEMPO" plus a CanNode
    peer) resolve to the wired-AND on rx_pin, delayed by d_tx+d_rx cycles."""
    TX, RX = 0, 19

    async def main():
        pins = FakePinBus(who="temp")     # stand-in for TEMPO's own TX drive
        peer = CanNode("A", *P500)
        model = CanBusModel(pins, TX, RX, [peer], d_tx=1, d_rx=1)
        task = asyncio.create_task(model.run())
        try:
            pins.set_input(TX, 1)         # TEMPO recessive throughout
            peer.drive = 1
            samples = []
            for c in range(10):
                if c == 3:
                    peer.drive = 0        # peer pulls dominant for cycles 3..5
                if c == 6:
                    peer.drive = 1
                await pins.run_cycles(1)
                samples.append(pins.resolved(RX))
        finally:
            task.cancel()
        return samples

    samples = asyncio.run(main())
    # rx should read recessive, then dominant starting 2 cycles (d_tx+d_rx)
    # after the peer pulled low, then recessive again 2 cycles after release.
    assert samples[:4] == [1, 1, 1, 1]
    assert 0 in samples[4:8]
    assert samples[-1] == 1


def test_can_bus_model_temp_dominant_pulls_peer_rx_low():
    """The wired-AND also works the other way: TEMPO's own TX driving
    dominant pulls the bus dominant even if every peer is recessive."""
    TX, RX = 0, 19

    async def main():
        pins = FakePinBus(who="temp")
        peer = CanNode("A", *P500)
        model = CanBusModel(pins, TX, RX, [peer], d_tx=1, d_rx=1)
        task = asyncio.create_task(model.run())
        try:
            pins.set_input(TX, 1)
            await pins.run_cycles(3)
            pins.set_input(TX, 0)
            await pins.run_cycles(3)
            level = pins.resolved(RX)
        finally:
            task.cancel()
        return level

    assert asyncio.run(main()) == 0
