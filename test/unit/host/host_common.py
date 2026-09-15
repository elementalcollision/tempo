"""Shared setup/constants for the tempo_host cocotb tests."""

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, RisingEdge

from spi_master import SpiMaster

CLK_PERIOD_NS = 10  # 100 MHz core clock (arbitrary; only ratios to SCK matter)

# ---- HCMD_* (tempo_defs.vh) ----
HCMD_NOP       = 0x00
HCMD_WRITE_MEM = 0x01
HCMD_READ_MEM  = 0x02
HCMD_WRITE_CSR = 0x03
HCMD_READ_CSR  = 0x04
HCMD_PUSH      = 0x05
HCMD_POP       = 0x06
HCMD_STATUS    = 0x07
HCMD_ID        = 0x08

# ---- CSR_* (tempo_defs.vh) ----
CSR_ID        = 0x00
CSR_VERSION   = 0x01
CSR_CTRL      = 0x02
CSR_STATUS    = 0x03
CSR_PC0       = 0x04
CSR_PC1       = 0x05
CSR_HALTCODE  = 0x06
CSR_TIME      = 0x07
CSR_PINS      = 0x08
CSR_POUT      = 0x09
CSR_PINCFG    = 0x0A
CSR_FLAGS     = 0x0B
CSR_IRQ_MASK  = 0x0C
CSR_SIGNALS   = 0x0D
CSR_SCRATCH   = 0x0E
CSR_H2C_FREE  = 0x0F
CSR_T0_R0     = 0x10
CSR_T1_R0     = 0x18

TEMPO_ID_WORD = 0x504D4554
TEMPO_VERSION = 0x00000001

# CTRL bits
CTRL_RUN0      = 0
CTRL_RUN1      = 1
CTRL_STEP0     = 4
CTRL_STEP1     = 5
CTRL_RST0      = 8
CTRL_RST1      = 9
CTRL_TIME_RST  = 16
CTRL_CLR_ILLEG = 17


def le_bytes(word):
    """32-bit int -> 4 little-endian bytes (byte0 = LSB), matching HOST.md."""
    return [
        word & 0xFF,
        (word >> 8) & 0xFF,
        (word >> 16) & 0xFF,
        (word >> 24) & 0xFF,
    ]


def from_le_bytes(bs):
    """4 little-endian bytes -> 32-bit int."""
    return bs[0] | (bs[1] << 8) | (bs[2] << 16) | (bs[3] << 24)


def addr_bytes(byte_addr):
    """16-bit byte address -> [addr_lo, addr_hi] as sent over SPI."""
    return [byte_addr & 0xFF, (byte_addr >> 8) & 0xFF]


def write_csr_payload(idx, value):
    return [HCMD_WRITE_CSR, idx] + le_bytes(value)


def read_csr_payload(idx):
    return [HCMD_READ_CSR, idx, 0, 0, 0, 0, 0]


async def read_csr(spi, idx):
    rsp = await spi.transfer(read_csr_payload(idx))
    return from_le_bytes(rsp[3:7])


async def start_clock(dut):
    cocotb.start_soon(Clock(dut.clk, CLK_PERIOD_NS, units="ns").start())


async def reset_dut(dut, cycles=5):
    dut.rst.value = 1
    await ClockCycles(dut.clk, cycles)
    await RisingEdge(dut.clk)
    dut.rst.value = 0
    await RisingEdge(dut.clk)


def drive_stub_defaults(dut):
    """Idle/default values for every stubbed status/FIFO input."""
    dut.halted.value = 0
    dut.haltcode.value = 0
    dut.pc_dbg.value = 0
    dut.illegal.value = 0
    dut.dbg_rdata.value = 0

    dut.time_q.value = 0
    dut.pins_q.value = 0
    dut.pout_q.value = 0
    dut.pcfg_q.value = 0
    dut.late_q.value = 0
    dut.flags_q.value = 0
    dut.sig_q.value = 0
    dut.h2c_level.value = 0
    dut.c2h_level.value = 0
    dut.h2c_ovf.value = 0
    dut.irq.value = 0

    dut.h_push_ok.value = 1

    dut.grant_delay.value = 0
    for i in range(4):
        dut.pop_fifo_mem[i].value = 0


async def setup(dut, sck_period_cycles=6, grant_delay=0):
    """Start the clock, drive reset, set stub defaults, return an SpiMaster."""
    await start_clock(dut)
    drive_stub_defaults(dut)
    dut.grant_delay.value = grant_delay
    await reset_dut(dut)

    spi = SpiMaster(dut.sck, dut.cs_n, dut.mosi, dut.miso, dut.clk,
                     sck_period_cycles=sck_period_cycles)
    await ClockCycles(dut.clk, 4)
    return spi


def transfer_cycles(nbytes, sck_period_cycles=6, margin=40):
    """Upper bound on the clk-cycle duration of an SpiMaster.transfer() of
    nbytes bytes, plus margin. Used to size a concurrent pulse recorder."""
    half = sck_period_cycles // 2
    return nbytes * 8 * 2 * half + 4 * half + margin


async def record_pulses(dut, getter, ncycles):
    """Sample int(getter()) on every rising clk edge for `ncycles` cycles.

    Meant to run concurrently (via cocotb.start_soon) with an SPI transfer so
    that a single-cycle pulse produced partway through the transfer -- at a
    byte_done boundary whose exact clk-cycle offset we don't want to
    hardcode in the test -- is reliably caught.

    Returns a list of (cycle_index, value) for cycles where value != 0.
    """
    samples = []
    for i in range(ncycles):
        await RisingEdge(dut.clk)
        v = int(getter())
        if v:
            samples.append((i, v))
    return samples


def assert_single_pulse(samples, expected_value):
    assert len(samples) == 1, f"expected exactly one pulse, got {samples}"
    _, val = samples[0]
    assert val == expected_value, f"expected pulse value {expected_value:#x}, got {val:#x}"
