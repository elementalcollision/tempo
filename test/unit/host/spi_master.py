"""Reusable cocotb SPI master driver for the TEMPO host SPI slave.

Mode 0 (CPOL=0, CPHA=0), MSB first, CS_n active low, per docs/spec/HOST.md
and ARCH.md section 10: the slave samples MOSI on the rising SCK edge and
updates MISO on the falling edge. Timing is expressed in core-clock cycles
(via ClockCycles on the DUT's `clk`) so the same driver can exercise the
slave at different SCK/clk ratios.
"""

from cocotb.triggers import ClockCycles


class SpiMaster:
    """Bit-banged SPI mode-0 master.

    Args:
        sck, cs_n, mosi, miso: cocotb handles for the DUT's SPI pins.
        clk: the DUT's core clock signal (used only for ClockCycles timing).
        sck_period_cycles: full SCK period, in core clock cycles. Must be
            even and >= 2. HOST.md requires SCK <= clk/6, i.e. a period of
            at least 6 core clock cycles.
    """

    def __init__(self, sck, cs_n, mosi, miso, clk, sck_period_cycles=6):
        if sck_period_cycles < 2 or sck_period_cycles % 2 != 0:
            raise ValueError("sck_period_cycles must be even and >= 2")

        self.sck = sck
        self.cs_n = cs_n
        self.mosi = mosi
        self.miso = miso
        self.clk = clk
        self.half = sck_period_cycles // 2

        self.sck.value = 0
        self.cs_n.value = 1
        self.mosi.value = 0

    async def _half_period(self):
        await ClockCycles(self.clk, self.half)

    async def _clock_bit(self, bit_out):
        # set mosi, half period, [sample miso just before the rising edge],
        # sck high (slave samples mosi), half period, sck low (slave updates
        # miso for the next bit).
        self.mosi.value = bit_out
        await self._half_period()
        bit_in = int(self.miso.value)
        self.sck.value = 1
        await self._half_period()
        self.sck.value = 0
        return bit_in

    async def _clock_byte(self, byte_out):
        byte_in = 0
        for i in range(8):
            bit_out = (byte_out >> (7 - i)) & 1
            bit_in = await self._clock_bit(bit_out)
            byte_in = (byte_in << 1) | bit_in
        return byte_in

    async def transfer(self, bytes_out):
        """Drive one CS_n-low transaction.

        Args:
            bytes_out: bytes/bytearray/iterable of ints, the bytes to send
                (MOSI) for this transaction, command byte first.

        Returns:
            bytes of the same length, sampled on MISO.
        """
        self.cs_n.value = 0
        result = bytearray()
        for b in bytes_out:
            result.append(await self._clock_byte(b))
        await self._half_period()
        self.cs_n.value = 1
        await self._half_period()
        return bytes(result)
