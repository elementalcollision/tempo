"""RTL sign-off of fw/examples/sent_rx.s, the SAE J2716 SENT receiver (post-freeze addition, 2026-11-12; the RTL is unchanged
since the v0.3-signoff tag).  The streams are built by the independent peer model (tempo_tb/models/sent.py: message_ticks,
stream_edges, Drive) and applied to ui_in[3] (pin 19) one clock at a time; the C2H records are popped through the real host
port (SpiHost) and the counters read with READ_MEM.  The ISS is the golden model: every stream is also run on the ISS (Machine,
the same firmware words) and the records and counters must be identical, and equal to what the stream's construction says the
receiver must report (Stream.records()).

The stream builders and the ISS rig are those of test/tempo_tb/tests/test_sent_rx_iss.py, loaded from that file.  Each stream
makes at most 4 records (the C2H FIFO holds 4) and the host pops once at the end.

  test_fw_sent_rx_reference   three frames and a CRC error, nominal tick 150 cycles
  test_fw_sent_rx_tolerance   frames at 80 % and 120 % of the nominal tick (120 and 180 cycles), then 0.1 % outside it
  test_fw_sent_rx_errors      pause configured, 3 data nibbles: CRC error, a nibble out of range, a good frame, a pause out of range
  test_fw_sent_rx_slow        nominal 4500 cycles per tick (90 us), one data nibble, transmitter at 120 % (5400 cycles)

Run: make -C test NO_DUMP=yes COCOTB_TEST_MODULES=test_fw_sent_rx   (add SIM=verilator for about 6x speed)
"""
from __future__ import annotations

import importlib.util
import os
import pathlib
import sys

import cocotb
from cocotb.triggers import ClockCycles

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tempo_tb import PinBus, SpiHost                      # noqa: E402
from tempo_tb.clock import start_clock                    # noqa: E402
from tempo_tb.gl_init import force_flops                  # noqa: E402
from tempo_tb.models import sent as S                     # noqa: E402

_p = ROOT / "test" / "tempo_tb" / "tests" / "test_sent_rx_iss.py"
_spec = importlib.util.spec_from_file_location("test_sent_rx_iss_rig", _p)
R = importlib.util.module_from_spec(_spec)
sys.modules["test_sent_rx_iss_rig"] = R
_spec.loader.exec_module(R)

CLK_NS = 20
TIMEOUT = dict(timeout_time=900, timeout_unit="ms")
GL_NETLIST = os.environ.get("TEMPO_GL_NETLIST")
PIN = R.PIN
CNT = ("good", "crc", "cal", "nib", "pause", "drop", "clamp", "sync", "last")
START_DELAY = 4000                  # the stream's first fall lands this many cycles after the run (start-up takes 3006)


async def boot(dut):
    start_clock(dut, CLK_NS)
    dut.ena.value = 1
    dut.rst_n.value = 0
    pins = PinBus(dut)
    pins.start()
    host = SpiHost(dut, backdoor=True)
    if GL_NETLIST:
        await ClockCycles(dut.clk, 2)
        await force_flops(dut, dut.user_project, dut.clk, pathlib.Path(GL_NETLIST))
    await ClockCycles(dut.clk, 10)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 10)
    return pins, host


class Bench:
    def __init__(self, dut):
        self.dut = dut
        self.pins = self.host = None

    async def reset(self):
        if self.pins is None:
            self.pins, self.host = await boot(self.dut)
            return
        await ClockCycles(self.dut.clk, 1)
        self.dut.rst_n.value = 0
        await ClockCycles(self.dut.clk, 10)
        self.dut.rst_n.value = 1
        await ClockCycles(self.dut.clk, 10)

    async def run_stream(self, st, cfg, label):
        await self.reset()
        host, pins, dut = self.host, self.pins, self.dut
        await host.load_program(list(R.SHIPPED))
        await host.write_mem(R.V_NOM, [cfg.nom, cfg.n, cfg.pause, cfg.mode])
        pins.set_input(PIN, 1)
        await ClockCycles(dut.clk, 2)
        await host.run((0,))
        base = pins.cycle + START_DELAY - st.t0
        drive = S.Drive(st.edges)
        end = st.edges[-1][0] + 5000
        last = 1
        while pins.cycle + 1 - base < end:
            lv = drive.level(pins.cycle + 1 - base)
            if lv != last:
                pins.set_input(PIN, lv)
                last = lv
            await ClockCycles(dut.clk, 1)
        recs = await host.pop()
        cnt = dict(zip(CNT, await host.read_mem(R.C_GOOD, 9)))
        status = await host.status()
        assert status & (1 << 13) == 0 and status & (1 << 12) == 0, hex(status)      # LATE0, ILLEGAL
        iss = R.play(st.edges, cfg, tail=5000)
        want = R.want_words(st.records())
        assert recs == want, (label, [hex(x) for x in recs], [hex(x) for x in want])
        assert recs == iss.words, (label, "RTL differs from the ISS", [hex(x) for x in recs], [hex(x) for x in iss.words])
        assert cnt == iss.cnt, (label, "counters", cnt, iss.cnt)
        dut._log.info(f"{label}: {len(recs)} records equal to the construction and the ISS, counters {cnt}")


@cocotb.test(**TIMEOUT)
async def test_fw_sent_rx_reference(dut):
    b = Bench(dut)
    st = R.Stream(R.Cfg())
    st.frame(0, [1, 2, 3, 4, 7, 0])
    st.frame(0xA, [0xF, 0xE, 0xD, 0xC, 0xB, 0xA])
    st.frame(5, [0, 0, 0, 0, 0, 0], bad_crc=3)
    st.frame(6, [9, 8, 7, 6, 5, 4])
    await b.run_stream(st, R.Cfg(), "reference")


@cocotb.test(**TIMEOUT)
async def test_fw_sent_rx_tolerance(dut):
    b = Bench(dut)
    st = R.Stream(R.Cfg(), tick=120.0)
    st.frame(1, [2, 3, 4, 5, 6, 7])
    st.frame(2, [8, 9, 10, 11, 12, 13], tick=180.0)
    i0 = st.frame(3, [0] * 6, tick=150 * 1.201)
    st.exp = [e for e in st.exp if e[0] < i0] + [(i0, "cal", ())]
    st.frame(4, [15] * 6, tick=120.0)
    await b.run_stream(st, R.Cfg(), "tolerance")


@cocotb.test(**TIMEOUT)
async def test_fw_sent_rx_errors(dut):
    b = Bench(dut)
    cfg = R.Cfg(pause=1, n=3)
    st = R.Stream(cfg, tick=130.0)
    st.frame(2, [5, 6, 7], pause=40, bad_crc=5)
    pl = S.message_ticks(3, [1, 2, 3], pause=40)
    pl[2] = 33
    st.raw(pl, exp=[(2, "nib", (1,))])
    st.frame(4, [9, 9, 9], pause=800, pause_bad=True)
    await b.run_stream(st, cfg, "errors")


@cocotb.test(**TIMEOUT)
async def test_fw_sent_rx_slow(dut):
    b = Bench(dut)
    cfg = R.Cfg(nom=R.NOM_MAX, n=1)
    st = R.Stream(cfg, tick=5400.0)
    st.frame(5, [9])
    await b.run_stream(st, cfg, "slow end")
