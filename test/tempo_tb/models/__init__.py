"""Independent protocol peer models for TEMPO system tests
(docs/spec/VERIFICATION.md section 4): written from the UART/SPI/I2C,
10BASE-T, JTAG, SWD and USB standards, not from TEMPO firmware.
"""

from .eth10 import (
    Eth10FcsError,
    Eth10FramingError,
    Eth10Monitor,
    LinkIntegrityReference,
    NlpDriver,
    build_reference_frame,
)
from .i2c import I2cProtocolError, I2cSlaveModel
from .jtag import JtagChainModel, JtagProtocolError, JtagTap
from .spi import SpiMasterModel, SpiProtocolError, SpiSlaveModel
from .swd import SwDpModel, SwdProtocolError
from .uart import UartDriver, UartFramingError, UartMonitor, UartTimingError
from .usb import UsbLsHostModel, UsbProtocolError

__all__ = [
    "UartMonitor",
    "UartDriver",
    "UartFramingError",
    "UartTimingError",
    "SpiSlaveModel",
    "SpiMasterModel",
    "SpiProtocolError",
    "I2cSlaveModel",
    "I2cProtocolError",
    "Eth10Monitor",
    "Eth10FramingError",
    "Eth10FcsError",
    "NlpDriver",
    "LinkIntegrityReference",
    "build_reference_frame",
    "JtagTap",
    "JtagChainModel",
    "JtagProtocolError",
    "SwDpModel",
    "SwdProtocolError",
    "UsbLsHostModel",
    "UsbProtocolError",
]
