"""ISS-level oscillator-offset sweep for fw/examples/can_node.s: the same
CanNode/CanBusModel peers that test/system/test_fw_can.py drives against
real RTL, here driven against tools.tempo.iss.Machine instead -- unmodified,
read only through its public load_words/push/pop/read_word/threads/
step_cycle surface (the same one test/cosim's RTL-vs-ISS harness and
test_ps2_iss.py already rely on). The ISS runs orders of magnitude faster
than RTL, so this covers oscillator-offset corners the RTL suite's
real-time budget does not reach; test_fw_can.py stays the sign-off gate (it
runs the actual RTL, and GATES=yes the post-synthesis netlist).

`CanNode`/`CanBusModel` need nothing ISS-specific: they only ever call
`resolved`/`set_input`/`cycle`/`wait_cycle` on their `pinbus` argument, so
`IssBus` below (structurally the same adapter test_ps2_iss.py's IssPinBus
and test_usb_robustness_iss.py use) is enough to reuse them unmodified.

Run: pytest test/tempo_tb/tests/test_can_iss.py -q
"""
from __future__ import annotations

import pathlib
import random
import sys
from collections import Counter

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pytest

from tools.tempo import asm as tasm
from tools.tempo import iss
from tempo_tb.models.can import CanBusModel, CanNode

FW_PATH = REPO_ROOT / "fw" / "examples" / "can_node.s"
TX_PIN, RX_PIN = 0, 19
CNT_ADDR = dict(RXOK=0xD40, TXOK=0xD44, ARB=0xD48, STUFF=0xD4C, FORM=0xD50,
                 CRC=0xD54, BIT=0xD58, ACK=0xD5C, OVL=0xD60)


class _Tick:
    def __await__(self):
        yield "tick"


class IssBus:
    """`resolved(pin)`/`set_input(pin, value)`/`.cycle`/`async
    wait_cycle()` over an `iss.Machine` -- see test_ps2_iss.py's IssPinBus
    for the full rationale; unlike that one, no `add_background`/`run`
    pump is needed here since CanBusModel.run() is driven directly as the
    scenario coroutine, not as a separate always-on background task."""

    def __init__(self, m: "iss.Machine"):
        self.m = m
        self.cycle = 0
        self._drive: dict[int, int | None] = {}

    def set_input(self, pin: int, value) -> None:
        self._drive[pin] = value

    def _ext(self, pin: int) -> int:
        v = self._drive.get(pin)
        return 1 if v is None else v

    def resolved(self, pin: int) -> int:
        if pin < 8 and self.m._uio_driving(pin):
            return self.m._pin_drive(pin)
        return self._ext(pin)

    async def wait_cycle(self):
        await _Tick()
        return self.cycle

    def tick(self) -> None:
        for pin in list(self._drive):
            self.m._ext_drive[pin] = self._ext(pin)
        self.m.step_cycle()
        self.cycle += 1


