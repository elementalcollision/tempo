"""Co-simulation findings 15-22 and 24-26 (VERIFICATION.md section 8): the directed
reproducers and their controls (cosim_findings.py) give the RTL's values on the ISS
started as the co-simulation starts it (the harness's pad baseline, the CTRL write with
run0 + time_rst, align_start(0)). 17 depends on that start (the settled pad
synchronizers); 15, 16 (receive and transmit side), 18-22 and 24-26 do not."""

import pytest

from tools.tempo import asm, iss
from tools.tempo.tests.cosim_findings import CONTROLS, F17_INP_SRC, F21_SRC, REPRODUCERS

RUN_WORD = 1 | (1 << 16)
CSR_CTRL = 0x02


def cosim_boot(src):
    """cosim.common.iss_machine(words, [], 0): loaded and started, not run."""
    m = iss.Machine()
    m.load_words(asm.assemble(src))
    for i in range(19, 24):
        m.set_input(i, 0)
    m.set_input(16, 0)
    m.set_input(17, 1)          # ui[1] = CS_n, idle high
    m.set_input(18, 0)
    m.write_csr(CSR_CTRL, RUN_WORD)
    m.align_start(0)
    return m


def cosim_machine(src):
    """... run to the halt."""
    m = cosim_boot(src)
    assert m.run_until_halted(20_000)
    return m


def cosim_start(src):
    """... thread 0's registers."""
    return cosim_machine(src).regs(0)


@pytest.mark.parametrize("name,src,checks", [pytest.param(*c, id=c[0]) for c in REPRODUCERS + CONTROLS])
def test_cosim_finding_reproducers(name, src, checks):
    regs = cosim_start(src)
    assert {r: regs[r] for r, _ in checks} == dict(checks)


def test_align_start_settles_the_pad_synchronizers():
    """17: align_start loads both synchronizer stages, PINS and pins_prev from the pads
    as they stand (bits [15:8] of PINS are POUT, bit 9 the IRQ line is not in it)."""
    m = iss.Machine()
    for i in (16, 18, 19, 20, 21, 22, 23, 3):
        m.set_input(i, 0)
    m.pout = 0x1400
    m.align_start(5)
    assert m._sync0 == m._sync1 == 0x02_00_F7
    assert m._pins_tick == m._pins_prev == m.pins_q == 0x02_14_F7
    assert m.time == 5 and m.slot_phase == 1


def test_bare_machine_keeps_the_cold_synchronizer():
    """align_start settles the synchronizers; a Machine run without it (the standalone
    ISS, the unit tests) starts them at 0, as straight out of reset."""
    m = iss.Machine()
    m.load_words(asm.assemble(F17_INP_SRC))
    m.threads[0].run = True
    assert m.run_until_halted(1000)
    assert m.regs(0)[1] == 0 and m.regs(0)[2] == 0xFF


def test_f15_pop_time_is_per_unit_and_per_cycle():
    """15: a pop marks only its own unit, and only for its own cycle."""
    m = iss.Machine()
    s0, s1 = m.ser
    for s in (s0, s1):
        s.rx_armed, s.rx_nbits, s.rx_count = True, 1, 0
    s0.rx_pop_time = m.time
    m._ser_rx_push_bit(s0, 1)
    m._ser_rx_push_bit(s1, 1)
    assert (s0.rx_valid, s0.rx_overrun) == (False, True)
    assert (s1.rx_valid, s1.rx_overrun, s1.rx_data) == (True, False, 1)
    m.time += 1
    m._ser_rx_push_bit(s0, 1)
    assert (s0.rx_valid, s0.rx_data) == (True, 1)


def test_f16_register_kept_across_words():
    """16: a word completing resets only the bit position; the register keeps its bits
    until the next arming SIN, so bits no bit of the next word reaches stay."""
    m = iss.Machine()
    s = m.ser[0]
    s.rx_armed, s.rx_nbits, s.msb_first = True, 4, False
    for b in (1, 1, 1, 1):
        m._ser_rx_push_bit(s, b)
    assert (s.rx_data, s.rx_shift, s.rx_count) == (0xF, 0xF, 0)
    s.rx_valid = False
    m._ser_rx_push_bit(s, 0)             # index 0 LSB first
    s.msb_first = True
    m._ser_rx_push_bit(s, 0)             # index 4-1-1 = 2 MSB first
    m._ser_rx_push_bit(s, 0)             # index 1
    m._ser_rx_push_bit(s, 0)             # index 0 again: index 3 is never written
    assert (s.rx_valid, s.rx_data) == (True, 0x8)


