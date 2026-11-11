## Findings

What the matrix says, mutant by mutant where it matters. "Formal only" means
every simulation suite passed with the bug in place.

* **Formal-only kills.** `core_to_on_all` (TO written by non-unit ops when a
  unit asserts its flag write) is unreachable with the real units, which only
  assert `u_flag_we` during a unit op; the ISA checks drive the unit inputs
  freely and see it. `core_r0_written` (writes to r0 not dropped) is invisible
  architecturally because the read paths mask r0 to 0; the trace-level check
  flags the write itself. Both are latent contract violations rather than
  reachable bugs, which is exactly what a module-level environment is for.
* **Relative-timing blind spot.** `tio_reached_late` (every timed write fires
  one cycle late) passed all 11 firmware tests: they check gaps, widths and the
  *constancy* of placement, and a uniform delay preserves all three. The
  system test's golden UART waveform and the tio unit tests caught it; the
  trigger test now also asserts the absolute pad-to-pad constant (2 cycles).
* **Three genuine test gaps, now closed.** `tio_overrun_on_level` (a level
  condition setting `overrun`), `tio_int_stale` (INT sampling the previous
  cycle's pins) and `host_ctrl_swap` (CTRL reading back its run bits swapped)
  survived every suite; `test_watch_level_never_sets_overrun`,
  `test_int_capture_not_stale` (`test/unit/tio`) and
  `test_ctrl_readback_bit_positions` (`test/unit/host`) were added and kill
  them. The matrix above shows the state after these additions; before them
  the "any suite" rate was 88%.
* **A survivor that was dismissed, not tested; now closed (2026-11-11).**
  `top_rst_unsynced` bypasses the reset synchronizer in the Tiny Tapeout
  wrapper (`rst = ~rst_n` instead of `rst_sync[1] | ~rst_n`). Until
  2026-11-11 this page called it an accepted survivor that RTL simulation
  cannot see, "a timing property (reset recovery) covered by STA and the
  gate-level flow". That was wrong and had never been run: the internal
  reset releasing with `rst_n` instead of two rising clock edges later is a
  cycle-exact functional difference, visible to any test that releases
  `rst_n` and looks at the internal reset on the next two edges. (Reset
  recovery timing is a separate property that STA does check; it is not what
  distinguishes the mutant.) `test/unit/top/test_top_reset.py` now asserts
  that `rst` stays high through two clock edges after `rst_n` rises, falling
  only after the second, and that `rst_n` low raises `rst` with no clock
  edge; it kills the mutant (`unit`: 1 of 2 tests fail), and the "any suite"
  rate is 45 of 45. The system, firmware, protocols and co-simulation suites
  still survive it, as they always did: the reset is held for many cycles
  before they start. The `top` unit test reads the wrapper's internal `rst`
  net, so it runs on RTL only, not on the gate-level netlist.
* **A spec gap in the arbiter proof.** `arb_steal_early` (host steals after 1
  cycle instead of 16) satisfied the arbiter properties, which only bounded
  the host's wait from above; `arb_rvalid_on_write` (read-valid pulsing on
  writes) is ignored by the host and was also unconstrained. Both contracts
  are now asserted in `formal/arb/arb_props.v` and the proof still closes.
* **Masked by program order.** `serblk_unit1_lost` (every SER op also hits
  unit 0) survives the firmware tests only because `uart_echo.s`'s thread 0
  configures unit 0 after thread 1's writes land; the serializer unit tests
  kill it.
* **Peer-model tolerance.** `ser_frac_dropped` (434.03 -> 434 cycles per bit)
  is a 0.007% baud error, inside any UART's tolerance and the peer model's
  ±3%; only the serializer unit tests, which check the fractional accumulator
  exactly, see it. That is the right outcome: the models test protocol
  conformance, the unit tests test the contract. (Since 2026-10-19 the
  `protocols` suite kills it too: `test_fw_eth`'s clock recovery trims the
  fractional period, 0x4FF/0x500/0x501, and loses frames without it.)
* **Co-simulation coverage.** Six random programs of 60 instructions catch
  half of the core mutants; `core_sra_as_srl` (needs a negative operand),
  `core_lb_lane_swap` (needs a byte load from lane 1) and `core_halt_no_code`
  (programs halt with 0) are the misses, and point at what the generator
  should bias towards.
