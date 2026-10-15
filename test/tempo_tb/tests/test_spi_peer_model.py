"""Self-tests of tempo_tb.models.spi.SpiMasterPeer: no firmware, no simulator.  The peer talks to a LoopBus (a
cycle-stepped pad model) whose slave drives MISO a programmable number of cycles `d` after each SCK drive edge, exactly
the way the chip's slave path does with d = 3.  That pins the model's cycle accounting, which every ceiling number in
test_spi_target_iss.py and test/system/test_fw_spi.py depends on:

  * with `miso_sample="edge"` and set-up N the bytes are exact and no violation is recorded  <=>  P/2 - d >= max(N, 1)
  * a set-up the target cannot meet is reported in `.violations`, not silently passed
  * MOSI is stable around the sampling edge as asked (default: changed on the drive edge; `mosi_lead`; `mosi_delay`
    = the master's clock-to-out, MOSI changes exactly that many cycles after the drive edge)
  * `abort_after_bits` returns the partial bits, `junk_clocks` toggles SCK with CS high, CS timings are honoured
  * the old half-period sampler (`miso_sample="mid"`) accepts what the edge sampler rejects (why SpiMasterModel
    cannot find a ceiling)
"""
from __future__ import annotations

import pytest

from tempo_tb.models.spi import SpiMasterPeer

SCK, MOSI, MISO, CS = 3, 1, 2, 0


class _Tick:
    def __await__(self):
        yield "tick"


class LoopBus:
    """pinbus-shaped, cycle stepped.  The master's set_input() is visible on the pad in the same cycle (the ISS
    adapters' behaviour); a slave process sees the pads of the current cycle and may schedule MISO changes."""

    def __init__(self, slave):
        self.cycle = 0
        self._ext = {SCK: 0, MOSI: 0, CS: 1}
        self.miso = 1                       # undriven: pull-up
        self.slave = slave
        self.sck_log: list[tuple[int, int]] = []
        self.cs_log: list[tuple[int, int]] = []
        self.mosi_log: list[tuple[int, int]] = []
        slave.attach(self)

    def set_input(self, pin, value):
        self._ext[pin] = value

    def resolved(self, pin):
        return self.miso if pin == MISO else self._ext[pin]

    def watch(self, *pins):
        pass

    async def wait_cycle(self):
        await _Tick()
        return self.cycle

    def tick(self):
        for log, pin in ((self.sck_log, SCK), (self.cs_log, CS), (self.mosi_log, MOSI)):
            if not log or log[-1][1] != self._ext[pin]:
                log.append((self.cycle, self._ext[pin]))
        self.slave.step(self.cycle, self._ext[SCK], self._ext[CS], self._ext[MOSI])
        self.cycle += 1


