"""RTL sign-off of the SPI firmware in fw/examples: the CS-aware target spi_slave.s, the nRF24L01-style register device
spi_regdev.s and the buffered controller spi_master.s, against the independent peer models in tempo_tb/models
(SpiMasterPeer: edge-sampled MISO with a set-up check and explicit CS timing; Nrf24Regs; SpiSlaveModel), with the real
host port (SpiHost) for TXBUF / RXBUF / the C2H tokens.

The ISS proof (test/tempo_tb/tests/test_spi_target_iss.py) carries the sweeps; this module is the gate: the contract
numbers of the firmware headers on the real RTL (Icarus; CI runs it under Verilator with `rtl (spi)`).  Where the ISS
proves a bound from both sides over many phases, the RTL checks it at the boundary points.

One boot per test; every session resets the chip (clock, PinBus and host survive), reloads the program and builds the
master peer BEFORE the firmware runs (it idles SCK at CPOL: an undriven pad reads as a pull-up 1, which a running
slave would take for a clock edge).  After any peer wait the test awaits a clock edge before it writes a DUT signal
(the peer returns in the ReadOnly phase).

Run: make -C test NO_DUMP=yes COCOTB_TEST_MODULES=test_fw_spi
"""
from __future__ import annotations

import os
import pathlib
import random
import struct
import sys

import cocotb
from cocotb.triggers import ClockCycles

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.tempo import asm as tasm                       # noqa: E402
from tempo_tb import PinBus, SpiHost                      # noqa: E402
from tempo_tb.clock import start_clock                    # noqa: E402
from tempo_tb.gl_init import force_flops                  # noqa: E402
from tempo_tb.models.nrf24 import Nrf24Regs               # noqa: E402
from tempo_tb.models.spi import SpiMasterPeer, SpiSlaveModel   # noqa: E402

CLK_NS = 20
TIMEOUT = dict(timeout_time=200, timeout_unit="ms")
GL_NETLIST = os.environ.get("TEMPO_GL_NETLIST")
CS, MOSI, MISO, SCK = 0, 1, 2, 3
TXBUF, RXBUF, REGS = 0x400, 0x440, 0x400
GA, GP, SMIN = 100, 170, 20            # published: CS high after whole bytes / after a cut byte; CS fall -> first edge
RELEASE = 32                           # published: MISO released this long after CS rises
T1_PIN = 11                            # thread 1's square wave (uo_out[3])


def fw_path(name: str) -> pathlib.Path:
    return ROOT / "fw" / "examples" / f"{name}.s"


def fw(name: str) -> list[int]:
    return tasm.assemble_file(str(fw_path(name)))


# thread 1: a 200-cycle square wave on pin 11, timed with WAITT, beside the target
T1 = """
.org 0x200
t1:     rdtime  r2
loop1:  addi    r2, r2, 100
        waitt   r2, 0
        setp    0x800
        addi    r2, r2, 100
        waitt   r2, 0
        clrp    0x800
        b       loop1
"""

M8 = [(cp, ch, ms) for cp in (0, 1) for ch in (0, 1) for ms in (True, False)]
M4MIX = [(0, 0, True), (1, 1, True), (0, 1, False), (1, 0, False)]       # every mode, both bit orders
M4 = [(0, 0), (0, 1), (1, 0), (1, 1)]


def tok(n, partial=0, under=0, late=0):
    return (n & 0xFFFF) | (partial << 16) | (under << 21) | (late << 22)


async def boot(dut):
    """test_firmware.py's boot(): clock, reset, PinBus, SpiHost with the backdoor memory."""
    start_clock(dut, CLK_NS)
    dut.ena.value = 1
    dut.rst_n.value = 0
    pins = PinBus(dut)
    pins.start()
    host = SpiHost(dut, backdoor=True)
    if GL_NETLIST:                       # gate level: give every flop a value before reset does
        await ClockCycles(dut.clk, 2)
        await force_flops(dut, dut.user_project, dut.clk, pathlib.Path(GL_NETLIST))
    await ClockCycles(dut.clk, 10)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 10)
    return pins, host


