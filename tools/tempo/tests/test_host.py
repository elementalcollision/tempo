"""host.py: SPI byte-sequence builders/parsers for every HOST.md section 1
command, validated against the ISS acting as the SPI-transaction responder
(a minimal stand-in for tempo_host.v's parser, used here purely to
synthesize MISO bytes so host.py's parsing can be checked end-to-end)."""

import pytest

from tools.tempo import host, iss


def spi_xfer(m: iss.Machine, mosi: bytes) -> bytes:
    """Minimal transaction responder: interprets `mosi` the way
    tempo_host.v's byte-level parser would, driving the ISS directly, and
    returns the MISO bytes host.py expects to parse."""
    miso = bytearray(len(mosi))
    cmd = mosi[0]
    if cmd == host.CMD.ID:
        miso[1:5] = host.ID_BYTES
    elif cmd == host.CMD.WRITE_MEM:
        addr = mosi[1] | (mosi[2] << 8)
        i, a = 3, addr
        while i + 4 <= len(mosi):
            m.write_word(a, int.from_bytes(mosi[i:i+4], "little"))
            i += 4
            a += 4
    elif cmd == host.CMD.READ_MEM:
        addr = mosi[1] | (mosi[2] << 8)
        n = (len(mosi) - 4) // 4
        off, a = 4, addr
        for _ in range(n):
            miso[off:off+4] = m.read_word(a).to_bytes(4, "little")
            off += 4
            a += 4
    elif cmd == host.CMD.WRITE_CSR:
        m.write_csr(mosi[1], int.from_bytes(mosi[2:6], "little"))
    elif cmd == host.CMD.READ_CSR:
        miso[3:7] = m.read_csr(mosi[1]).to_bytes(4, "little")
    elif cmd == host.CMD.PUSH:
        i = 1
        while i + 4 <= len(mosi):
            m.push(int.from_bytes(mosi[i:i+4], "little"))
            i += 4
    elif cmd == host.CMD.POP:
        level = min(len(m.c2h), 4)
        miso[2] = level
        off = 3
        for _ in range(level):
            miso[off:off+4] = m.pop().to_bytes(4, "little")
            off += 4
    elif cmd == host.CMD.STATUS:
        miso[1:5] = m.read_csr(0x03).to_bytes(4, "little")
    return bytes(miso)


@pytest.fixture
def hp():
    return host.HostProtocol()


@pytest.fixture
def m():
    return iss.Machine()


def test_id(hp, m):
    assert hp.is_valid_id(spi_xfer(m, hp.build_id()))


def test_write_read_csr_round_trip(hp, m):
    spi_xfer(m, hp.build_write_csr(host.CSR.SCRATCH, 0xDEADBEEF))
    v = hp.parse_read_csr(spi_xfer(m, hp.build_read_csr(host.CSR.SCRATCH)))
    assert v == 0xDEADBEEF


def test_write_read_mem_round_trip(hp, m):
    spi_xfer(m, hp.build_write_mem(0, [1, 2, 3, 4]))
    words = hp.parse_read_mem(spi_xfer(m, hp.build_read_mem(0, 4)), 4)
    assert words == [1, 2, 3, 4]


def test_write_mem_nonzero_address(hp, m):
    spi_xfer(m, hp.build_write_mem(40, [0xAABBCCDD]))
    assert m.read_word(40) == 0xAABBCCDD


def test_push_host_to_h2c(hp, m):
    spi_xfer(m, hp.build_push([10, 20, 30]))
    assert m.h2c == [10, 20, 30]


def test_pop_c2h_to_host(hp, m):
    m.c2h.extend([100, 200])
    level, words = hp.parse_pop(spi_xfer(m, hp.build_pop()))
    assert level == 2
    assert words == [100, 200]


def test_pop_sequence_layout_matches_coordinator_clarification(hp, m):
    # MOSI: 06 00 00 [4 bytes per word]... (cmd, 1 dummy, 1 dummy-for-level,
    # then dummy bytes for up to max_words words).
    mosi = hp.build_pop(max_words=4)
    assert mosi[0] == host.CMD.POP
    assert len(mosi) == 1 + 2 + 4 * 4
    assert mosi[1:] == bytes(len(mosi) - 1)


def test_pop_empty_fifo(hp, m):
    level, words = hp.parse_pop(spi_xfer(m, hp.build_pop()))
    assert level == 0 and words == []


def test_status(hp, m):
    m.host_flags = 0b101
    m.write_csr(0x0C, 0xFF)
    val = hp.parse_status(spi_xfer(m, hp.build_status()))
    assert (val >> 16) & 0xFF == 0b101


def test_nop_builder():
    hp = host.HostProtocol()
    assert hp.build_nop(3) == bytes([0, 0, 0])
