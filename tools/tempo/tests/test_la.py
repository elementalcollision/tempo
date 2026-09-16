"""tools/tempo/la.py: record parsing and the host-side decoders, on synthetic
edge records (the same shapes fw/examples/la.s produces; the RTL-level checks
are test/system/test_firmware.py::test_fw_la_*)."""
from tools.tempo import la


def _edges(events, pin, base_pins=0):
    """(t, level) pairs on `pin` -> Records with a plausible snapshot."""
    recs = []
    for t, lvl in events:
        pins = (base_pins & ~(1 << pin)) | (lvl << pin)
        recs.append(la.Record(t=t, rising=bool(lvl), inexact=False, pins=pins))
    return recs


def test_parse_records_flags():
    recs = la.parse_records([100, (1 << 30) | 0x000008, 150, (1 << 31) | 0x000000])
    assert recs[0] == la.Record(t=100, rising=True, inexact=False, pins=8)
    assert recs[1].inexact and not recs[1].rising and recs[1].pins == 0
    assert recs[0].pin(3) == 1


def test_pulse_widths_both_polarities():
    recs = _edges([(10, 1), (25, 0), (100, 1), (101, 0), (300, 1)], pin=0)
    assert la.pulse_widths(recs, level=1) == [(10, 15, False), (100, 1, False)]
    assert la.pulse_widths(recs, level=0) == [(25, 75, False), (101, 199, False)]


def test_decode_uart_from_edges():
    bit = 434
    events = []
    t = 1000
    for byte in (0x55, 0xA3, 0x0F):
        bits = [0] + [(byte >> i) & 1 for i in range(8)] + [1]
        level = 1
        for b in bits:
            if b != level:
                events.append((t, b))
                level = b
            t += bit
        t += 200
    recs = _edges(events, pin=3)
    assert la.decode_uart(recs, bit) == [0x55, 0xA3, 0x0F]


def test_decode_spi_mode0_msb_first():
    sck, cs, mosi = [], [], 1
    t = 500
    frames = [[0x9F, 0x00], [0xA5]]
    for frame in frames:
        cs.append((t, 0)); t += 100
        for byte in frame:
            for i in range(7, -1, -1):
                bit = (byte >> i) & 1
                sck.append(la.Record(t=t, rising=True, inexact=False, pins=bit << mosi))   # sampling edge
                sck.append(la.Record(t=t + 100, rising=False, inexact=False, pins=0))
                t += 200
        cs.append((t, 1)); t += 400
    assert la.decode_spi(sck, _edges(cs, pin=0), mosi_pin=mosi, cpol=0, cpha=0) == frames