def test_f16_tx_word_indexed_live():
    """16, transmit side: the timeline word stays unshifted in the word register; a boundary
    sends position tx_pos as bit msb_first ? nbits-1-pos : pos with the msb_first of its own
    boundary (the first bit through load_idx, at the load)."""
    m = iss.Machine()
    s = m.ser[0]
    s.tx_hold, s.tx_hold_nbits, s.tx_hold_valid = 0xB2E1, 16, True
    bits = []
    for k in range(16):
        s.msb_first = k >= 5                 # B[0..4], then B[10..0]: B[0..4] twice, B[11..15] never
        m._ser_boundary_tx(s)
        bits.append(s.tx_line_level)         # NRZ
    assert (s.tx_data, s.tx_active, s.tx_pos) == (0xB2E1, False, 15)
    assert sum(b << k for k, b in enumerate(bits)) == 0x8741


def test_f21_rx_only_master_clock_from_the_registered_arm():
    """21: the registers agree before the fix, the clock pin does not. A receive-only master's
    clock (pin 13) starts at the first boundary after the arm is registered: TIME 22 on the
    netlist, whether the SIN's arm lands on a boundary (F21) or not (one NOP more)."""
    for src in (F21_SRC, dict((n, c) for n, c, _ in CONTROLS)["F21_1_NOP"]):
        m = cosim_machine(src)
        assert [e for e in m.pin_log if e[1] == 13][:3] == [(22, 13, 1), (24, 13, 0), (26, 13, 1)]


def test_f24_power_on_configuration_is_scfg_0():
    """24: at power-on each unit holds the configuration an SCFG of 0 writes, the RTL's cfg_q
    reset (tempo_ser.v:325): LSB first, NRZ, internal timeline, no pin claimed."""
    m = iss.Machine()
    for s in m.ser:
        s.pend_cfg = 0
        m._ser_apply_pending(s)
    assert m.ser == [iss.SerState(0), iss.SerState(1)]
    assert not any(s.msb_first for s in iss.Machine().ser)


def test_f26_unit_ops_without_rd():
    """26 (b): the unit ops that write their unit's read data to a non-zero rd field without a
    destination of their own: every TIO, SER, CRC and SYS mnemonic but the twelve with one
    (tempo_core.v:381-383, 397); the CRC four write the value before the op, the rest 0."""
    assert iss.UNIT_OPS_WITHOUT_RD == {
        "OUTP", "OUTPB", "OUTT", "OUTTB", "SETP", "SETPT", "CLRP", "CLRPT", "PINCFG", "WAITT", "WATCH",
        "SCFG", "SPER", "SSTART", "SOUT", "SSTOP", "CRCCFG", "CRCINIT", "CRCPOLY", "CRCFEED",
        "PUSH", "PUSHNB", "SIGSET", "SIGCLR", "WAITSIG", "WAITSIGC", "IRQ"}


def test_f26_rd_written_when_the_op_completes():
    """26 (b): a blocked op writes rd only in the slot it completes, so a WAITT whose rd is its
    own rs keeps reading the old rs until then (F26_RD's last WAITT, stepped cycle by cycle)."""
    m = cosim_boot("""
        rdtime r7
        .word 0xf3f00014    ; waitt r7, 20, rd = r7
        halt 0
""")
    seen = []                            # (TIME after the cycle, r7)
    while not m.halted(0):
        m.step_cycle()
        seen.append((m.time, m.regs(0)[7]))
    vals = [v for _, v in seen]
    t = vals[1]                          # RDTIME's value, written in the first cycle
    k = vals.index(0, 1)
    assert t != 0 and set(vals[1:k]) == {t} and not any(vals[k:])
    assert seen[k][0] - 1 == t + 20      # written in the cycle TIME reaches the old r7 + 20


# 15, after a host restart of TIME: SER0 as an external-clock slave (clock ui[3] = pin 19, data
# ui[4] = pin 20, cpol 0, cpha 0), 1-bit words
F15_TIME_RST_SRC = """
        li r1, 0x34E80      ; rx_en | clk_src | clk_pin 19 | in_pin 20
        scfg 0, r1
        sstart 0, r0
        sin r1, 0, 1        ; word 1, popped at TIME 23
        sin r2, 0, 1        ; word 2, completing at TIME 23 again after the time_rst
        sstat r3, 0
        rdtime r4
        halt 0
"""


def _restart(m, pulse):
    """Run to the end of the cycle at TIME `pulse`, then the host's CTRL write run0 | time_rst:
    the RTL's pulse is in that cycle, and the next one is at TIME 0."""
    while m.time <= pulse:
        m.step_cycle()
    split = len(m.pin_log)
    m.write_csr(CSR_CTRL, RUN_WORD)
    assert m.time == 0
    return split


