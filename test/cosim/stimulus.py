"""External pin stimulus for the co-simulation: a per-seed schedule of level
changes on the user inputs ui_in[7:3] (pins 19..23), applied on both sides
at the same TIME, so the watcher, `INT`, `INP` and the receivers see real
external edges and not only the chip's own loopback.

An event (t, pin, level) is applied in the cycle whose TIME is t: the ISS
drives its pad model before stepping that cycle; on the RTL the harness
calls PinBus.set_input in that cycle (PinBus writes ui_in after the cycle's
read-only phase, so the DUT samples the level at the next clock edge).
Through the two synchronizer flops both sides show the level in PINS from
TIME t + 2 (checked by test_stim_probe.py). The schedule starts from level 0
on every pin, the harness baseline.
"""
import random

STIM_PINS = (19, 20, 21, 22, 23)


def make_schedule(seed, horizon, pins=STIM_PINS, min_gap=2, max_gap=60):
    """Sorted (t, pin, level) events with TIME < horizon, deterministic per
    seed: each pin toggles at independent random intervals."""
    rng = random.Random(seed ^ 0x5717)
    ev = []
    for p in pins:
        t = rng.randint(1, max_gap)
        level = 0
        while t < horizon:
            level ^= 1
            ev.append((t, p, level))
            t += rng.randint(min_gap, max_gap)
    ev.sort()
    return ev


def iss_run_schedule(m, schedule, max_cycles):
    """Run the ISS to the halt of every started thread, applying the schedule
    in the cycles whose TIME the events name; returns True when halted."""
    i, n = 0, len(schedule)
    for _ in range(max_cycles):
        if all(th.halted or not th.run for th in m.threads):
            return True
        while i < n and schedule[i][0] <= m.time:
            _, p, v = schedule[i]
            m.set_input(p, v)
            i += 1
        m.step_cycle()
    return all(th.halted or not th.run for th in m.threads)


async def drive_schedule(dut, pins, schedule):
    """RTL side (cocotb): after TIME restarts (the CTRL write's time_rst),
    apply each event in the cycle whose TIME equals its t. Start it just
    before the CTRL write; kill it after the run."""
    i, n = 0, len(schedule)
    last = None
    started = False
    while i < n:
        await pins.wait_cycle()
        t = int(dut.user_project.u_top.time_q.value)
        if not started:
            started = last is not None and t < last
            last = t
            if not started:
                continue
        while i < n and schedule[i][0] <= t:
            _, p, v = schedule[i]
            pins.set_input(p, v)
            i += 1