class Bench:
    def __init__(self, dut):
        self.dut = dut
        self.pins = self.host = self.m = None

    async def reset(self):
        """Boot on first use, afterwards a chip reset (the clock, PinBus and host keep running)."""
        dut = self.dut
        if self.pins is None:
            self.pins, self.host = await boot(dut)
            return
        await ClockCycles(dut.clk, 1)            # out of the peer's ReadOnly phase before touching the DUT
        dut.rst_n.value = 0
        await ClockCycles(dut.clk, 10)
        dut.rst_n.value = 1
        await ClockCycles(dut.clk, 10)

    async def session(self, words, cpol, cpha, msb, period, setup=1, threads=(0,), **kw):
        """A chip reset, the master peer, the program, the config word, thread 0 (and 1) running, 1500 cycles of boot."""
        await self.reset()
        self.pins.set_input(MISO, None)
        kw.setdefault("miso_setup", setup)
        self.m = SpiMasterPeer(self.pins, SCK, MOSI, MISO, CS, cpol=cpol, cpha=cpha, msb_first=msb,
                               period_cycles=period, **kw)
        await self.host.load_program(words)
        await self.host.push([cpol | (cpha << 1) | (int(msb) << 2)])
        if 1 in threads:
            await self.host.set_pc1(0x200)
        await self.host.run(threads)
        await ClockCycles(self.dut.clk, 1500)
        return self.m

    async def set_tx(self, data):
        data = bytes(data) + bytes((-len(data)) % 4)
        await self.host.write_mem(TXBUF, list(struct.unpack("<%dI" % (len(data) // 4), data)))

    async def rxbuf(self, n):
        ws = await self.host.read_mem(RXBUF, (n + 3) // 4)
        return b"".join(struct.pack("<I", w) for w in ws)[:n]

    async def regs(self):
        ws = await self.host.read_mem(REGS, 64)
        return b"".join(struct.pack("<I", w) for w in ws)

    async def settle(self, cycles=300):
        await ClockCycles(self.dut.clk, cycles)


async def oe_monitor(pins, out):
    """Cycles at which the chip drives MISO although the CS pad has been high for more than RELEASE cycles."""
    hi_since = None
    while True:
        await pins.wait_cycle()
        if pins.resolved(CS):
            hi_since = pins.cycle if hi_since is None else hi_since
            if pins.get_output(MISO)[1] and pins.cycle - hi_since > RELEASE:
                out.append(pins.cycle)
        else:
            hi_since = None


async def oe_any(pins, out):
    while True:
        await pins.wait_cycle()
        out.append(pins.get_output(MISO)[1])


def report(name, ok, detail=""):
    cocotb.log.info(f"SPI {name}: {'ok' if ok else 'BAD'} {detail}")
    return ok


def check(fails, name, ok, detail=""):
    if not report(name, ok, detail):
        fails.append(f"{name} {detail}")


# ---------------------------------------------------------------------------
# The target: spi_slave.s
# ---------------------------------------------------------------------------

@cocotb.test(**TIMEOUT)
async def test_fw_spi_target_modes(dut):
    """8 mode/order combos at P=16: frames of 3 / 5 / 1 bytes, TXBUF rewritten per frame; MISO, RXBUF and the token
    exact, and MISO never driven while CS has been high for more than 32 cycles."""
    words = fw("spi_slave")
    b = Bench(dut)
    fails = []
    for cpol, cpha, msb in M8:
        tag = f"{cpol}{cpha}{int(msb)}"
        await b.session(words, cpol, cpha, msb, 16)
        bad_oe = []
        mon = cocotb.start_soon(oe_monitor(b.pins, bad_oe))
        for n, seed in ((3, 1), (5, 2), (1, 3)):
            rnd = random.Random(seed + cpol * 8 + cpha * 4 + int(msb))
            tx = bytes(rnd.randrange(256) for _ in range(n))
            resp = bytes(rnd.randrange(256) for _ in range(n))
            await b.set_tx(resp)
            nv = len(b.m.violations)
            fr = await b.m.frame(tx, cs_setup=24, cs_hold=8, cs_high=40)
            await b.settle()
            t = await b.host.pop()
            rb = await b.rxbuf(n)
            check(fails, f"modes {tag} n={n}", fr.rx == resp and rb == tx and t == [tok(n)]
                  and len(b.m.violations) == nv,
                  f"miso={fr.rx.hex()} want={resp.hex()} rx={rb.hex()} tok={[hex(x) for x in t]}")
        mon.cancel()
        check(fails, f"modes {tag} MISO oe while CS high", not bad_oe, str(bad_oe[:3]))
    assert not fails, fails


@cocotb.test(**TIMEOUT)
async def test_fw_spi_target_ceiling(dut):
    """4 mode/order combos: (P8, 1 cycle of MISO set-up) and (P10, 2) are exact and violation free; (P8, 2) records
    set-up violations; (P6, 0) reads wrong MISO (16-byte frames, CS set-up 40)."""
    words = fw("spi_slave")
    b = Bench(dut)
    fails = []
    for cpol, cpha, msb in M4MIX:
        for P, s, expect in ((8, 1, True), (10, 2, True), (8, 2, False), (6, 0, False)):
            await b.session(words, cpol, cpha, msb, P, setup=s)
            tx = bytes(range(0x40, 0x50))
            resp = bytes((7 * i + 3) & 0xFF for i in range(16))
            await b.set_tx(resp)
            fr = await b.m.frame(tx, cs_setup=40, cs_hold=P, cs_high=40)
            await b.settle()
            t = await b.host.pop()
            rb = await b.rxbuf(16)
            ok = fr.rx == resp and rb == tx and t == [tok(16)] and not b.m.violations
            check(fails, f"ceiling {cpol}{cpha}{int(msb)} P={P} s={s} expect={'exact' if expect else 'fail'}",
                  ok == expect, f"miso_ok={fr.rx == resp} rxbuf_ok={rb == tx} viol={len(b.m.violations)}")
    assert not fails, fails


@cocotb.test(**TIMEOUT)
async def test_fw_spi_target_cs_timing(dut):
    """CS set-up (tCSS): CPHA 0 exact at S=16, CPHA 1 exact at S=12 and not at S=11 (4 idle phases); four frames back
    to back at the published CS-high times (100 / 170 after a cut byte); a frame that begins too early (CS high 20 /
    40 / 60) is skipped whole and reported late, MISO never driven, the next frame exact."""
    words = fw("spi_slave")
    b = Bench(dut)
    fails = []
    # -- tCSS
    for cpol, cpha in M4:
        for S in ((16,) if cpha == 0 else (12, 11)):
            oks = []
            for ph in range(4):
                await b.session(words, cpol, cpha, True, 20, setup=1)
                await b.set_tx(b"\x96\x69")
                if ph:
                    await ClockCycles(dut.clk, ph)
                fr = await b.m.frame(b"\x3c\xc3", cs_setup=S, cs_hold=8, cs_high=40)
                await b.settle()
                t = await b.host.pop()
                rb = await b.rxbuf(2)
                oks.append(fr.rx == b"\x96\x69" and rb == b"\x3c\xc3" and t == [tok(2)] and not b.m.violations)
            cocotb.log.info(f"SPI tcss mode {cpol}{cpha} S={S}: {''.join('1' if o else '0' for o in oks)}")
            if S == 11:
                check(fails, f"tcss {cpol}{cpha} S=11 fails somewhere", not all(oks), str(oks))
            else:
                check(fails, f"tcss {cpol}{cpha} S={S} exact", all(oks), str(oks))
    # -- back to back at the published CS-high times
    for cpol, cpha, msb in ((0, 0, True), (0, 1, True), (1, 0, False), (1, 1, True)):
        for P in (10, 16):
            await b.session(words, cpol, cpha, msb, P, setup=1)
            await b.set_tx(b"\x0f\xf0\x55\xaa")
            specs = [(b"\x01\x02\x03", None), (b"\x04\x05", 11), (b"\x06\x07\x08\x09", None), (b"\x0a", 3)]
            frs = []
            for tx, ab in specs:
                G = GP if (ab is not None and ab % 8) else GA
                frs.append(await b.m.frame(tx, abort_after_bits=ab, cs_setup=SMIN, cs_hold=2, cs_high=G))
            await b.settle()
            t = await b.host.pop()
            miso_ok = [fr.rx for fr in frs] == [b"\x0f\xf0\x55", b"\x0f", b"\x0f\xf0\x55\xaa", b""]
            check(fails, f"b2b {cpol}{cpha}{int(msb)} P={P}",
                  t == [tok(3), tok(1, 3), tok(4), tok(0, 3)] and miso_ok and not b.m.violations,
                  f"t={[hex(x) for x in t]} miso={[fr.rx.hex() for fr in frs]}")
    # -- a frame that starts too early is skipped and reported
    for cpol, cpha in ((0, 0), (1, 1)):
        for G in (20, 40, 60):
            await b.session(words, cpol, cpha, True, 16)
            await b.set_tx(b"\x12\x34")
            await b.m.frame(b"\x01\x02", cs_setup=24, cs_hold=4, cs_high=G)
            oe = []
            mon = cocotb.start_soon(oe_any(b.pins, oe))
            await b.m.frame(b"\x03\x04", cs_setup=40, cs_hold=4, cs_high=10)
            mon.cancel()
            await b.settle()
            t = await b.host.pop()
            fr3 = await b.m.frame(b"\x05\x06", cs_setup=24, cs_hold=4, cs_high=40)
            await b.settle()
            t3 = await b.host.pop()
            check(fails, f"late {cpol}{cpha} G={G}",
                  t == [tok(2), 1 << 22] and not any(oe[RELEASE:]) and fr3.rx == b"\x12\x34" and t3 == [tok(2)],
                  f"t={[hex(x) for x in t]} t3={[hex(x) for x in t3]} oe_hi={sum(oe[RELEASE:])} miso3={fr3.rx.hex()}")
    assert not fails, fails


@cocotb.test(**TIMEOUT)
async def test_fw_spi_target_framing(dut):
    """Frames cut after k = 0, 1, 4, 7, 12, 19 bits report them and cost nothing (next frame exact); SCK pulses with
    CS high while a bus-mate drives MISO leave the next frame exact, with no contention (PinBus raises PinContention
    if the chip drives MISO at the same time) and MISO never enabled."""
    words = fw("spi_slave")
    b = Bench(dut)
    fails = []
    for cpol, cpha, msb in M4MIX:
        tag = f"{cpol}{cpha}{int(msb)}"
        await b.session(words, cpol, cpha, msb, 16)
        bad_oe = []
        mon = cocotb.start_soon(oe_monitor(b.pins, bad_oe))
        for k in (0, 1, 4, 7, 12, 19):
            await b.set_tx(b"\xa1\xb2\xc3")
            fr = await b.m.frame(b"\x11\x22\x33", abort_after_bits=k, cs_setup=24, cs_hold=4, cs_high=200)
            await b.settle(200)
            t1 = await b.host.pop()
            fr2 = await b.m.frame(b"\x44\x55", cs_setup=24, cs_hold=8, cs_high=40)
            await b.settle()
            t2 = await b.host.pop()
            rb = await b.rxbuf(2)
            check(fails, f"partial {tag} k={k}",
                  t1 == [tok(k // 8, k % 8)] and fr.rx == b"\xa1\xb2\xc3"[:k // 8] and fr2.rx == b"\xa1\xb2"
                  and rb == b"\x44\x55" and t2 == [tok(2)],
                  f"t1={[hex(x) for x in t1]} t2={[hex(x) for x in t2]} miso2={fr2.rx.hex()} rb={rb.hex()}")
        for n in (3, 8, 13):
            b.pins.set_input(MISO, n & 1)
            await b.m.junk_clocks(n)
            b.pins.set_input(MISO, None)
            await ClockCycles(dut.clk, 10)
            await b.set_tx(b"\x5e\xe5")
            fr = await b.m.frame(b"\x77\x88", cs_setup=24, cs_hold=8, cs_high=40)
            await b.settle()
            t = await b.host.pop()
            rb = await b.rxbuf(2)
            check(fails, f"foreign {tag} n={n}", fr.rx == b"\x5e\xe5" and rb == b"\x77\x88" and t == [tok(2)],
                  f"t={[hex(x) for x in t]} miso={fr.rx.hex()} rb={rb.hex()}")
        mon.cancel()
        check(fails, f"oe-while-cs-high {tag}", not bad_oe, str(bad_oe[:3]))
    assert not fails, fails


@cocotb.test(**TIMEOUT)
async def test_fw_spi_thread1_free(dut):
    """Thread 1 runs a 200-cycle square wave on pin 11 (WAITT-timed) beside the target: every half period stays
    exactly 100 cycles while 4 frames run (modes 00 and 11), and the frames are exact.  No host traffic during the
    frames (the C2H FIFO holds the 4 tokens)."""
    words = tasm.assemble(fw_path("spi_slave").read_text() + T1, include_base=ROOT)
    b = Bench(dut)
    fails = []
    for cpol, cpha in ((0, 0), (1, 1)):
        await b.session(words, cpol, cpha, True, 10, threads=(0, 1))
        b.pins.watch(T1_PIN)
        b.pins.clear_events()
        await b.set_tx(bytes(range(0xC0, 0xC8)))
        ok = []
        for k in range(4):
            tx = bytes((k * 11 + i) & 0xFF for i in range(5))
            fr = await b.m.frame(tx, cs_setup=24, cs_hold=4, cs_high=GA + 60)
            ok.append(fr.rx == bytes(range(0xC0, 0xC5)))
        t_end = b.pins.cycle
        await b.settle()
        t = await b.host.pop()
        edges = [c for c, p, lvl in b.pins.events if p == T1_PIN and c <= t_end][1:]    # [0] is the level when the watch began
        gaps = sorted({y - x for x, y in zip(edges, edges[1:])})
        check(fails, f"thread1 {cpol}{cpha}", all(ok) and t == [tok(5)] * 4 and gaps == [100] and len(edges) >= 20,
              f"miso_ok={ok} tokens={[hex(x) for x in t]} edges={len(edges)} gaps={gaps}")
        b.pins.unwatch(T1_PIN)
    assert not fails, fails


# ---------------------------------------------------------------------------
# The register device: spi_regdev.s against the nRF24L01 oracle
# ---------------------------------------------------------------------------

SCRIPT = [b"\xff", b"\x00\x00", b"\x03\x00", b"\x0a\x00\x00\x00\x00\x00", b"\x20\x0b", b"\x00\x00",
          b"\x30\x11\x22\x33\x44\x55", b"\x10\x00\x00\x00\x00\x00", "RXDR", b"\xff", b"\x27\x40", b"\xff",
          b"\x61\x00\x00", b"\x17\x00", (b"\x25\x5a\xa5", 13), b"\x05\x00"]


@cocotb.test(**TIMEOUT)
async def test_fw_spi_regdev(dut):
    """The 16-frame script (every command class, the STATUS.RX_DR handshake, a write cut mid data byte) against the
    oracle in the 4 modes at the published SCK floor (32 / 52 cycles) and at the measured one (28 / 46): MISO, tokens
    and the register file exact.  One step below the measured floor (26 / 44, modes 0 and 1) some CS set-up of 8 must
    fail."""
    words = fw("spi_regdev")
    b = Bench(dut)
    fails = []
    for P0, P1 in ((32, 52), (28, 46)):
        for cpol, cpha in M4:
            P = P0 if cpha == 0 else P1
            m = await b.session(words, cpol, cpha, True, P)
            ora = Nrf24Regs()
            bad = []
            for k, f in enumerate(SCRIPT):
                if f == "RXDR":
                    regs = await b.regs()
                    w = struct.unpack_from("<I", regs, 0x38)[0] | 0x40
                    await b.host.write_mem(REGS + 0x38, [w])
                    ora.mem[0x38] |= 0x40
                    continue
                tx, ab = f if isinstance(f, tuple) else (f, None)
                fr = await m.frame(tx, abort_after_bits=ab, cs_setup=SMIN, cs_hold=2, cs_high=200)
                nfull = len(tx) if ab is None else ab // 8
                want = ora.frame(tx[:nfull]) if nfull else b""
                if fr.rx != want[:nfull]:
                    bad.append((k, fr.rx.hex(), want.hex()))
                await b.settle(100)
                toks = await b.host.pop()
                wt = nfull | ((0 if ab is None else ab % 8) << 16) | ((tx[0] << 24) if nfull else 0)
                if toks != [wt]:
                    bad.append((k, "tok", [hex(x) for x in toks], hex(wt)))
            if await b.regs() != bytes(ora.mem):
                bad.append("register file")
            if m.violations:
                bad.append(("viol", m.violations[:2]))
            check(fails, f"regdev {cpol}{cpha} P={P}", not bad, str(bad[:3]))
    for cpol, cpha, P_ok, P_bad in ((0, 0, 28, 26), (0, 1, 46, 44)):
        counts = {}
        for P in (P_bad, P_ok):
            nbad = 0
            for S in range(20, 28):
                m = await b.session(words, cpol, cpha, True, P)
                ora = Nrf24Regs()
                fr = await m.frame(b"\x0a\x00\x00\x00", cs_setup=S, cs_hold=2, cs_high=100)
                await ClockCycles(dut.clk, 10)
                nbad += fr.rx != ora.frame(b"\x0a\x00\x00\x00") or bool(m.violations)
            counts[P] = nbad
        cocotb.log.info(f"SPI regdev floor {cpol}{cpha}: failing CS set-ups {counts[P_bad]}/8 at P={P_bad}, "
                        f"{counts[P_ok]}/8 at P={P_ok}")
        check(fails, f"regdev floor {cpol}{cpha}", counts[P_bad] >= 1 and counts[P_ok] == 0, str(counts))
    assert not fails, fails


# ---------------------------------------------------------------------------
# The controller: spi_master.s
# ---------------------------------------------------------------------------

async def master_case(b, words, cpol, cpha, msb, P, n, seed):
    """One descriptor of n bytes against the repo's SpiSlaveModel, which is running BEFORE the firmware starts (a
    start-up CS glitch would be seen as a frame), through the real host port."""
    dut = b.dut
    await b.reset()
    pins, host = b.pins, b.host
    pins.set_input(MISO, None)
    rnd = random.Random(seed)
    tx = [rnd.randrange(256) for _ in range(n)]
    resp = [rnd.randrange(256) for _ in range(n)]
    slave = SpiSlaveModel(pins, sck=SCK, mosi=MOSI, miso=MISO, cs=CS, cpol=cpol, cpha=cpha, msb_first=msb,
                          response_bytes=bytes(resp))
    slave.start()
    await host.load_program(words)
    await host.run((0,))
    desc = n | (cpol << 8) | (cpha << 9) | (int(msb) << 10) | (P << 16)
    await host.push([desc] + tx[:3])
    for i in range(3, n, 3):
        await host.push(tx[i:i + 3])
    got = []
    for _ in range(60):
        got += await host.pop()
        if len(got) >= n:
            break
        await ClockCycles(dut.clk, 200)
    await ClockCycles(dut.clk, 300)
    slave.stop()
    ok = got == resp and slave.received == tx and not slave.errors
    return ok, got, resp, slave.received, tx, [str(e) for e in slave.errors[:2]]


@cocotb.test(**TIMEOUT)
async def test_fw_spi_master_fast(dut):
    """spi_master.s at SCK periods 6, 8, 12, 24, 44, 100 in the 4 modes (MSB first, LSB first in mode 3), 7 bytes
    through the real host port with a slave that listens from boot: exact."""
    words = fw("spi_master")
    b = Bench(dut)
    fails = []
    for P in (6, 8, 12, 24, 44, 100):
        row = []
        for cpol in (0, 1):
            for cpha in (0, 1):
                msb = not (cpol and cpha)
                ok, got, resp, rx, tx, errs = await master_case(b, words, cpol, cpha, msb, P, 7,
                                                                P * 4 + cpol * 2 + cpha)
                row.append("1" if ok else "0")
                if not ok:
                    fails.append(f"master P={P} {cpol}{cpha}: got={got} resp={resp} rx={rx} tx={tx} errs={errs}")
        cocotb.log.info(f"SPI master P={P}: {''.join(row)}")
    assert not fails, fails