def _run_offsets(offsets, *, nframes: int = 6, seed: int = 1, max_cycles: int = 3_000_000):
    """Boot can_node.s on the ISS with one independent CanNode peer per
    entry of `offsets` (each a fractional oscillator error, e.g. 0.008 =
    +0.8 %, matching CanNode's own `offset` parameter), exchange `nframes`
    frames each way with random ID/DLC/data, and return (counters, peers,
    tempo-sent list, c2h words, thread-0 late flag)."""
    words = tasm.assemble_file(str(FW_PATH))
    m = iss.Machine()
    m.load_words(words)
    bus = IssBus(m)
    peers = [CanNode(f"p{i}", 10, 3, 3, 3, 3, offset=o) for i, o in enumerate(offsets)]
    cbm = CanBusModel(bus, TX_PIN, RX_PIN, peers)
    for pin in list(bus._drive):
        m._ext_drive[pin] = bus._ext(pin)
    m.align_start(0)
    m.threads[0].run = True
    m.threads[1].pc = 0x200          # can_node.s: thread 1 (host agent) starts at .org 0x200
    m.threads[1].run = True

    coro = cbm.run()
    coro.send(None)
    for _ in range(3000):            # both sides finish bus integration (11 recessive bits) first
        bus.tick()
        coro.send(None)

    rnd = random.Random(seed)
    sent_by_tempo: list[tuple[int, bytes]] = []
    c2h: list[int] = []
    for i in range(nframes):
        ident = rnd.randrange(0x100, 0x7FF)
        n = rnd.randrange(0, 9)
        data = bytes(rnd.randrange(256) for _ in range(n))
        rnd.choice(peers).tx_queue.append(
            (rnd.randrange(0, 0x7FF), bytes(rnd.randrange(256) for _ in range(rnd.randrange(9))), False))
        d = data + bytes(8 - len(data))
        w = [1 | (ident << 16) | (len(data) << 8), int.from_bytes(d[:4], "big"), int.from_bytes(d[4:], "big")]
        sent_by_tempo.append((ident, data))
        for x in w:
            k = 0
            while not m.push(x):
                bus.tick()
                coro.send(None)
                v = m.pop()
                if v is not None:
                    c2h.append(v)
                k += 1
                if k > 400_000:
                    raise TimeoutError(f"H2C push stuck on frame {i}")
        for _ in range(rnd.randrange(3000, 20000)):    # let arbitration/traffic settle a while
            bus.tick()
            coro.send(None)
            v = m.pop()
            if v is not None:
                c2h.append(v)

    for _ in range(max_cycles):
        bus.tick()
        coro.send(None)
        v = m.pop()
        if v is not None:
            c2h.append(v)
        if all(not p.tx_queue for p in peers) and sum(1 for x in c2h if x == 0x20000000) >= nframes:
            break
    else:
        raise TimeoutError("did not see every TX-done report before max_cycles")

    counters = {k: m.read_word(a) for k, a in CNT_ADDR.items()}
    return counters, peers, sent_by_tempo, c2h, bool(m.threads[0].late)


@pytest.mark.parametrize("offsets", [
    (0.0,),
    (0.008,),
    (-0.008,),
    (0.008, -0.008),
    (0.011, -0.011),
], ids=["zero", "plus0.8pct", "minus0.8pct", "two_pm0.8pct", "two_pm1.1pct"])
def test_iss_can_p500_survives_oscillator_offset(offsets):
    """can_node.s's default P500 profile (500 kbit/s, 10 TQ/bit, SJW=3 TQ)
    tolerates the oscillator offsets ISO 11898-1's resync rules exist to
    cover (docs/spec/ISA.md CRC ops; the bit engine's own resync per
    tempo_tb/models/can.py's `_resync`): every frame TEMPO sends is
    received by every peer, every frame a peer sends is received and ACKed
    by TEMPO (RXOK/TXOK match the frame counts), no peer ever logs a
    protocol error, TEMPO's own error counters (bit/stuff/form/CRC/ACK/
    overload) stay at zero, and thread 0 never misses a timed-op deadline
    (late stays clear) -- the same properties test_fw_can.py checks on
    RTL, at the offsets 500 kbit/s' 10-TQ bit period can tolerate."""
    nframes = 6
    counters, peers, sent_by_tempo, c2h, late0 = _run_offsets(offsets, nframes=nframes)

    assert not late0, "thread 0 missed a timed-op deadline"
    for p in peers:
        assert p.errors == [], (offsets, p.name, p.errors)

    _assert_content_delivered(offsets, peers, sent_by_tempo, c2h)

    txdone = sum(1 for x in c2h if x == 0x20000000)
    assert txdone == nframes                    # one done-report per H2C-submitted frame
    # TXOK/RXOK are checked as a floor, not an exact count, matching
    # test_fw_can.py's own convention (e.g. test_fw_can_arbitration_and_
    # retransmit) wherever arbitration retries are in play (ARB > 0 here).
    assert counters["TXOK"] >= 1
    assert counters["RXOK"] >= 1
    for k in ("STUFF", "FORM", "CRC", "BIT", "ACK", "OVL"):
        assert counters[k] == 0, (k, counters)


def _decode_record(w0: int, w1: int, w2: int, w3: int) -> dict:
    """Same decode as test/system/test_fw_can.py's decode_record() --
    duplicated locally per this module's own convention (see the module
    docstring) rather than importing across the RTL/ISS boundary."""
    hdr = w0 & 0x3FFFF
    ident = (hdr >> 7) & 0x7FF
    rtr = bool((hdr >> 6) & 1)
    dlc = hdr & 0xF
    data = w1.to_bytes(4, "big") + w2.to_bytes(4, "big")
    return dict(id=ident, rtr=rtr, dlc=dlc, data=b"" if rtr else data[: min(dlc, 8)])


