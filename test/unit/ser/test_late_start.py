"""SSTART with a t0 that TIME has already reached: a burst, and no LATE. ISA.md 1.5, 4.7
(clarified in v0.1.5, CHANGELOG.md).

  tempo_ser.v  bnd_ev = tl_gate && !bnd_diff[31]       (time_q >= t_next_q, not ==)
  tempo_ser.v  t_next_q advances by one period per bnd_ev (T_k, T_k+1, ...), one per cycle

so with t0 behind TIME the boundaries are processed in consecutive cycles, one bit per cycle,
until T_k is ahead of TIME again; bit k is on the output one cycle after its boundary is
processed. The first boundary is processed in the cycle after the SSTART executes (start_we
sets running_q). The unit reports no flag to the thread (u_flag_we = 0 in tempo_ser_block.v)
and tempo_tio.v's late_r has no serializer term, so the late SSTART does not set LATE.
"""
import cocotb
from cocotb.triggers import ReadOnly, RisingEdge

from ser_util import (
    LC_NRZ,
    Monitor,
    gen_boundaries,
    make_cfg,
    make_period,
    ovr_val_bit_getter,
    period_words,
    scfg,
    setup,
    sout,
    sper,
    sstart,
    sstop,
    wait_cycles,
)

OUT_PIN = 3
NBITS = 8
WORD = 0x55         # LSB first: 1, 0, 1, 0, ... each bit changes the line


async def late_start(dut, period_float, behind):
    """SSTART with t0 = E - behind, E being the cycle the SSTART executes (behind < 0: ahead).
    Returns (E, t0, [(observed time, level)] of the 8 transitions, u_flag_we of the SSTART)."""
    unit = 0
    period_int, period_frac = period_words(period_float)
    await scfg(dut, unit, make_cfg(out_pin=OUT_PIN, tx_en=1, linecode=LC_NRZ, idle=0))
    await sper(dut, unit, make_period(period_int, period_frac))
    await sout(dut, unit, WORD, NBITS - 1)
    await wait_cycles(dut, max(300, behind + 100))   # TIME well past the distance (no wrap)
    await ReadOnly()
    cycle = int(dut.time_q.value)
    mon = Monitor(dut, ovr_val_bit_getter(dut, OUT_PIN)).start()
    await RisingEdge(dut.clk)                        # the SSTART's first (and only) attempt is the
    e = cycle + 1                                    # next cycle
    t0 = e - behind
    _, _, flag_we = await sstart(dut, unit, t0)
    await wait_cycles(dut, 300 if behind < 0 else 150)
    mon.stop()
    events = [(t, v) for t, v in mon.events if t > e]
    await sstop(dut, unit)
    return e, t0, events, flag_we, (period_int, period_frac)


def model(e, t0, period):
    """Observed (time, level) of each bit: processed in max(T_k, previous + 1), first one no
    earlier than the cycle after the SSTART."""
    out = []
    cycle = e + 1
    for k, tk in enumerate(gen_boundaries(t0, period[0], period[1], NBITS)):
        cycle = max(cycle, tk)
        out.append((cycle + 1, 1 - k % 2))
        cycle += 1
    return out


async def check(dut, period_float, behind):
    e, t0, events, flag_we, period = await late_start(dut, period_float, behind)
    assert not flag_we, "SSTART reports no flag"
    assert events == model(e, t0, period), (
        f"period {period_float} behind {behind}: got {events}, model {model(e, t0, period)}")
    return e, events


@cocotb.test()
async def test_sstart_t0_ahead_control(dut):
    await setup(dut)
    e, events = await check(dut, 8.0, -20)
    assert events[0][0] == e + 20 + 1                # bit 0 one cycle after t0


@cocotb.test()
async def test_sstart_t0_equal_to_the_executing_cycle(dut):
    """t0 == E is already reached in E+1: bit 0 at E+2, then the normal 8-cycle spacing."""
    await setup(dut)
    e, events = await check(dut, 8.0, 0)
    assert events[0][0] == e + 2
    assert events[1][0] - events[0][0] == 7          # T_1 = t0 + 8 = E + 8, observed E + 9


@cocotb.test()
async def test_sstart_small_distance_catches_up_after_a_few_cycles(dut):
    await setup(dut)
    e, events = await check(dut, 8.0, 20)
    gaps = [b[0] - a[0] for a, b in zip(events, events[1:])]
    assert gaps[:2] == [1, 1], "boundaries 0..2 are behind TIME: one per cycle"
    assert gaps[-1] == 8, "then the normal period"


@cocotb.test()
async def test_sstart_large_distance_bursts_all_bits_in_consecutive_cycles(dut):
    await setup(dut)
    for period in (8.0, 2.0):
        e, events = await check(dut, period, 1000)
        assert [t for t, _ in events] == [e + 2 + k for k in range(NBITS)]
