"""Triage aid: cycle-by-cycle serializer unit state, ISS vs RTL, for one co-sim
seed (SEED env; unit via SER_UNIT env, default 1), printed around the first
receive arming. Not part of the regression."""
import os, pathlib, sys
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, ReadOnly
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / "test"))
from tempo_tb import SpiHost, CSR
from tempo_tb.pins import PinBus
from cosim.common import DATA_WORD0, DATA_WORDS, RUN_WORD, RUN_WORD2, ops_from_env, make_program, iss_machine
from cosim import test_cosim as tc

FIELDS = ["run", "t_next", "hold", "act", "pos", "done", "samp", "armed", "rpos", "rval", "clk", "out", "pin"]


def iss_rows(words, h2c, time0, unit, limit=3000):
    m = iss_machine(words, h2c, time0, threads)
    rows = []
    for _ in range(300000):
        s = m.ser[unit]
        if s.running:
            rows.append((m.time, [int(s.running), s.t_next, int(s.tx_hold_valid), int(s.tx_active), s.tx_pos, int(s.tx_done), s.tx_samp,
                                  int(s.rx_armed and s.rx_arm_time < m.time), s.rx_count, int(s.rx_valid), s.clk_level, s.tx_line_level,
                                  (m.pins_q >> s.in_pin) & 1]))
            if len(rows) >= limit:
                break
        m.step_cycle()
        if m.halted(0):
            break
    return rows


@cocotb.test(timeout_time=600, timeout_unit="ms")
async def test_ser_trace(dut):
    seed = int(os.environ.get("SEED", "1")); unit = int(os.environ.get("SER_UNIT", "1"))
    length = int(os.environ.get("COSIM_LEN", "60")); h2c_words = int(os.environ.get("COSIM_H2C", "3")); threads = int(os.environ.get("COSIM_THREADS", "2"))
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
    pins = PinBus(dut); pins.start()
    host = SpiHost(dut)
    time0 = await tc.calibrate_rtl(dut, host)
    src, words, h2c, _ = make_program(seed, length, ops_from_env(), h2c_words, threads)
    await tc.reset(dut)
    await host.write_mem(DATA_WORD0 * 4, [0] * DATA_WORDS)
    await host.load_program(words, 0)
    if h2c:
        await host.push(h2c)
    u = getattr(dut.user_project.u_top.u_ser, f"u_ser{unit}")
    top = dut.user_project.u_top
    rtl = []
    async def mon():
        while True:
            await RisingEdge(dut.clk); await ReadOnly()
            if int(u.running_q.value) and len(rtl) < 3000:
                pins_q = int(top.pins_q.value); in_pin = (int(u.cfg_q.value) >> 5) & 0x1F
                rtl.append((int(top.time_q.value), [int(u.running_q.value), int(u.t_next_q.value), int(u.hold_valid_q.value), int(u.tx_active_q.value),
                            int(u.tx_pos_q.value), int(u.tx_done_q.value), int(u.tx_samp_q.value), int(u.rx_armed_q.value), int(u.rx_pos_q.value),
                            int(u.rx_result_valid_q.value), int(u.clk_lvl_q.value), int(u.out_lvl_q.value), (pins_q >> in_pin) & 1]))
    cocotb.start_soon(mon())
    await host.write_csr(CSR.CTRL, RUN_WORD2 if threads == 2 else RUN_WORD)
    await host.wait_halted(0, timeout_cycles=600000)
    iss = iss_rows(words, h2c, time0, unit)
    dut._log.info(f"seed {seed} unit {unit}: RTL rows={len(rtl)} ISS rows={len(iss)}")
    # Align by TIME and print around the first cycle where the two differ
    # (act/pos/done/samp are clocked-mode fields: compare only the others in
    # timeline mode by masking them when the unit has clk_gen/clk_src clear).
    rtl_by_t = {t: f for t, f in rtl}
    iss_by_t = {t: f for t, f in iss}
    times = sorted(set(rtl_by_t) | set(iss_by_t))
    clocked = bool((int(u.cfg_q.value) >> 17) & 3)
    def key(f):
        return f if clocked else [f[i] for i in (0, 1, 2, 7, 8, 9, 10, 11, 12)]
    first = None
    for t in times:
        a_, b_ = rtl_by_t.get(t), iss_by_t.get(t)
        if a_ is None or b_ is None or key(a_) != key(b_):
            first = t
            break
    dut._log.info(f"first differing cycle: {first}")
    if first is not None:
        dut._log.info("      time | " + " ".join(f"{n:>6s}" for n in FIELDS))
        for t in [x for x in times if first - 12 <= x <= first + 30]:
            fr, fi = rtl_by_t.get(t), iss_by_t.get(t)
            flag = "" if (fr is not None and fi is not None and key(fr) == key(fi)) else "   <-- differs"
            dut._log.info(f"RTL {t:6d} | " + (" ".join(f"{v:6d}" for v in fr) if fr else "  (not running)") + flag)
            dut._log.info(f"ISS {t:6d} | " + (" ".join(f"{v:6d}" for v in fi) if fi else "  (not running)"))