@pytest.mark.parametrize("pulse,r4", [(99, 0x1D), (100, 0x1C)])
def test_time_rst_clears_the_registration_stamps(pulse, r4):
    """15: the pop is registered for its own cycle only, and a time_rst restarts TIME, so a
    pop (or an arm, or a SOUT) of a cycle before it must not match a later cycle with the same
    TIME. Word 1 is sampled at 22 and popped at 23; the host restarts TIME and word 2 completes
    at the new TIME 23: the RTL keeps it (the SIN returns, SSTAT 0x10010, no overrun), after an
    odd and after an even pulse alike. The ISS before the reset of the stamps dropped it as if
    popped, and never halted. The RDTIME after it reads 0x1d after an odd pulse and 0x1c after
    an even one (the generic netlist, pulses at 99 and 100; the RTL under Icarus, 487 and 488):
    the thread slots keep alternating across the restart (the ISS read 0x1d at both before
    write_csr kept them alternating)."""
    m = iss.Machine()
    m.load_words(asm.assemble(F15_TIME_RST_SRC))
    m.set_input(19, 0)
    m.set_input(20, 1)
    m.write_csr(CSR_CTRL, RUN_WORD)
    m.align_start(0)

    def run_to(t):
        while m.time < t:
            m.step_cycle()

    run_to(20)
    m.set_input(19, 1)
    run_to(30)
    m.set_input(19, 0)
    run_to(pulse)
    assert (m.regs(0)[1], m.ser[0].rx_pop_time) == (1, 23)
    _restart(m, pulse)
    assert [(s.tx_hold_time, s.rx_arm_time, s.rx_pop_time) for s in m.ser] == [(-1, -1, -1)] * 2
    run_to(21)
    m.set_input(19, 1)
    assert m.run_until_halted(3000)
    assert (m.regs(0)[2], m.regs(0)[3], m.regs(0)[4]) == (1, 0x10010, r4)


# the thread-slot phase across a host restart of TIME
TIME_RST_PHASE_SRC = """
        waitt r0, 900       ; reached only after the restart
        rdtime r1
        rdtime r2
        halt 0
"""


@pytest.mark.parametrize("pulse,r1", [(99, 0x387), (100, 0x386)])
def test_time_rst_keeps_the_thread_slot_alternation(pulse, r1):
    """The RTL issues the threads in turn every cycle whatever TIME (tempo_core.v:109-112), and
    a time_rst restarts only TIME (tempo_tio.v:103), so the TIME parity thread 0 issues on after
    the restart follows the pulse's: RDTIME after WAITT 900 reads 0x387 / 0x389 after an odd
    pulse and 0x386 / 0x388 after an even one (the generic netlist, pulses at 99 and 100; the RTL
    under Icarus, 487 and 488). write_csr carries the alternation over in slot_phase; before
    that, the ISS read 0x387 / 0x389 at both."""
    m = cosim_boot(TIME_RST_PHASE_SRC)
    _restart(m, pulse)
    assert m.slot_phase == (pulse + 1) & 1
    assert m.run_until_halted(3000)
    assert m.regs(0)[1:3] == [r1, r1 + 2]


# a timed output queued in the cycle of a host restart of TIME, its target (39) already passed
TIME_RST_TOQ_SRC = """
        li r1, 255
        pincfg r1           ; uio[7:0] outputs
        li r2, 39
        waitt r0, 96
        setpt r2, 1         ; POUT bit 0 at TIME 39: late, queued at TIME 99
        waitt r0, 60
        inp r3
        andi r3, r3, 1
        rdtime r4
        halt 0
"""


def test_time_rst_clears_the_timed_output_stamps():
    """15, the timed-output queue: the RTL keeps no enqueue record, a queued entry fires once TIME
    reaches its target (tempo_tio.v:241), and a time_rst leaves the queue alone. An entry queued
    late in the pulse cycle fires when the restarted TIME reaches 39: POUT bit 0 at the pad at
    TIME 40 (the generic netlist, pulse at 99). The ISS held it until TIME passed the entry's
    enqueue TIME, 99, before write_csr cleared that stamp too."""
    m = cosim_boot(TIME_RST_TOQ_SRC)
    while not m.threads[0].toq:
        m.step_cycle()
    assert m.time == 100
    split = _restart(m, 99)
    assert m.threads[0].toq == [(39, 0xFFFF, 1, -1)]
    assert m.run_until_halted(3000)
    assert [e for e in m.pin_log[split:] if e[1] == 0] == [(40, 0, 1)]
    assert (m.regs(0)[3], m.regs(0)[4]) == (1, 0x43)
