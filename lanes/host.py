"""The host side of a lane's boot, as a per-cycle waveform.

test/cosim/test_cosim.py resets the DUT and loads it over the SPI host port
(test/tempo_tb/spi_host.py, HOST.md): WRITE_MEM for the data area and the
program, WRITE_CSR IRQ_MASK, PUSH of the pre-loaded H2C words, WRITE_CSR
CTRL (run bits + time_rst). The lane simulators write the SRAM directly
(program image, data area zero) and drive the rest over the real SPI port,
cycle for cycle as SpiHost does it:

    reset:        rst_n = 0 for 5 cycles, then 1 for 5 cycles
    transaction:  CS_n low, `half` cycles; per bit (MSB first): MOSI set,
                  `half` cycles with SCK 0, `half` cycles with SCK 1;
                  `half` cycles SCK 0, CS_n high for `half` cycles
                  (MOSI keeps its last bit between transactions, as SpiHost);
                  a transaction of odd length gets one more CS_n-high cycle

A waveform is a uint8 array, one entry per cycle, bit 0 SCK, bit 1 CS_n,
bit 2 MOSI, bit 3 rst_n: the value the pads hold during that cycle (sampled
at the rising edge that ends it). The bit timing is the same for every lane;
only the data bits (IRQ_MASK, the H2C words, the CTRL word) differ.

HOST.md requires SCK <= clk/6 (half >= 3). The lanes use half = 1 by
default (SCK = clk/2): the host port synchronises SCK, CS_n and MOSI with
the same two flops, so write-only transactions are received bit-exactly at
that rate (checked by lanes/tests: the CSRs and the H2C FIFO read back by
name, and the start-phase probe agrees with half = 4, SpiHost's default).
Nothing in a lane reads MISO.
"""
import struct

import numpy as np

SCK, CS_N, MOSI, RST_N = 1, 2, 4, 8
IDLE = CS_N | RST_N                 # SCK 0, CS_n 1, MOSI 0, out of reset

CMD_WRITE_CSR, CMD_PUSH = 0x03, 0x05
CSR_CTRL, CSR_IRQ_MASK = 0x02, 0x0C
RUN_WORD = 1 | (1 << 16)
RUN_WORD2 = 1 | 2 | (1 << 16)


def transaction(data, half=1, mosi=0):
    """Cycles of one CS_n-low transaction; returns (list, last MOSI level)."""
    out = []
    base = RST_N
    out += [base | (MOSI if mosi else 0)] * half            # CS_n asserted
    for byte in data:
        for i in range(8):
            mosi = (byte >> (7 - i)) & 1
            m = MOSI if mosi else 0
            out += [base | m] * half                        # MOSI valid, SCK low
            out += [base | m | SCK] * half                  # SCK high: the slave samples MOSI
    m = MOSI if mosi else 0
    out += [base | m] * half                                # SCK low
    out += [base | m | CS_N] * half                         # CS_n deasserted
    return out, mosi


def boot_wave(h2c, irq_mask, threads, half=1, reset_cycles=5, settle_cycles=5):
    """Reset, WRITE_CSR IRQ_MASK, PUSH (if any H2C words), WRITE_CSR CTRL."""
    w = [IDLE & ~RST_N] * reset_cycles + [IDLE] * settle_cycles
    mosi = 0
    txns = [bytes([CMD_WRITE_CSR, CSR_IRQ_MASK]) + struct.pack("<I", irq_mask & 0xFFFFFFFF)]
    if h2c:
        txns.append(bytes([CMD_PUSH]) + b"".join(struct.pack("<I", x & 0xFFFFFFFF) for x in h2c))
    run = RUN_WORD2 if threads == 2 else RUN_WORD
    txns.append(bytes([CMD_WRITE_CSR, CSR_CTRL]) + struct.pack("<I", run))
    for t in txns:
        cyc, mosi = transaction(t, half, mosi)
        if len(cyc) % 2:
            # even length, so the core's free-running slot phase stands in the
            # same relation to the CTRL write whatever traffic precedes it
            cyc.append(cyc[-1])
        w += cyc
    return np.array(w, dtype=np.uint8)
