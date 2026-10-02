"""Firmware-level system tests for the PS/2 keyboard DEVICE emulation (PRD
S3): assemble fw/examples/ps2_keyboard.s with the real assembler, load
(backdoor into the generic RTL memory; over SPI at gate level and with
MEM=ihp), run, and check against the independent PS/2 host
(keyboard-controller) peer model in tempo_tb/models/ps2.py (VERIFICATION.md
layer L3).

This module does not import test_firmware (per the task's isolation rules);
boot() below is the same pattern, copied locally.

P_BAT/P_POR (real IBM defaults: 400 ms / 600 ms) and P_ACC (510 us) are
host-patched down to a few thousand cycles before `run` in every test here
so the suite finishes in a reasonable amount of simulated time; P_LOW/
P_HIGH/P_T1/P_IDLE/P_SAMP/P_LEAD are left at the firmware's own real-timing
defaults (40/40/20/55/15/40 us) so the actual protocol exchange is checked
at spec timing.

Run: make -C test COCOTB_TEST_MODULES=test_fw_ps2
"""
from __future__ import annotations

import os
import pathlib
import sys

import cocotb
from cocotb.triggers import ClockCycles

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.tempo import asm as tasm                    # noqa: E402
from tempo_tb import PinBus, SpiHost                    # noqa: E402
from tempo_tb.clock import start_clock
from tempo_tb.gl_init import force_flops                # noqa: E402
from tempo_tb.models.ps2 import Ps2HostModel            # noqa: E402

CLK_NS = 20
TIMEOUT = dict(timeout_time=200, timeout_unit="ms")
GL_NETLIST = os.environ.get("TEMPO_GL_NETLIST")

# ---- ps2_keyboard.s pin-space indices and SRAM map (see its own header) ---
CLK, DATA = 0, 1
LED_SCROLL, LED_NUM, LED_CAPS = 10, 11, 12

A_LOW, A_HIGH, A_T1, A_IDLE, A_SAMP, A_LEAD, A_ACC, A_BAT, A_POR = \
    0x04, 0x08, 0x0C, 0x10, 0x14, 0x18, 0x1C, 0x20, 0x24
S_LEDS, S_MODE, S_EN, S_LAST, S_RQ, S_RQN, S_SBH, S_SBN, S_TYPM, S_TXB = \
    0xE00, 0xE04, 0xE08, 0xE0C, 0xE10, 0xE14, 0xE18, 0xE1C, 0xE20, 0xE24
S_TEND, S_SET = 0xE30, 0xE34
C_TX, C_TXAB, C_RX, C_PAR, C_FRM, C_HAB, C_OVR, C_LATE, C_DROP = \
    0xE40, 0xE44, 0xE48, 0xE4C, 0xE50, 0xE54, 0xE58, 0xE5C, 0xE60

# Scaled-for-simulation BAT/POR/acceptance timing (cycles at 50 MHz).
FAST_ACC, FAST_BAT, FAST_POR = 800, 1500, 1500


def fw(name: str) -> list[int]:
    return tasm.assemble_file(str(ROOT / "fw" / "examples" / f"{name}.s"))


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


async def start_device(dut, *, acc=FAST_ACC, bat=FAST_BAT, por=FAST_POR):
    """Boot, load ps2_keyboard.s, patch the BAT/POR/acceptance timing down
    for simulation, start thread 0, and attach a Ps2HostModel. Returns
    (pins, host_spi, ps2)."""
    pins, host = await boot(dut)
    await host.load_program(fw("ps2_keyboard"))
    await host.write_mem(A_ACC, [acc])
    await host.write_mem(A_BAT, [bat])
    await host.write_mem(A_POR, [por])
    await host.run((0,))
    ps2 = Ps2HostModel(pins, CLK, DATA, cyc_per_us=50)
    ps2.start()
    return pins, host, ps2


@cocotb.test(**TIMEOUT)
async def test_fw_ps2_power_on_and_scan_codes(dut):
    """Power-on BAT completes with AA; a plain make code, an F0-prefixed
    break, and an E0-prefixed extended code are each sent with the right
    prefix bytes, correct odd parity and framing (checked by the model),
    over real IBM-timed frames."""
    pins, host, ps2 = await start_device(dut)

    assert await ps2.recv() == 0xAA                         # power-on BAT complete
    assert ps2.errors == [], ps2.errors

    await host.push([0x1C])                                 # plain make, set-2 'A'
    assert await ps2.recv() == 0x1C

    await host.push([0x1C | (1 << 8)])                       # break
    assert await ps2.recv() == 0xF0
    assert await ps2.recv() == 0x1C

    await host.push([0x1C | (1 << 9)])                       # extended (E0)
    assert await ps2.recv() == 0xE0
    assert await ps2.recv() == 0x1C

    assert ps2.errors == [], ps2.errors
    await ClockCycles(dut.clk, 4000)                         # recv() returns at the 11th fall; C_TX counts at the 11th rise
    assert (await host.read_mem(C_TX, 1))[0] == 6            # AA + 1C + F0,1C + E0,1C
    assert (await host.read_mem(C_LATE, 1))[0] == 0          # no timed op ever queued late

    await host.push([0xFFFFFFFF])
    await host.wait_halted(0, timeout_cycles=5_000)
    assert await host.haltcode(0) == 0


