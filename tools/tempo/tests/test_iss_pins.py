"""Pins, TIME, timed-output FIFO exactness, LATE, INT, WAITT, and the
watcher (edge/level/timeout/overrun)."""

import random

import pytest

from tools.tempo import asm, iss


def test_outp_immediate_and_inp_readback():
    m = iss.Machine()
    m.load_words(asm.assemble("li r1, 0x1234\noutp r1, 0xFFFF\ninp r2\nhalt 0\n"))
    m.threads[0].run = True
    assert m.run_until_halted(1000)
    # bits 8,9 of any mask are ignored (host-owned pins) -- ISA.md 4.4
    assert m.pout == (0x1234 & ~0x300)


def test_outpb_broadcasts_bit0():
    m = iss.Machine()
    m.load_words(asm.assemble("li r1, 1\noutpb r1, 0b1111\nhalt 0\n"))
    m.threads[0].run = True
    assert m.run_until_halted(1000)
    assert m.pout == 0b1111


@pytest.mark.parametrize("t_offset,period_int", [(40, 640), (20, 640), (100, int(6.5 * 256))])
def test_timed_output_exactness(t_offset, period_int):
    m = iss.Machine()
    src = f"""
        rdtime  r3
        addi    r3, r3, {t_offset}
        li      r4, 0xABCD
        outt    r4, r3, 0xFFFF
loop:   b       loop
    """
    m.load_words(asm.assemble(src))
    m.threads[0].run = True
    m.run(t_offset + 2000)
    target_time = m.regs(0)[3]
    changes = [t for (t, pin, val) in m.pin_log]
    # the pad shows a timed output one cycle after TIME == t: POUT is a
    # register updated at the edge that ends cycle t (as in the RTL)
    assert target_time + 1 in changes
    assert m.pout & 0xFCFF == (0xABCD & 0xFCFF)


def test_late_flag_set_when_target_already_passed():
    m = iss.Machine()
    m.load_words(asm.assemble("""
        rdtime r3
        li     r4, 0xFF
        outt   r4, r3, 0xFF00   ; target == arming time -> already due
        halt   0
    """))
    m.threads[0].run = True
    assert m.run_until_halted(1000)
    assert m.threads[0].late is True


def test_late_flag_not_set_for_future_target():
    m = iss.Machine()
    m.load_words(asm.assemble("""
        rdtime r3
        addi   r3, r3, 1000
        li     r4, 0xFF
        outt   r4, r3, 0xFF00
        halt   0
    """))
    m.threads[0].run = True
    assert m.run_until_halted(1000)
    assert m.threads[0].late is False


def test_timed_output_fifo_order_preserved():
    # Two OUTT entries queued out of chronological order must still fire in
    # FIFO order (an earlier-queued-but-later entry blocks behind head).
    # Uses two disjoint uo_out-range masks (bit 10 and bit 15) since those
    # pins are always driven (no DIR/OD gating needed, unlike uio 0-7).
    m = iss.Machine()
    src = """
        rdtime r3
        addi   r5, r3, 200
        addi   r6, r3, 100      ; earlier target, queued SECOND
        li     r4, 0xFFFF
        outt   r4, r5, 0x0400   ; queued first (bit 10): fires at r5 (200)
        li     r7, 0xFFFF
        outt   r7, r6, 0x8000   ; queued second (bit 15): fires at r6 (100), but FIFO order means it waits behind head
        halt   0
    """
    m.load_words(asm.assemble(src))
    m.threads[0].run = True
    m.run(1000)  # HALT retires long before TIME reaches the ~100-200 cycle
                 # targets, so keep stepping well past it rather than
                 # stopping at run_until_halted's first HALT.
    assert m.halted(0)
    times_bit10 = [t for (t, pin, val) in m.pin_log if pin == 10]
    times_bit15 = [t for (t, pin, val) in m.pin_log if pin == 15]
    assert times_bit10 and times_bit15
    # the first-queued entry (bit 10, target 200) must fire at/before the
    # second-queued one (bit 15, target 100 -- but stuck behind head)
    assert min(times_bit10) <= min(times_bit15)


def test_timed_output_fifo_blocks_when_full():
    m = iss.Machine()
    src = """
        rdtime r3
        addi   r3, r3, 500
        li     r4, 1
        outt   r4, r3, 0x0001
        outt   r4, r3, 0x0002
        outt   r4, r3, 0x0004   ; TOQ_DEPTH=2 -> this blocks until a slot frees
        halt   0
    """
    m.load_words(asm.assemble(src))
    m.threads[0].run = True
    assert m.run_until_halted(5000)
    assert m.halted(0)


def test_waitt_blocks_until_time():
    m = iss.Machine()
    m.load_words(asm.assemble("rdtime r1\naddi r1,r1,30\nwaitt r1,0\nrdtime r2\nhalt 0\n"))
    m.threads[0].run = True
    assert m.run_until_halted(1000)
    assert m.regs(0)[2] >= m.regs(0)[1]


def test_int_captures_pins_at_target_time():
    m = iss.Machine()
    m.load_words(asm.assemble("""
        rdtime r2
        addi   r2, r2, 30
        int    r1, r2
        halt   0
    """))
    m.set_input(16, 1)
    m.threads[0].run = True
    assert m.run_until_halted(1000)
    assert (m.regs(0)[1] >> 16) & 1 == 1


def test_int_late_when_target_in_past():
    m = iss.Machine()
    m.load_words(asm.assemble("rdtime r2\nint r1, r2\nhalt 0\n"))
    m.threads[0].run = True
    assert m.run_until_halted(1000)
    assert m.threads[0].late is True


