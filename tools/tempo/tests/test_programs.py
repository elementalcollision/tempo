"""Assembles and runs the smoke programs in tools/tempo/tests/programs/
(distinct from fw/examples/, which belongs to the firmware team)."""

from pathlib import Path

from tools.tempo import asm, iss

PROGRAMS_DIR = Path(__file__).parent / "programs"


def test_uart_tx_bitbang_program():
    words = asm.assemble_file(PROGRAMS_DIR / "uart_tx_bitbang.s")
    m = iss.Machine()
    m.load_words(words)
    m.threads[0].regs[1] = 0xA5   # byte to send
    m.threads[0].regs[2] = 434    # period
    m.threads[0].run = True
    assert m.run_until_halted(20000)
    assert m.haltcode(0) == 0

    # decode the UART byte from the pad log the same way test_uart_example does
    events = sorted((t, v) for (t, p, v) in m.pin_log if p == 10)
    assert events

    def level_at(t):
        level = 1
        for et, ev in events:
            if et <= t:
                level = ev
            else:
                break
        return level

    start_time = next(t for t, v in events if v == 0)
    bits = [level_at(start_time + int((k + 0.5) * 434)) for k in range(10)]
    assert bits[0] == 0 and bits[9] == 1
    data = 0
    for i in range(8):
        data |= bits[1 + i] << i
    assert data == 0xA5


def test_fifo_echo_program():
    words = asm.assemble_file(PROGRAMS_DIR / "fifo_echo.s")
    m = iss.Machine()
    m.load_words(words)
    # H2C holds only 4 entries and nothing has run yet to drain it, so this
    # (data + sentinel) must fit within that depth; test_fifo_echo_handles_
    # fifo_depth_boundary below covers the interleaved, deeper case.
    to_send = [1, 2, 0xDEADBEEF]
    for v in to_send:
        assert m.push(v)
    assert m.push(0xFFFFFFFF)  # sentinel
    m.threads[0].run = True
    assert m.run_until_halted(20000)
    assert m.haltcode(0) == 0
    echoed = []
    while True:
        v = m.pop()
        if v is None:
            break
        echoed.append(v)
    assert echoed == to_send


def test_fifo_echo_handles_fifo_depth_boundary():
    # exercise the blocking PUSH/POP paths by feeding more words than the
    # 4-entry FIFOs can hold at once, interleaving host pop() to drain C2H.
    words = asm.assemble_file(PROGRAMS_DIR / "fifo_echo.s")
    m = iss.Machine()
    m.load_words(words)
    m.threads[0].run = True
    to_send = list(range(10))
    echoed = []
    idx = 0
    for _ in range(50000):
        while idx < len(to_send) and m.push(to_send[idx]):
            idx += 1
        v = m.pop()
        if v is not None:
            echoed.append(v)
        if idx == len(to_send) and m.push(0xFFFFFFFF):
            idx += 1
        m.step_cycle()
        if m.halted(0):
            break
    while True:
        v = m.pop()
        if v is None:
            break
        echoed.append(v)
    assert m.halted(0)
    assert echoed == to_send
