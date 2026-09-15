"""Independent protocol peer models for TEMPO system tests
(docs/spec/VERIFICATION.md section 4): written from the UART/SPI/I2C
standards, not from TEMPO firmware.
"""

from .i2c import I2cProtocolError, I2cSlaveModel
from .spi import SpiMasterModel, SpiProtocolError, SpiSlaveModel
from .uart import UartDriver, UartFramingError, UartMonitor, UartTimingError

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
]
