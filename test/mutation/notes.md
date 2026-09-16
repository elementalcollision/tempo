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
* **Accepted survivor.** `top_rst_unsynced` bypasses the reset synchronizer in
  the Tiny Tapeout wrapper. RTL simulation cannot see it: the only difference
  is that the internal reset releases with `rst_n` instead of two clocks
  later, which is a timing property (reset recovery) covered by STA and the
  gate-level flow, not by function.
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
  conformance, the unit tests test the contract.
* **Co-simulation coverage.** Six random programs of 60 instructions catch
  half of the core mutants; `core_sra_as_srl` (needs a negative operand),
  `core_lb_lane_swap` (needs a byte load from lane 1) and `core_halt_no_code`
  (programs halt with 0) are the misses, and point at what the generator
  should bias towards.
* **Equivalent mutant.** `fifo_tail_nowrap` drops the tail-pointer wrap; for
  the instantiated depth of 4 the 2-bit pointer wraps by itself, and Yosys
  proves the module equivalent. Not a gap.
