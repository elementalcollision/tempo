"""ISA.md section 5's worked example (UART TX, 8N1) run to completion and
decoded back from the pad-output log by a tiny independent UART decoder,
at 115200 baud / 50 MHz clock (period 434 cycles, ~8.68us/bit)."""

import pytest

from tools.tempo import asm, iss

PERIOD = 434  # cycles/bit for ~115200 baud at 50 MHz (ISA.md section 5)


def uart_program(byte_value: int) -> str:
    # Verbatim structure of the ISA.md section 5 example (v0.1.2, with the
    # slli r4,r4,11 fix so bit 10 of r4 lands on pin 10 where OUTT's mask
    # picks it up -- OUTT takes value bits at the SAME positions as mask).
    return f"""
        setp    0x0400               ; line idle high
        li      r1, {byte_value}
        ori     r4, r1, 0x100        ; frame = {{stop=1, data, start=0}}
        slli    r4, r4, 11           ; start bit lands at bit 10 = pin position
        rdtime  r3
        addi    r3, r3, 600          ; idle high for > 1 bit before the first start bit
        li      r5, 10               ; 10 bits
loop:   outt    r4, r3, 0x0400       ; pin 10 <- bit 10 of r4 at TIME == r3
        srli    r4, r4, 1
        add     r3, r3, r2           ; next edge time
        djnz    r5, loop
        waitt   r3, 0                ; wait for the stop bit to complete
        halt    0
    """


def decode_uart_from_pad_log(pin_log, pin, period, start_time_hint=None):
    """A tiny, independent UART bit-decoder: given (time, pin, value)
    transition events for one pin, reconstruct the transmitted byte by
    sampling the reconstructed waveform at bit-center times."""
    events = sorted((t, v) for (t, p, v) in pin_log if p == pin)
    assert events, "no transitions observed on the UART pin"

    def level_at(t):
        level = 1  # idle high
        for et, ev in events:
            if et <= t:
                level = ev
            else:
                break
        return level

    # find the falling edge (start bit) after start_time_hint
    start_idx = None
    for i, (t, v) in enumerate(events):
        if v == 0 and (start_time_hint is None or t >= start_time_hint):
            start_idx = i
            break
    assert start_idx is not None, "no start bit (falling edge) found"
    start_time = events[start_idx][0]

    bits = []
    for k in range(10):  # start + 8 data + stop
        sample_t = start_time + int((k + 0.5) * period)
        bits.append(level_at(sample_t))

    assert bits[0] == 0, "start bit must sample low"
    assert bits[9] == 1, "stop bit must sample high"
    data = 0
    for i in range(8):
        data |= bits[1 + i] << i  # LSB first on the wire
    return data


@pytest.mark.parametrize("byte_value", [0x00, 0xFF, 0x55, 0xAA, 0x3C, 0x81])
def test_uart_tx_example_produces_correct_byte(byte_value):
    m = iss.Machine()
    src = uart_program(byte_value)
    words = asm.assemble("li r2, %d\n" % PERIOD + src)
    m.load_words(words)
    m.threads[0].run = True
    assert m.run_until_halted(20000)
    decoded = decode_uart_from_pad_log(m.pin_log, pin=10, period=PERIOD)
    assert decoded == byte_value


def test_uart_bit_timing_matches_period_exactly():
    m = iss.Machine()
    words = asm.assemble(f"li r2, {PERIOD}\n" + uart_program(0b10110010))
    m.load_words(words)
    m.threads[0].run = True
    assert m.run_until_halted(20000)
    events = sorted(t for (t, p, v) in m.pin_log if p == 10)
    # events[0] is the initial `setp 0x0400` (idle-high setup), not part of
    # the bit-period grid; only the OUTT-driven edges that follow it should
    # land on exact multiples of PERIOD apart (bits with the same value
    # don't produce an edge, so diffs are k*PERIOD).
    events = events[1:]
    diffs = [events[i+1] - events[i] for i in range(len(events) - 1)]
    for d in diffs:
        assert d % PERIOD == 0
