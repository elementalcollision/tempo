"""Independent protocol peer models for TEMPO system tests
(docs/spec/VERIFICATION.md section 4): written from the UART/SPI/I2C,
10BASE-T, JTAG, SWD, USB, PS/2, 1-Wire and CAN standards, not from TEMPO
firmware.
"""

from .can import CanBusModel, CanNode, CanProtocolError
from .eth10 import (
    Eth10FcsError,
    Eth10FramingError,
    Eth10Monitor,
    LinkIntegrityReference,
    NlpDriver,
    build_reference_frame,
)
from .eeprom24 import Eeprom24C02
from .i2c import (
    I2cBus,
    I2cBusView,
    I2cMasterModel,
    I2cProtocolError,
    I2cScriptedSlave,
    I2cSlaveModel,
    I2cStretchTimeout,
    I2cTiming,
    I2cTimingError,
    I2cTimingMonitor,
)
from .jtag import JtagChainModel, JtagProtocolError, JtagTap
from .onewire import (
    Ds18b20Model,
    OneWireBus,
    OneWireProtocolError,
    RomOnlyModel,
    dallas_crc8,
)
from .ps2 import Ps2HostModel, Ps2ProtocolError
from .spi import SpiFrame, SpiMasterModel, SpiMasterPeer, SpiProtocolError, SpiSlaveModel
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
    "SpiMasterPeer",
    "SpiFrame",
    "SpiProtocolError",
    "I2cSlaveModel",
    "I2cProtocolError",
    "I2cTimingError",
    "I2cStretchTimeout",
    "I2cTiming",
    "I2cBus",
    "I2cBusView",
    "I2cTimingMonitor",
    "I2cMasterModel",
    "I2cScriptedSlave",
    "Eeprom24C02",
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
    "Ps2HostModel",
    "Ps2ProtocolError",
    "OneWireBus",
    "Ds18b20Model",
    "RomOnlyModel",
    "OneWireProtocolError",
    "dallas_crc8",
    "CanNode",
    "CanBusModel",
    "CanProtocolError",
]