* **Equivalent mutant.** `fifo_tail_nowrap` drops the tail-pointer wrap; for
  the instantiated depth of 4 the 2-bit pointer wraps by itself, and Yosys
  proves the module equivalent. Not a gap.

## The protocols suite (2026-10-19)

The `firmware` column is `test_firmware` alone (11 tests). The `protocols`
column runs the twelve protocol modules against their peer models, shortest
first under Icarus, and stops at the first module that fails (`test_fw_ws2812`,
`test_fw_eth`, `test_fw_jtag_swd`, `test_fw_ps2`, `test_fw_can`, `test_fw_usb`,
`test_fw_onewire`, `test_fw_i2c`, `test_fw_spi`, `test_fw_uart`,
`test_fw_bridge`, `test_fw_lin`); the detail column of `results.json` names the
module that killed each mutant. The RTL is the same as in the 2026-09-16 run
(only `src/config.json` and `src/pdn_cfg.tcl` changed since), so the column was
added to the same results with `--suites protocols --merge --no-equiv`
(46 mutants, 10 at a time, on the Mac mini; no wall-clock timeout and no
harness error; a survivor runs all twelve modules, 3,536 to 4,230 s).

* **33 of the 45 non-equivalent mutants killed (73%)**, against 29% for
  `test_firmware`; every mutant `test_firmware` kills, the protocol suites kill
  too. The first module to fail: `test_fw_eth` 13, `test_fw_ws2812` 9,
  `test_fw_usb` 3, `test_fw_can`, `test_fw_jtag_swd` and `test_fw_spi` 2 each,
  `test_fw_i2c` and `test_fw_bridge` 1 each (a count of the first failure,
  not of every module that would fail).
* **17 mutants that no other simulation suite kills** (only the unit tests or
  the formal properties did before): all four CRC mutants (`crc_fb_no_input`,
  `crc_shift_right`, `crc_width_off`, `crcblk_refin_t0`: the 10BASE-T FCS),
  five serializer mutants (`ser_frac_dropped`, `ser_half_quarter`: 10BASE-T;
  `ser_nrzi_inverted`: USB; `ser_lead_polarity`: the SPI target;
  `serblk_unit1_lost`: JTAG/SWD), `tio_int_stale` (USB), `tio_sync_short`
  (I2C), `fifo_full_early` and `sys_h2c_ovf_never` (WS2812: its H2C overflow
  test), `fifo_no_rescue` (CAN), `sys_popnb_flag_inv` (10BASE-T),
  `sys_waitsigc_noclear` (the bridge) and `core_sra_as_srl` (10BASE-T). The
  co-simulation's three core misses are all killed here (`core_sra_as_srl`
  and `core_lb_lane_swap` by `test_fw_eth`, `core_halt_no_code` by
  `test_fw_ws2812`, whose HALT 1 the tests read back).
* **12 survivors**, the classes the firmware cannot see by construction:
  `core_to_on_all` and `core_r0_written` (formal only, above); `tio_late_never`
  and `tio_overrun_on_level` (flags no protocol program reads); host activity
  during a run (`fifo_pop_empty`, `arb_steal_never`, `arb_steal_early`,
  `arb_rvalid_on_write`, `sys_irq_no_c2h`, `host_pc1_default`,
  `host_ctrl_swap`); and the reset-synchronizer bypass `top_rst_unsynced`
  (since 2026-11-11 killed by the new `top` unit test, see Findings).
  The "any suite" rate was unchanged at 98% (44 of 45) by this run: the protocol suites
  add a second, independent detection, not a new one.

## The watcher proof in the formal column (2026-10-20)

`tio/watcher.sby` `prove` (`formal/README.md`, ISA.md 4.6 including the `INT`
sampler) is now the formal job of the five watcher-related `tempo_tio` entries
(`tio_fall_as_rise`, `tio_level_low_inv`, `tio_overrun_on_level`,
`tio_int_stale`, `tio_sync_short`), which had none. Re-run with
`--only tio_ --suites formal --merge --no-equiv`: all five are killed, so the
formal column covers 23 mutants and kills all 23. `tio_late_never` (the LATE
flag) has no formal job; the unit tests kill it.

