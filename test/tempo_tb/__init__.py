"""tempo_tb: system-test harness package for TEMPO (cocotb 2.0.1 / Icarus).

    pins.py       PinBus            TT pin-space <-> DUT boundary port resolution
    spi_host.py   SpiHost           host SPI master (docs/spec/HOST.md)
    ascii_wave.py render, expect    waveform rendering + golden-file expect tests
    models/       Uart*, Spi*, I2c* independent protocol peer models

See test/README.md for usage.
"""

from . import ascii_wave, models
from .ascii_wave import expect, render
from .pins import PinBus, PinContention
from .spi_host import CSR, HCMD, SpiHost

__all__ = [
    "PinBus",
    "PinContention",
    "SpiHost",
    "CSR",
    "HCMD",
    "ascii_wave",
    "render",
    "expect",
    "models",
]