def test_watcher_rising_edge_detected():
    m = iss.Machine()
    m.load_words(asm.assemble("""
        watch  0, 2          ; pin0, rising edge
        rdtime r2
        addi   r2, r2, 2000
        waite  r1, r2
        halt   0
    """))
    m.set_input(0, 0)
    m.threads[0].run = True
    for _ in range(20):
        m.step_cycle()
    m.set_input(0, 1)  # rising edge after watcher armed
    assert m.run_until_halted(3000)
    assert m.threads[0].to_flag == 0  # event, not timeout
    assert m.regs(0)[1] > 0


def test_watcher_level_high_timeout():
    m = iss.Machine()
    m.load_words(asm.assemble("""
        watch  0, 1           ; pin0, level high
        rdtime r2
        addi   r2, r2, 100
        waite  r1, r2
        halt   0
    """))
    m.set_input(0, 0)  # never goes high
    m.threads[0].run = True
    assert m.run_until_halted(2000)
    assert m.threads[0].to_flag == 1


def test_watcher_overrun_on_repeated_edges_before_waite():
    m = iss.Machine()
    s = None
    m.load_words(asm.assemble("watch 0, 2\nhalt 0\n"))
    m.set_input(0, 0)
    m.threads[0].run = True
    m.run(20)  # let WATCH execute and arm
    th = m.threads[0]
    for _ in range(3):
        m.set_input(0, 1)
        for _ in range(4):
            m.step_cycle()
        m.set_input(0, 0)
        for _ in range(4):
            m.step_cycle()
    assert th.w_pending is True
    assert th.w_overrun is True  # a 2nd+ edge arrived before WAITE consumed it


def test_watcher_level_condition_does_not_overrun():
    m = iss.Machine()
    m.load_words(asm.assemble("watch 0, 1\nhalt 0\n"))
    m.set_input(0, 1)
    m.threads[0].run = True
    m.run(50)
    th = m.threads[0]
    assert th.w_pending is True
    assert th.w_overrun is False  # level conditions re-trigger harmlessly


def test_waitp_one_shot_arm_and_disable():
    m = iss.Machine()
    m.load_words(asm.assemble("""
        waitp  r1, r0, 0, 2   ; pin0 rising edge, no timeout (rs=r0)
        halt   0
    """))
    m.set_input(0, 0)
    m.threads[0].run = True
    m.run(10)
    m.set_input(0, 1)
    assert m.run_until_halted(2000)
    assert m.threads[0].w_en is False  # disabled itself on completion


# ---- cycle-level rules of the watcher (tempo_tio.v; ISA.md 4.6) -------------
# With one thread running, consecutive instructions execute two cycles apart.

def test_watch_level_event_is_stamped_the_cycle_after_watch():
    # pin 20 (ui_in[4]) is held low, so "level low" holds every cycle. The
    # configuration is installed at the end of the WATCH cycle, so the first
    # cycle it is evaluated in, the event's time, is the next one; the WAITE
    # consuming the event drops the event of its own cycle, and the level
    # re-triggers the watcher the cycle after that.
    m = iss.Machine()
    m.load_words(asm.assemble("rdtime r2\nwatch 20, 0\nwaite r1, r0\nwaite r3, r0\nhalt 0\n"))
    m.set_input(20, 0)
    m.threads[0].run = True
    assert m.run_until_halted(1000)
    r = m.regs(0)
    assert r[1] == r[2] + 3        # RDTIME at t, WATCH at t+2, event at t+3
    assert r[3] == r[2] + 5        # first WAITE at t+4 consumes; t+4 dropped; t+5 latched


def test_waitp_arms_next_cycle_and_disables_on_completion():
    m = iss.Machine()
    m.load_words(asm.assemble("rdtime r2\nwaitp r1, r0, 20\nrdstat r3\nhalt 0\n"))
    m.set_input(20, 0)
    m.threads[0].run = True
    assert m.run_until_halted(1000)
    r = m.regs(0)
    assert r[1] == r[2] + 3        # arm at t+2, event at t+3, completion at t+4
    assert m.threads[0].w_en is False
    assert (r[3] >> 3) & 1 == 0    # nothing pending after the one-shot


def test_watch_edge_in_the_consume_cycle_is_overrun_not_a_new_event():
    # A second rising edge landing in the very cycle a WAITE consumes the first
    # is not latched as a new event (the WAITE's clear has priority); with
    # the first still pending in that cycle it counts as an overrun instead.
    m = iss.Machine()
    m.load_words(asm.assemble("""
        watch  0, 2
        waite  r1, r0
        rdstat r2
        rdtime r3
        addi   r3, r3, 20
        waite  r4, r3
        halt   0
    """))
    m.set_input(0, 0)
    m.threads[0].run = True
    for _ in range(20):
        m.step_cycle()             # WATCH done, WAITE spinning
    # thread 0 executes in the cycles where (TIME + slot_phase) is odd; the
    # consume cycle x needs the first edge registered before it (PINS edge at
    # x-2, seen by the attempt at x) and the second PINS edge at x itself. A
    # set_input reaches PINS two cycles later.
    x = m.time + 6 if (m.time + 6 + m.slot_phase) & 1 else m.time + 7
    plan = {x - 5: 0, x - 4: 1, x - 3: 0, x - 2: 1}
    while m.time <= x + 1:
        if m.time in plan:
            m.set_input(0, plan[m.time])
        m.step_cycle()
    th = m.threads[0]
    assert th.w_pending is False and th.w_overrun is True
    assert m.run_until_halted(1000)
    r = m.regs(0)
    assert r[1] == x - 2                       # the first edge's time
    assert (r[2] >> 3) & 1 == 0 and (r[2] >> 4) & 1 == 1
    assert th.to_flag == 1                     # the second WAITE only times out: the coincident edge was lost