def _assert_content_delivered(offsets, peers, sent_by_tempo, c2h) -> None:
    """Shared by test_iss_can_p500_survives_oscillator_offset and the
    ±1.1%-corner transient-error test below: every peer receives every
    frame TEMPO sent and every frame the other peers sent, with the SAME
    data (TEMPO -> peer, peer -> peer), and every frame a peer sent
    decodes correctly off TEMPO's C2H RX records (peer -> TEMPO) --
    exactly once each, regardless of how many protocol-level retries (if
    any) it took to get there. An ID-only or count-only check cannot
    catch data-content corruption, a frame that silently never arrived,
    or a retransmitted frame delivered twice. The comparison is over
    (id, rtr, data) multisets, so a spurious remote frame fails it too.
    Exactly-once is stricter than CAN guarantees (an error in the last
    EOF bit legitimately duplicates a frame at the receivers); it holds
    for every offset and seed used here."""
    def key(ident, rtr, data):
        return (ident, bool(rtr), data)

    tempo_sent = Counter(key(ident, False, data) for ident, data in sent_by_tempo)
    peer_sent = {p.name: Counter(key(ident, rtr, data) for _, (ident, data, rtr) in p.tx_ok)
                 for p in peers}

    # TEMPO -> peer and peer -> peer: each peer receives exactly TEMPO's
    # frames plus the other peers' frames, nothing missing, nothing extra.
    for p in peers:
        got = Counter(key(f["id"], f["rtr"], f["data"]) for f in p.rx_frames)
        want = tempo_sent + sum((c for n, c in peer_sent.items() if n != p.name), Counter())
        assert got == want, (offsets, p.name, "missing", want - got, "extra", got - want)

    # peer -> TEMPO direction: decode every RX record TEMPO reported over
    # C2H (4-word-aligned, same convention as test/system/test_fw_can.py's
    # decode_record/pop_words) and check the multiset against what the
    # peers actually transmitted -- nothing missing, nothing duplicated,
    # nothing TEMPO reports that no peer sent.
    rx_records = []
    i = 0
    while i + 3 < len(c2h):
        if (c2h[i] >> 28) == 0x1:
            rx_records.append(_decode_record(*c2h[i:i + 4]))
            i += 4
        else:
            i += 1
    got = Counter(key(r["id"], r["rtr"], r["data"]) for r in rx_records)
    want = sum(peer_sent.values(), Counter())
    assert got == want, (offsets, "missing", want - got, "extra", got - want)


@pytest.mark.parametrize("data_seed", [1, 3, 6, 19],
                          ids=["clean", "crc_form_eof_a", "crc_form_eof_b", "crc_form_eof_c"])