@cocotb.test(**TIMEOUT)
async def test_fw_ps2_host_commands(dut):
    """0xFF reset (FA, lines-high acceptance, BAT, AA), 0xED (FA, FA, LEDs
    set), 0xEE echo, 0xF2 identify (FA AB 83), 0xFE resend of the last byte,
    and a bad-parity byte answered FE -- IBM "Commands from the System"."""
    pins, host, ps2 = await start_device(dut)
    assert await ps2.recv() == 0xAA

    # ---- 0xFF: reset ----
    assert await ps2.send(0xFF) is True
    assert await ps2.recv() == 0xFA
    assert await ps2.recv() == 0xAA                           # after A_ACC quiet + BAT
    assert (await host.read_mem(S_EN, 1))[0] == 1            # scanning re-enabled after reset

    # ---- 0xED: set LEDs (Scroll|Caps) ----
    assert await ps2.send(0xED) is True
    assert await ps2.recv() == 0xFA
    assert await ps2.send(0b101) is True                     # Scroll + Caps
    assert await ps2.recv() == 0xFA
    assert pins.resolved(LED_SCROLL) == 1
    assert pins.resolved(LED_NUM) == 0
    assert pins.resolved(LED_CAPS) == 1
    last_ed_option = 0b101

    # ---- 0xEE: echo ----
    assert await ps2.send(0xEE) is True
    assert await ps2.recv() == 0xEE

    # ---- 0xF2: read ID ----
    assert await ps2.send(0xF2) is True
    assert await ps2.recv() == 0xFA
    assert await ps2.recv() == 0xAB
    assert await ps2.recv() == 0x83

    # ---- 0xFE: resend repeats the last byte sent, not itself ----
    assert await ps2.send(0xFE) is True
    assert await ps2.recv() == 0x83                          # last byte sent was 0x83 (Read ID)

    # ---- bad parity: answered with a resend request (0xFE) ----
    assert await ps2.send(0xEE, bad_parity=True) is True     # link-level ACK still happens
    assert await ps2.recv() == 0xFE
    assert (await host.read_mem(C_PAR, 1))[0] == 1

    # ---- framing error (stop bit 0): also answered FE ----
    assert await ps2.send(0xEE, framing_error=True) is True
    assert await ps2.recv() == 0xFE
    assert (await host.read_mem(C_FRM, 1))[0] == 1

    assert ps2.errors == [], ps2.errors
    assert (await host.read_mem(S_LEDS, 1))[0] == last_ed_option

    await host.push([0xFFFFFFFF])
    await host.wait_halted(0, timeout_cycles=5_000)
    assert await host.haltcode(0) == 0


@cocotb.test(**TIMEOUT)
async def test_fw_ps2_host_inhibit_and_abort(dut):
    """A host inhibit that lands on a device frame's own start bit (well
    before its 10th CLK fall) aborts it: lines released, TXABORT counted
    once, the byte re-sent whole later, with no duplicate. (This test does
    not exercise a host inhibit issued once the device is simply
    idle-polling between frames, waiting for the next P_IDLE gap.)"""
    pins, host, ps2 = await start_device(dut)
    assert await ps2.recv() == 0xAA

    await host.push([0x76])                                  # a scan byte to transmit
    # Land the inhibit right on the frame's own start bit (DATA falls while
    # CLK is still high -- well before the 10th fall / 43,000-cycle frame).
    for _ in range(8_000):
        await ClockCycles(dut.clk, 1)
        if pins.resolved(DATA) == 0 and pins.resolved(CLK) == 1:
            break
    await ps2.inhibit(150)
    assert (await host.read_mem(C_TXAB, 1))[0] == 1
    assert await ps2.recv(timeout_us=3000) == 0x76            # retransmitted whole, once released
    assert ps2.errors == [], ps2.errors
    assert [b for _, b in ps2.received].count(0x76) == 1      # not duplicated

    await host.push([0xFFFFFFFF])
    await host.wait_halted(0, timeout_cycles=5_000)
    assert await host.haltcode(0) == 0