class DelaySlave:
    """SPI slave: sends `resp` MSB first, MISO changes `d` cycles after its drive edge (the first bit of a CPHA=0
    frame when CS falls), samples MOSI on the sampling edge and records the byte."""

    def __init__(self, resp, cpol, cpha, d):
        self.resp, self.cpol, self.cpha, self.d = list(resp), cpol, cpha, d
        self.prev_sck = cpol
        self.prev_cs = 1
        self.bits = []
        self.pending = []                    # (cycle, level)
        self.nbit = 0
        self.mosi_bits: list[int] = []
        self.bus = None

    def attach(self, bus):
        self.bus = bus

    def _next_bit(self):
        i = self.nbit
        self.nbit += 1
        byte = self.resp[i // 8] if i // 8 < len(self.resp) else 0xFF
        return (byte >> (7 - i % 8)) & 1

    def _apply(self, cyc):
        while self.pending and self.pending[0][0] <= cyc:
            self.bus.miso = self.pending.pop(0)[1]

    def step(self, cyc, sck, cs, mosi):
        """`d` is the pad-to-pad latency: a drive edge that reaches the pad in cycle c changes MISO in cycle c + d."""
        if cs == 1:
            if self.prev_cs == 0:
                self.bus.miso = 1
            self.nbit = 0
            self.prev_cs, self.prev_sck = cs, sck
            self._apply(cyc)
            return
        if self.prev_cs == 1 and self.cpha == 0:
            self.pending.append((cyc + self.d - 1, self._next_bit()))
        lead = self.prev_sck == self.cpol and sck != self.cpol
        trail = self.prev_sck != self.cpol and sck == self.cpol
        drive, samp = (lead, trail) if self.cpha else (trail, lead)
        if samp:
            self.mosi_bits.append(mosi)
        if drive:
            self.pending.append((cyc + self.d - 1, self._next_bit()))
        self.prev_cs, self.prev_sck = cs, sck
        self._apply(cyc)


def run(coro, bus, limit=20000):
    try:
        coro.send(None)
        for _ in range(limit):
            bus.tick()
            coro.send(None)
    except StopIteration as e:
        return e.value
    raise TimeoutError


def one(cpol, cpha, P, d, setup, tx=b"\xA5\x3C", resp=b"\x5A\xC3", fkw=None, **kw):
    sl = DelaySlave(resp, cpol, cpha, d)
    bus = LoopBus(sl)
    m = SpiMasterPeer(bus, SCK, MOSI, MISO, CS, cpol=cpol, cpha=cpha, period_cycles=P, miso_setup=setup, **kw)
    fr = run(m.frame(tx, **(fkw or {})), bus)
    return m, fr, sl, bus


MODES = [(c, p) for c in (0, 1) for p in (0, 1)]


@pytest.mark.parametrize("cpol,cpha", MODES)
@pytest.mark.parametrize("P", [6, 8, 10, 12, 16])
@pytest.mark.parametrize("d", [1, 2, 3, 4])
@pytest.mark.parametrize("setup", [0, 1, 2, 3])
def test_edge_sampler_accounting(cpol, cpha, P, d, setup):
    """Exact bytes and no violation exactly when the half period leaves max(setup, 1) cycles after the MISO delay."""
    m, fr, sl, bus = one(cpol, cpha, P, d, setup, cs_setup=P)       # first bit: CS fall -> edge is P cycles
    want = (P // 2 - d) >= max(setup, 1)
    got = fr.rx == b"\x5A\xC3" and not m.violations
    assert got == want, (P, d, setup, fr.rx.hex(), m.violations[:2])
    assert sl.mosi_bits == [(b >> (7 - i)) & 1 for b in b"\xA5\x3C" for i in range(8)]


def test_violations_name_the_failed_window():
    m, fr, _, _ = one(0, 0, 8, 3, 2)           # margin 1 < set-up 2: data still right, but reported
    assert m.violations and all(k == "miso_setup" for _, k, _ in m.violations)
    m, fr, _, _ = one(0, 0, 8, 3, 1)
    assert not m.violations


def test_mid_sampler_hides_what_the_edge_sampler_finds():
    """period 6, MISO delay 3: the half-period sampler (the old SpiMasterModel's) reads the right bits, the
    edge sampler does not."""
    m, fr, _, _ = one(0, 0, 6, 3, 0, miso_sample="mid", cs_setup=6)
    assert fr.rx == b"\x5A\xC3"
    m, fr, _, _ = one(0, 0, 6, 3, 0, miso_sample="edge", cs_setup=6)
    assert fr.rx != b"\x5A\xC3"


def test_miso_hold_window():
    m, fr, _, _ = one(0, 0, 10, 3, 0, miso_hold=2)
    assert not m.violations
    m, fr, _, _ = one(0, 0, 10, 3, 0, miso_hold=9)          # MISO changes half a period later: inside a 9-cycle hold
    assert any(k == "miso_hold" for _, k, _ in m.violations)


@pytest.mark.parametrize("cpol,cpha", MODES)
def test_abort_after_bits(cpol, cpha):
    m, fr, sl, bus = one(cpol, cpha, 10, 3, 1, tx=b"\xFF\xFF", fkw=dict(abort_after_bits=11), cs_setup=10)
    assert fr.rx == b"\x5A" and fr.partial_bits == 3 and fr.rx_bits[8:] == [1, 1, 0]
    assert len(fr.rx_bits) == 11
    # SCK returned to idle before CS rose, and CS is high at the end
    assert bus.sck_log[-1][1] == cpol and bus.cs_log[-1][1] == 1
    assert bus._ext[CS] == 1


def test_zero_bit_frame_and_cs_timings():
    sl = DelaySlave(b"", 0, 0, 3)
    bus = LoopBus(sl)
    m = SpiMasterPeer(bus, SCK, MOSI, MISO, CS, period_cycles=10, cs_setup=5, cs_hold=7, cs_high=11)
    fr = run(m.frame(b"\x12", abort_after_bits=0), bus)
    assert fr.rx == b"" and fr.partial_bits == 0
    fall = [c for c, lvl in bus.cs_log if lvl == 0][0]
    rise = [c for c, lvl in bus.cs_log if lvl == 1 and c > fall][0]
    assert rise - fall == 5 + 7                              # cs_setup + cs_hold (no clocks)
    assert fr.t_cs_rise - fr.t_cs_fall == 12


def test_cs_setup_hold_and_gap_with_clocks():
    m, fr, sl, bus = one(0, 0, 10, 3, 0, tx=b"\xA5\x3C", cs_setup=9, cs_hold=6, byte_gap=17)
    fall = [c for c, lvl in bus.cs_log if lvl == 0][0]
    first = [c for c, lvl in bus.sck_log if lvl == 1][0]
    last_edge = [c for c, lvl in bus.sck_log][-1]
    rise = [c for c, lvl in bus.cs_log if lvl == 1 and c > fall][0]
    assert first - fall == 9 and rise - last_edge == 6
    leads = [c for c, lvl in bus.sck_log if lvl == 1]
    assert leads[8] - leads[7] == 10 + 17                    # the byte gap sits between bytes 0 and 1


@pytest.mark.parametrize("cpol,cpha", MODES)
def test_mosi_lead(cpol, cpha):
    """mosi_lead=N moves each MOSI bit N cycles before its sampling edge; default is on the drive edge."""
    m, fr, sl, bus = one(cpol, cpha, 12, 3, 0, tx=b"\xA5", resp=b"\x00", cs_setup=12, mosi_lead=2)
    assert sl.mosi_bits == [(0xA5 >> (7 - i)) & 1 for i in range(8)]
    # the line is changed 2 cycles before each sampling edge (look at bit 1 in mode 0: 0xA5 = 1 0 1 ...)
    if cpha == 0 and cpol == 0:
        changes = [c for c, v in bus.mosi_log]
        edges = [c for c, v in bus.sck_log if v == 1]
        assert any(e - c == 2 for e in edges for c in changes)


def test_junk_clocks_with_cs_high():
    sl = DelaySlave(b"", 0, 0, 3)
    bus = LoopBus(sl)
    m = SpiMasterPeer(bus, SCK, MOSI, MISO, CS, period_cycles=8)
    run(m.junk_clocks(5), bus, limit=200)
    ups = [c for c, v in bus.sck_log if v == 1]
    assert len(ups) == 5 and all(lvl == 1 for _, lvl in bus.cs_log)


def test_constructor_drives_idle():
    sl = DelaySlave(b"", 1, 0, 3)
    bus = LoopBus(sl)
    SpiMasterPeer(bus, SCK, MOSI, MISO, CS, cpol=1, period_cycles=8)
    assert bus._ext == {SCK: 1, MOSI: 0, CS: 1}


def test_odd_period_rejected():
    with pytest.raises(ValueError):
        SpiMasterPeer(LoopBus(DelaySlave(b"", 0, 0, 3)), SCK, MOSI, MISO, CS, period_cycles=7)


@pytest.mark.parametrize("cpol,cpha", MODES)
@pytest.mark.parametrize("d", [1, 2, 3])
def test_mosi_delay(cpol, cpha, d):
    """mosi_delay=d changes every MOSI bit exactly d cycles after its drive edge: CPHA 1 the bit's own leading
    edge, CPHA 0 the previous bit's trailing edge (the CS fall for a frame's first bit).  0xAA flips MOSI at
    every bit, so all eight changes are visible."""
    m, fr, sl, bus = one(cpol, cpha, 12, 3, 0, tx=b"\xAA", resp=b"\x00", cs_setup=12, mosi_delay=d)
    active = 1 - cpol
    leads = [c for c, lvl in bus.sck_log if lvl == active]
    trails = [c for c, lvl in bus.sck_log if lvl == cpol][1:]            # [0] is the idle level at cycle 0
    fall = [c for c, lvl in bus.cs_log if lvl == 0][0]
    assert len(leads) == len(trails) == 8
    if cpha:
        drive_edges = leads
    else:
        drive_edges = [fall] + trails[:-1]
    changes = [c for c, _ in bus.mosi_log][1:]                         # [0] is the idle level at cycle 0
    assert changes == [e + d for e in drive_edges], (changes, drive_edges)
    assert sl.mosi_bits == [(0xAA >> (7 - i)) & 1 for i in range(8)]    # still valid at every sampling edge


def test_mosi_delay_validation():
    """mosi_delay and mosi_lead are alternatives (ValueError with both); a delay below zero is rejected, and one
    that would move a bit to or past its sampling edge is rejected when the frame is planned."""
    bus = LoopBus(DelaySlave(b"", 0, 0, 3))
    with pytest.raises(ValueError):
        SpiMasterPeer(bus, SCK, MOSI, MISO, CS, period_cycles=10, mosi_lead=2, mosi_delay=1)
    with pytest.raises(ValueError):
        SpiMasterPeer(bus, SCK, MOSI, MISO, CS, period_cycles=10, mosi_delay=-1)
    for cpha in (0, 1):
        with pytest.raises(ValueError):
            one(0, cpha, 8, 3, 0, mosi_delay=4)                          # half a period: at the sampling edge
        one(0, cpha, 8, 3, 0, mosi_delay=3)                              # the largest that still precedes it