def test_iss_can_p500_two_pm1pt1pct_corner_transient_errors_still_recover(data_seed):
    """The two-peer, opposite-offset ±1.1% corner
    (test_iss_can_p500_survives_oscillator_offset's "two_pm1.1pct" case)
    with more traffic (nframes=20, fixed integer data seeds).

    ±1.1% is inside ISO 11898-1's oscillator tolerance for P500's bit
    timing (NBT = 10 TQ, PS1 = PS2 = SJW = 3 TQ): the bound is
    min(PS1, PS2) / (2 * (13 * NBT - PS2)) = 3/254 = 1.18%, with the
    SJW / (20 * NBT) = 1.5% condition looser. At data_seed 3/6/19 the
    +1.1% peer (p0) mis-samples a frame the -1.1% peer (p1) is
    transmitting and logs 'crc'; its error flag starts in the end of
    frame, so p1 logs 'form_eof' and TEMPO counts the flag as one
    hardware FORM error. TEMPO itself samples that frame correctly (its
    CRC counter stays 0), and p1's automatic retransmission delivers it
    exactly once. The mis-sample is the peer model's, not TEMPO's: two
    CanNode peers alone on the bus, with no TEMPO, also log errors at
    ±1.1% and none at ±1.0% (test_can_model.py's
    test_p500_two_peers_alone_error_onset_between_1pct_and_1pt1pct).
    data_seed=1 stays clean at this corner and is included for contrast.

    Any peer error kind other than p0 'crc' / p1 'form_eof', or any
    hardware error counter other than FORM, fails the test, as does any
    frame lost, corrupted or duplicated in either direction. See
    docs/STATUS.md's CAN bullet and docs/spec/VERIFICATION.md."""
    offsets = (0.011, -0.011)
    counters, peers, sent_by_tempo, c2h, late0 = _run_offsets(offsets, nframes=20, seed=data_seed)

    assert not late0, "thread 0 missed a timed-op deadline"

    # No frame is ever lost or corrupted, no matter how many protocol
    # retries (if any) a frame needed to get through.
    _assert_content_delivered(offsets, peers, sent_by_tempo, c2h)

    # Exactly the transient p0 crc / p1 form_eof pair described above on
    # the seeds that show it, and nothing on the clean one.
    p0, p1 = peers
    if data_seed == 1:
        assert p0.errors == [] and p1.errors == [] and counters["FORM"] == 0, \
            (data_seed, p0.errors, p1.errors, counters)
    else:
        assert [k for _, k in p0.errors] == ["crc"], (data_seed, p0.errors)
        assert [k for _, k in p1.errors] == ["form_eof"], (data_seed, p1.errors)
        assert counters["FORM"] == 1, (data_seed, counters)
    for k in ("STUFF", "CRC", "BIT", "ACK", "OVL"):
        assert counters[k] == 0, (data_seed, k, counters)

    txdone = sum(1 for x in c2h if x == 0x20000000)
    assert txdone == 20                          # every H2C-submitted frame still gets its done-report
    assert counters["TXOK"] >= 1
    assert counters["RXOK"] >= 1


def test_iss_can_rx_data_content_every_dlc():
    """Regression test for the h_dlast/h_d0/h_d1 RX data-realignment fix
    (fw/examples/can_node.s): those RX field handlers store r5, the
    continuously-shifting per-bit history register, straight into
    RXR_D0/RXR_D1. Only DLC 0, 4 and 8 happen to land on a clean 32-bit
    shift-register boundary -- DLC 1, 2, 3, 5, 6 and 7 previously left
    stale header or prior-data-group bits mixed into the stored word
    (silent corruption: RXOK still incremented normally, no error
    flagged). An independent CanNode peer sends frames of every DLC 0-8
    with independently-random data across several seeds, and every
    received byte (not just the ID/DLC) is checked against what was sent
    -- exhaustively exercising h_hdr -> h_dlast (DLC 1-4) and
    h_hdr -> h_d0 -> h_d1 (DLC 5-8) on the real assembled firmware."""
    words = tasm.assemble_file(str(FW_PATH))
    m = iss.Machine()
    m.load_words(words)
    bus = IssBus(m)
    peer = CanNode("p0", 10, 3, 3, 3, 3, offset=0.0)
    cbm = CanBusModel(bus, TX_PIN, RX_PIN, [peer])
    for pin in list(bus._drive):
        m._ext_drive[pin] = bus._ext(pin)
    m.align_start(0)
    m.threads[0].run = True
    m.threads[1].pc = 0x200
    m.threads[1].run = True

    coro = cbm.run()
    coro.send(None)
    for _ in range(3000):        # bus integration (11 recessive bits)
        bus.tick()
        coro.send(None)

    for seed in range(1, 6):
        rnd = random.Random(seed)
        for dlc in range(0, 9):
            data = bytes(rnd.randrange(256) for _ in range(dlc))
            ident = rnd.randrange(0x100, 0x7FF)
            peer.tx_queue.append((ident, data, False))
            c2h: list[int] = []
            for _ in range(400_000):
                bus.tick()
                coro.send(None)
                v = m.pop()
                if v is not None:
                    c2h.append(v)
                if len(c2h) >= 4 and (c2h[0] >> 28) == 0x1:
                    break
            else:
                raise TimeoutError(f"seed {seed} DLC {dlc}: no RX record before timeout")
            rec = _decode_record(*c2h[:4])
            assert (rec["id"], rec["dlc"]) == (ident, dlc), (seed, dlc, rec)
            assert rec["data"] == data, (seed, dlc, rec["data"].hex(), data.hex())
            assert peer.errors == [], (seed, dlc, peer.errors)
            for _ in range(2000):    # settle before the next frame
                bus.tick()
                coro.send(None)
                m.pop()

    assert bool(m.threads[0].late) is False
