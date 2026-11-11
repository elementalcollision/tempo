# USB low-speed device: bring-up checklist and measured margins

`fw/examples/usb_ls_device.s` implements a USB 1.1 low-speed (1.5 Mbit/s)
function on TEMPO (D- = `uio[0]`, D+ = `uio[1]`), verified against the
independent host peer model `test/tempo_tb/models/usb.py`
(`UsbLsHostModel`/`ImpairedHost`) rather than against the firmware's own
assumptions. This is the robustness-round checklist: what a real host, hub
and cable can legally do to this device (USB 2.0 chapter 7/8/9/11) that an
*ideal*-edge test never exercises, what this firmware does about each one,
and the margins actually measured for it — RTL (`test/system/
test_fw_usb.py`), gate level (`GATES=yes NO_DUMP=yes` -- test/Makefile's
own note on why `NO_DUMP` is needed for this module) and the wider
ISS-level sweep (`test/tempo_tb/tests/test_usb_robustness_iss.py`). See
`fw/examples/usb_ls_device.s`'s own header for the implementation, and
`docs/spec/VERIFICATION.md` section 4 for how this fits the rest of the
test-layer map.

## What changed from the first working version

The first version (which enumerated correctly against an *ideal*-edge host
and met USB 2.0 7.1.18.1's 2-bit-time inter-packet floor) judged a
packet's EOP from a single D-/D+ sample and anchored its receive timing on
the very first edge of SYNC. Five gaps that only show up against a
non-ideal host, hub or cable were found and fixed:

1. **EOP acceptance.** A single sample, taken once per packet, needed
   34-37 cycles (680-740 ns) of SE0 depending on host bit rate to land
   inside the actual SE0 — more than USB 2.0's own 670 ns floor
   (7.1.13.2.1, T_LEOPR, Table 7-10) requires a receiver to accept. Fixed
   by four unconditional samples spaced across the packet's expected EOP
   window (below).
2. **Glitch sensitivity.** A latched D- falling edge, armed as soon as the
   watcher could be, meant a single stray low pulse between packets was
   indistinguishable from a real SYNC start; recovering from the
   resulting misframe cost an 8-bit-time idle wait, well past what a
   host's own retry timing assumes. Fixed for an SE0-shaped disturbance
   (D- low with D+ low, the form a single-ended D- droop takes) at every
   width and offset tested with ideal host edges (1 to 45 cycles in a
   2-bit-time gap, 1 to 60 in a 7.3-bit-time gap), and for a K-shaped one
   (D- low with D+ high) of up to 17 cycles, by qualifying every
   candidate fall with two timed samples before committing to it as SYNC
   (SYNC hunt, below). A fall is still taken for SYNC whenever both
   samples read K. See "What is still not covered".
3. **Control-transfer recovery (USB 2.0 8.5.3.3, Table 8-6, 9.4.6).** A
   lost or corrupted host handshake anywhere in a control transfer's data
   or status stage left the transfer unrecoverable until the next SETUP,
   rather than resolved the way 8.5.3.3 requires ("if the function did not
   receive the ACK... it interprets the start of the status stage... as
   verification that the host successfully received the data").
4. **No impairment coverage.** The host peer model itself only ever drove
   ideal edges (no jitter, SOP distortion, EOP dribble, D-/D+ skew,
   glitches, or lost/corrupted handshakes), so none of the above could be
   caught by a regression run. `ImpairedHost` (`test/tempo_tb/models/
   usb.py`) adds each of those as an explicit, independent knob.
5. **In-packet noise, a confirmed post-round finding.** Every glitch knob
   above (`glitch`) can only disturb the idle bus strictly between
   packets, never a packet's own, currently-transmitting SYNC field --
   even though real electrical noise cannot tell the difference, and a
   standalone reproduction against the unmodified firmware found this
   does matter (below). `sync_glitch` (`test/tempo_tb/models/usb.py`)
   adds a one-shot in-packet disturbance and a regression sweep
   characterizing it.

A fifth option — resynchronising the receive sampler on every data
transition instead of anchoring once per packet — was measured and set
aside: it widens the host bit-rate tolerance but costs jitter margin (a
single-thread implementation only, since a second thread would need to
help catch every edge) and turnaround headroom for no requirement this
device actually needs to meet (a host or hub transmits low-speed data to
within +/-0.25%, 7.1.11/Table 7-5, comfortably inside what the anchor-once
design below already covers; a low-speed device's own transmit tolerance is
+/-1.5%, 7.1.11). It stays a documented option, not a debt: the
per-fall SYNC hunt below already recovers a thread that comes back late
from dispatching the previous packet by simply testing whichever fall it
gets to next, so late dispatch does not depend on resync to be safe.

## Capture front end: SYNC hunt

Every latched D- fall is qualified by two timed `PINS` samples before any
`SIN` is armed (`fw/examples/usb_ls_device.s`'s own CAPTURE FRONT END
note): a sample 17 cycles later tells a spurious glitch (D- already back
high) or an SE0 (keep-alive/reset candidate) from a real SYNC start; a
second sample 50 cycles later tells SYNC's own internal transitions (wait
for the next fall) from its closing K-K (this fall was SYNC edge 6, the
last J-to-K before the PID — anchoring there rather than on the first edge
follows USB 2.0 7.1.14.1's own note that the first SYNC bit must not be
used to synchronise a receiver). Both samples only check the line's
*level*, not whether it actually toggled through SYNC's own KJKJKJKK
pattern to get there, so any fall for which both samples read K is
committed as SYNC edge 6: a K-shaped disturbance of 18 cycles or more
that lasts 51 cycles or is followed within about 50 cycles by the next
SYNC, or (with non-ideal edges) a short glitch just before a SYNC (see
"What is still not covered"). A thread that comes back late from
dispatching the previous packet simply tests whichever fall it reaches
next and anchors on whatever SYNC edge that is; a fall tested more than
190 cycles after it was latched is uncatchable in time and only counted
(`CNT_LATE`), not fatal to a *later* packet's own reception. A stuffing,
frame or PID error re-arms the watcher the instant an SE0 or 8 bit times
of idle J happens, not on a fixed schedule — so a glitch that only cost
one lost candidate fall never pays the full idle-wait penalty.

## EOP: four samples, not one

Once a packet's PID and length are known, its expected SE0 start `E` is
computed from the anchor time and the packet's own byte/stuff-bit count,
exact to +/-1 cycle. Four `PINS` samples are taken unconditionally at
`E + X + k*12` (`k` = 0..3; `X` = 6 for tokens/data, 12 for handshakes),
two instructions apart so each is armed several cycles early. The packet
is accepted iff the first SE0 sample among the first three is preceded
only by samples at the last bit's own level and is followed by a second
SE0 sample 12 cycles later — two SE0 samples at least 11 cycles (220 ns)
apart reject a transition SE0 of at most 210 ns (T_LST, 7.1.4.1), while
the four together accept every SE0 of at least 670 ns starting anywhere in
the dribble/skew/jitter window a real hub can produce (7.1.9.1, Table
7-11).

## Control-transfer recovery

An OUT token received while an IN sequence is still in progress and its
own status stage is an OUT (a control read) is treated as the start of
the status stage regardless of whether the host's ACK to the last DATA
packet ever arrived (8.5.3.3); once the status stage is reached, any
error-free DATA packet there is ACKed again (Table 8-6's own retry rule),
so a retried status OUT (the host never saw the first ACK) succeeds. A
token addressed to the value a pending `SET_ADDRESS` will apply first
completes that request's own status stage (9.4.6: the address takes
effect only once the status stage completes), so a lost status-stage ACK
for `SET_ADDRESS` does not strand the device at its old address forever —
the very next transfer at the new address applies it. A protocol STALL
persists on IN/OUT until the next SETUP (8.5.3.4). **Abandoned SET_ADDRESS.**
`td_setup` also clears a pending `SET_ADDRESS` on every new SETUP (9.4.6),
so a host that abandons `SET_ADDRESS` after its SETUP stage — ACKing the
data but never sending the status-stage IN — no longer strands the next
transfer's own status stage at the old address (a confirmed, now-fixed
gap; `test_iss_abandoned_set_address_then_get_descriptor_at_addr0`).

## Measured margins

Cycle = 20 ns; one low-speed bit = 33.33 cycles. Figures below were
measured in this round, against the firmware actually committed
(`fw/examples/usb_ls_device.s`), independently on the ISS
(`test/tempo_tb/tests/test_usb_robustness_iss.py`) and confirmed on RTL
(`test/system/test_fw_usb.py`) and at gate level (`GATES=yes
NO_DUMP=yes`).

**EOP acceptance (risk 1).** Minimum SE0 accepted, by host rate
(-0.25/-0.05/0/+0.05/+0.25 %): 23/23/24/24/26 cycles — every one comfortably
below the accept requirement (34 cycles, 670 ns, USB 2.0 7.1.13.2.1) and
above the 210 ns/10.5-cycle reject floor (7.1.4.1), so the device is
tolerant in the safe direction on both ends. Accepted start-time window
for a 670 ns (34-cycle) SE0, as an offset in cycles from the nominal
start: [-11, 22] at -0.25 % ([-11, 20] for a maximally bit-stuffed 8-byte
SETUP data packet, confirmed on RTL), [-10, 28] at nominal, [-8, 31] at
+0.25 %. With spec-level edge impairments at the same time (J-to-K and
K-to-J edges 4 cycles apart, +/-2 cycles of random jitter per edge,
+/-10 cycles of D+ skew, +/-3 cycles of SOP distortion), the late limit
is at least 17 cycles (340 ns) at -0.25 % and 23 at +/-0.05 %, against a
hub EOP delay of up to 200 ns (T_LEOPD). The early limit is at least -4
cycles (80 ns) at +0.25 % and -7 at +/-0.05 %. Turnaround stays inside
USB 2.0 7.1.18.1's [2, 6.5] bit-time window for every accepted EOP.

**Glitch immunity (risk 2).** With ideal host edges, an SE0-shaped
disturbance (D- and D+ both low) repeated before every host packet loses
no packet and never trips `CNT_LATE` or a spurious bus-reset count. That
holds for widths of 1 to 45 cycles at every offset of a 2-bit-time gap
and 1 to 60 cycles in a 7.3-bit-time gap. The first version lost the
next packet to a 1-cycle glitch at any offset from 1 to 51 cycles. A
K-shaped disturbance (D- low, D+ simultaneously high) of up to 17 cycles
is absorbed at every offset. Longer K-shaped disturbances, and one narrow SE0-shaped case with
non-ideal edges, can still be taken for SYNC; see "What is still not
covered". A one-off occurrence costs one host retry
(`test_iss_k_glitch_above_threshold_recovers_via_retry`,
`test_fw_usb_k_glitch_recovery`); a K-shaped disturbance that repeats at
the same phase before every packet defeats the retries instead, taking
every SETUP attempt until the host gives up
(`test_iss_k_glitch_repeating_exhausts_setup_retries`) or, in a narrower
band, looping the data stage
(`test_iss_glitch_repeats_before_every_packet_can_livelock`).

**In-packet SYNC glitch (confirmed post-round finding).** Every glitch
above lands strictly between packets. `sync_glitch` overlays a one-shot
disturbance onto an actual, currently-transmitting SETUP token's own
SYNC field instead (`test_iss_sync_glitch_inside_sync_field_stays_safe`,
`test_fw_usb_sync_glitch_recovery`): a 1-3 cycle disturbance, both
SE0- and K-shaped, at every 8th cycle across SYNC's own ~267-cycle
field (204 ISS cases; a finer 810-case sweep at every 2 cycles found
nothing this coarser one misses). 182/204 land with no effect at all;
16/204 are silently dropped (no ACK, no response, every counter
unchanged) and recovered by exactly one host retry, the same outcome
the between-packet glitch cases above show; the remaining 6/204 — every
width/polarity combination at offset 184, inside SYNC bit index 5,
shortly before edge 6 — instead corrupt the token's own ADDR/ENDP/CRC5
field enough that the device decodes a real, wrong CRC5 and correctly
rejects it (`CNT_CRCERR`, `test_iss_sync_glitch_near_edge6_is_correctly_crc_rejected`)
rather than silently dropping it — the CRC unit catching genuinely
corrupted bits, not a hidden failure mode. Every one of the 810
calibration points recovers with no spurious reset and no protocol
error reported by the host model.

**Control-transfer recovery (risk 3).** Lost and corrupted last-DATA ACK,
a retried status OUT after the device's own ACK was missed, `SET_ADDRESS`
status-stage ACK lost, an early status stage after 0 or 1 of the 3 DATA
packets (checked against the ordinary full-transfer case too), and a
duplicate DATA discard (8.6.4/Table 8-6) all recover the transfer with no
protocol error.

**Combined ("hub stack") impairment.** SOP distortion, asymmetric
consecutive-edge jitter, EOP dribble and a spec-floor SE0 together, at
both +/-0.25 % rate corners, still pass.

**Receive sampling (anchored on SYNC edge 6; no per-transition
resynchronisation).** Tolerated, measured on the ISS for every
enumeration packet:
- host bit rate -0.50 to +0.55 % (-0.45 to +0.50 % for a maximally
  stuffed SETUP), against +/-0.25 % for full-speed-only hosts and hubs
  and +/-0.05 % for high-speed-capable hubs (7.1.11);
- first-edge displacement -17 to at least +30 cycles (T_LSOP +/-60 ns);
- J-to-K edges offset from K-to-J edges by -8 to +15 cycles at -0.25 %
  and -16 to +8 at +0.25 % (T_DJR1 75 ns);
- D+ skew of -15 to +17 cycles (T_LST 210 ns);
- random per-edge jitter, every one of 8 seeds passing: +/-4 cycles at
  the +/-0.25 % corners (+/-3 for a stuffed SETUP at -0.25 %) and +/-7
  at +/-0.05 %.
Regression tests now spot-check each of these (jitter +/-3/+/-6, D+ skew
+/-12, J-to-K/K-to-J offset +/-6, rate +/-0.4 %, SOP +/-10; the full
measured envelope above is not asserted as a regression, only these
inner points).

**Foreign traffic.** Another low-speed device's own downstream packets
(SETUP/OUT/IN, including an 8-byte DATA payload) behind the same hub are
silently ignored (a CRC5 mismatch on ADDR+ENDP) at gaps down to the
2-bit-time floor, interleaved with this device's own enumeration.

**Regression.** The previous round's own acceptance matrix — every host
gap in [2.0, 7.5] bit times, both +/-0.25 % rate corners, both 1.25/1.5 us
source EOP widths — still passes, with `CNT_LATE` 0 and turnaround inside
[2, 6.5] bit times throughout.

## What is still not covered

**False SYNC anchors from a disturbance just before a packet (confirmed,
post-round findings).** The SYNC hunt qualifies a D- fall by the line's
level at two fixed times, 17 and 50 cycles after it (`RX_K`, `RX_J2`). It
does not check that the line toggled through SYNC's KJKJKJKK pattern.
Any fall for which both samples read K is committed as SYNC edge 6, and
the next packet is lost. Two cases are measured on the ISS and confirmed
on RTL:
- a K-shaped disturbance (D- low, D+ high) of 18 cycles (360 ns) or
  more, when the line is K again 50 cycles after it began. It is K
  again if the disturbance lasts 51 cycles or more, or if the next SYNC
  starts within about 50 cycles: in a 2-bit-time gap, any such
  disturbance starting 17 or more cycles after the SE0-to-J; in a
  7.3-bit-time gap, the last ~50 cycles before the SYNC;
- a 1-cycle SE0-shaped glitch 16 to 17 cycles before the next SYNC's
  first J-to-K, when the host's K-to-J edges are 20 to 60 ns late
  relative to its J-to-K edges. That is inside USB 2.0's receiver
  jitter allowance (T_DJR1, 75 ns); with ideal edges this window is
  empty.
Each costs one host retry (USB 2.0 10.2.6; `test_fw_usb_k_glitch_recovery`),
not a hard failure, for a source that fires once. `CNT_LATE`, `CNT_CRCERR`
and `CNT_STUFFERR` do not count it; the "PID" decoded off the noise does
fail as a PID/run-length or EOP-judgement error, so `CNT_RUNERR` (or,
depending on exactly where the noise lands, `CNT_EOPERR`) does -- see
"Diagnostics" below.

**A source that repeats at the same phase before every packet is worse
than one extra retry: it can stop a control transfer from ever
completing.** There are two outcomes, both measured on the ISS by a
width x offset sweep of a K-shaped disturbance repeated before every
packet.

*Every SETUP attempt lost.* When each repetition is committed as a false
anchor, the real SETUP token that follows it is lost every time, so the
host never sees an ACK and fails the transfer after its own three tries
(USB 2.0 10.2.6; the host model raises `UsbProtocolError("SETUP not ACKed
after retries")`). With 7.3-bit-time gaps this happens for widths of 51
cycles or more from about 50 cycles after the previous SE0-to-J to
wherever the disturbance still ends before the next SYNC (at 51 cycles
wide: offsets of about 50-190), and for widths of 18-40 cycles in the last
~50 cycles before the SYNC; with 2-bit-time gaps, for widths of 18 cycles
or more at an offset of about 50 (not 50 cycles wide, which is back to J
by the second sample). Nothing is counted as a bus reset, CRC, stuffing or
late error, but every attempt's false anchor is counted in `CNT_RUNERR` or
`CNT_EOPERR` (three or more per failed transfer), so bring-up can see it.
`test_iss_k_glitch_repeating_exhausts_setup_retries` pins seven points of
this band and a 50-cycle control that costs nothing.

*Data stage livelock.* A K-shaped disturbance of width 18-26 cycles, positioned
about 40-48 cycles after the previous packet's own SE0-to-J (i.e. inside
the last third of the minimum-legal 2-bit-time inter-packet gap, and the
same phase in wider gaps too), repeated before every packet, is confirmed
on the ISS (`glitch=(44, 20, 0, 1)` at `G2`) to make the device
re-transmit the identical DATA1 response forever: the host's own 8.6.4
duplicate-DATA rule ACKs each one and asks again without ever advancing
its per-transaction error count, so `control_read_r`'s 3-try budget
(USB 2.0 10.2.6) never trips and the transfer never finishes -- a
livelock, not a bounded number of retries. The band narrows as width
grows (a single point, offset 40, at width 26) and disappears at width
>= 27; it reproduces from the very first GET_DESCRIPTOR of enumeration
and predates this robustness round (it also reproduces against the
pre-round firmware). `test_iss_glitch_repeats_before_every_packet_can_livelock`
pins this: the host model is bounded so it raises `UsbProtocolError`
after its own retry limit instead of looping forever. Closing the underlying gap for both outcomes needs the hunt to require a
preceding SYNC edge before it commits edge 6. A prototype of that check lost no packet on the ISS to K-shaped glitches
of any width from 1 to 55 cycles at any offset of a 2-bit-time gap, but it
cuts the dispatch-delay budget from 150 to 110 cycles and raises the
in-SYNC glitches that cost a retry from 54 to 94 of 804, so it is not
implemented; real-hardware captures should first show whether such a
repeating K-shaped source exists.

**Standard requests.** GET_STATUS, GET_CONFIGURATION and GET_INTERFACE
are now implemented as precomputed records (`tools/tempo/usb_pktgen.py`):
GET_STATUS validates bmRequestType's type (bits 6:5) and
recipient (bits 4:0) -- STALLing (USB 2.0 9.4/9.4.4/9.4.5 Request Error)
on a class, vendor or reserved-type request; on the Other recipient (3,
USB 2.0 Table 9-2 -- not "reserved", which is 4-31); on the interface
recipient before the device is configured (9.4.5: no interface exists
yet) or naming any wIndex other than interface 0 once it is; and on the
endpoint recipient naming any wIndex other than endpoint 0 (0x00/0x80) --
and otherwise answering 0x0000 (bus-powered, no remote wakeup, nothing
halted); GET_CONFIGURATION answers 0 in the Address state and 1 once
configured; GET_INTERFACE is STALLed before configuration (USB 2.0 9.4
requires it only in the Configured state), STALLed for any wIndex other
than 0 (the device's only interface), and otherwise answers 0 (the only
alternate setting). String descriptors,
including the 0xEE Microsoft OS string, are still correctly STALLed (no
strings are declared). A control write with a 1-8 byte data stage this
device does not implement is now STALLed explicitly on that data packet
instead of timing out; one with a data stage longer than 8 bytes still
times out (RXBUF has no room to safely frame it). Every IN is NAKed once
before its data is sent (`td_in`'s own NAK-then-retry note): the first IN
after any SETUP resolves the response record off the critical path, so
the host always sees one NAK before the real data, even though nothing
in the transfer failed. Untested against real hardware whether this is
visible as a cost (bring-up item 4): some host controllers (UHCI/OHCI)
schedule a NAKed IN's retry on the next frame rather than immediately.

**Code space.** `usb_ls_device.s`'s own data area starts at `MYADDR`,
byte address 0x0F00 -- word address 960 -- so the real code ceiling is
960 words, not the assembler's own 1024-word memory limit. The current
image is 928 words, leaving 32.

**Diagnostics.** This round adds `CNT_EOPERR` (a PID/data that decoded
cleanly but whose EOP judgement rejected the packet, `tl_bad`) and
`CNT_RUNERR` (a PID/run-length decode error, `rxerr`), both readable over
SPI like the existing `CNT_*` counters (byte addresses 0x0F98/0x0F9C). A
false SYNC anchor does increment one of them: the "PID" decoded off the
back of it is really idle J, and fails as a run-length overrun, so
`CNT_RUNERR` counts it (K glitch (20,20) at `G2` gives `CNT_RUNERR += 2`;
`test_iss_cnt_runerr_counts_a_pid_decode_error`) -- the decode failure is
still indistinguishable, by either counter, from a genuinely corrupted
real packet. `CNT_EOPERR` also counts another low-speed device's own
DATA packets behind the same hub, which this device's receiver frames as
zero-length packets (+2 in `test_iss_foreign_traffic`'s scenario).

**Dispatch-delay budget.** The gap between a packet's own EOP-confirm
re-arm (`watch DM, W_FALL`) and the thread actually returning to test the
next candidate fall was previously measured (a prior round) to tolerate
150 extra cycles before `CNT_LATE` starts counting. The diagnostics and
GET_STATUS/GET_CONFIGURATION/GET_INTERFACE work above add a bounded
number of extra instructions to the SETUP dispatch path (`sdd`'s
new bRequest branches and `sdd_wcheck`; the diagnostic counters
themselves sit on error paths outside this budget, not on it), on the
order of 10-20 cycles from static instruction counting, well inside that
margin. Re-measured with the same method as before -- an extra delay on
every return to `main`, swept at `G2` across 5 host rates plus a stuffed
SETUP -- rather than the tail-of-`sdd` synthetic delay used earlier
(which sits just before `jal tx_end`, where the ACK still on the wire
absorbs it and so measures nothing about this budget): unchanged, 150
extra cycles tolerated, 160 fails and is counted in `CNT_LATE`.

No real host, hub, cable or pad electrics (low-speed edge rates, the
external 1.5 kOhm D- pull-up, single-ended D- reception) have been
tested — every number above is against the independent software host
model, not a USB-IF compliance test. `ImpairedHost`'s knobs are each tied
to a specific USB 2.0 tolerance (its own module docstring in
`test/tempo_tb/models/usb.py` has the full list and the spec clause each
one models), but they are not a certified compliance suite, and combining
every knob at its own worst case simultaneously (rather than the
"hub stack" subsets actually measured above) has not been swept
exhaustively; `sync_glitch` has not itself been combined with any other
knob (e.g. a SYNC-field disturbance at a non-nominal rate or alongside
jitter), and only a single 1-3 cycle in-packet disturbance per packet has
been characterized, not a sustained or repeated one.

## Running the acceptance tests

```bash
source scripts/env.sh
make -C test COCOTB_TEST_MODULES=test_fw_usb                         # RTL, ~5 min
make -C test COCOTB_TEST_MODULES=test_fw_usb GATES=yes NO_DUMP=yes    # gate level, ~30 min
pytest test/tempo_tb/tests/test_usb_robustness_iss.py                # ISS sweep, ~1 min
pytest test/tempo_tb/tests                                            # every harness self-test
```

`NO_DUMP=yes` (`test/tb.v`/`test/Makefile`) skips the FST waveform dump:
a full-hierarchy trace of the gate-level netlist across this module's
longer, multi-control-transfer tests (`test_fw_usb_k_glitch_recovery`,
`test_fw_usb_sync_glitch_recovery`) grows without bound and never
finishes, without changing whether any test passes or fails -- a plain
`GATES=yes` (no `NO_DUMP`) is fine for every *other* system-test module,
and still works here for debugging a specific failure with gtkwave or
surfer if it is scoped to one or two of this module's shorter tests via
`COCOTB_TESTCASE`.

cocotb's Icarus makefile only rebuilds `sim.vvp` when a Verilog source
changes, never on `COMPILE_ARGS`, so switching `NO_DUMP` would otherwise
silently reuse a binary built with the other setting. `test/Makefile`
avoids that by giving each `NO_DUMP` setting its own
`test/sim_build/{rtl,gl}{,_nodump}` directory, so no manual deletion is
needed.

## Hardware bring-up (not yet done)

None of this has been tested; each item needs a board and a real host.

1. Electrical:
   - a 1.5 kOhm pull-up from D- to 3.0-3.6 V, applied only while VBUS is
     present;
   - RC edge shaping so D-/D+ meet low-speed rise/fall of 75-300 ns,
     crossover of 1.3-2.0 V and rise/fall matching of 80-125 % (Table
     7-10);
   - check VOH/VOL against the host's 15 kOhm pull-downs, and scope
     D-/D+ at the connector.
2. Receiver:
   - find out whether the TT IHP input cells have hysteresis;
   - D- is received single-ended and D+ only tells K from SE0, so there
     is no differential receiver;
   - measure D-/D+ skew through the pads and mux (tolerated: -15 to +17
     cycles).
3. Clock: measure the project clock. `BITPER` assumes exactly 50.000 MHz,
   and any error adds to the host's rate error (about +/-0.5 % tolerated
   in total).
4. Hosts:
   - enumerate on a USB 2.0 root port, behind a USB 2.0 hub (transaction
     translator), and on a full-speed-only host or USB 1.1 hub, under
     Linux, Windows and macOS;
   - capture D-/D+ at the pads with a logic analyser;
   - log retries and STALLed requests with usbmon or USBPcap;
   - check whether the mandatory one-NAK-per-IN pattern ("Standard
     requests" above) is visible as a cost on a UHCI/OHCI host controller
     (which may schedule the retry on the next frame rather than
     immediately), not just on EHCI/xHCI.
5. Soak: thousands of enumerations and keep-alive periods. Read
   `CNT_LATE`, `CNT_CRCERR`, `CNT_STUFFERR`, `CNT_RESETS`, `CNT_PKTOK`,
   `CNT_EOPERR` and `CNT_RUNERR` over SPI, and compare with host-side
   retry counts. `CNT_RUNERR` also counts a false SYNC anchor (a
   decode failure indistinguishable, by either new counter, from a
   genuinely corrupted real packet -- "Diagnostics" above), and
   `CNT_EOPERR` also counts another low-speed device's own DATA packets
   behind the same hub, so a nonzero reading on a shared hub is not by
   itself evidence of a fault on this device's own link.

**On the TT demo board.** Assemble `usb_ls_device.s`
(`python -m tools.tempo.asm fw/examples/usb_ls_device.s -o usb_ls_device.bin`)
and load it from the board's own RP2350 with `tools/tempo/rp2040_host.py`
(steps and shared-pin notes in `docs/info.md`, "On the Tiny Tapeout demo
board"; not yet run on hardware):
`host = TempoHost.from_tt(tt)`, `host.boot()`, `host.load_bin("usb_ls_device.bin")`,
then `host.run(run0=True)` (or `set_csr(CSR_CTRL, 0x01)` directly) to start
thread 0. `boot()` enables the project, starts the project clock at 50 MHz
and resets the chip with that clock running, so it is right after every
select; deselecting TEMPO loses the program.

D- is `uio[0]` and D+ is `uio[1]` on the bidirectional PMOD. In the TT SDK's
GPIO map for the ETR board (tt-micropython-firmware d485c7a,
`gpio_map_dbv3.py`) `uio[0]` is RP2350 GPIO25 and `uio[1]` is GPIO26, so the
RP2350 is wired to those same two pins and the two drivers would contend if
the RP drove them. The SDK makes every `uio` an input when it enables a
project (`ProjectMux.enable` calls `safe_bidir`; `uio_oe_pico` defaults to 0),
so leave `uio_oe_pico` bits 0 and 1 clear, and leave `uio_in` out of
`config.ini` (the SDK's `uio_in` handling drives a bit high that the config
sets to 0). That is from reading the SDK and its GPIO map; the pin-to-pad
wiring of the actual board and the line levels with a USB cable attached are
still unconfirmed, so verify them before connecting a USB cable.

The project clock is set by the driver through the SDK (`clock_project_PWM`
at 50 MHz; the SDK picks a 100 MHz RP system clock, which divides to exactly
50 MHz, checked by running the SDK's frequency-selection function, and the
driver checks the frequency the SDK reports). That is not a measurement:
measure the clock pin at exactly 50.000 MHz (`BITPER` assumes this; item 3
above). Derive the switched 3.3 V for the
1.5 kOhm D- pull-up from VBUS, so it is only driven while the host is
actually present (item 1 above). Read the diagnostic counters over SPI
with `TempoHost.read_mem(byte_addr, n_words)`, which takes byte
addresses, not word addresses:

| Counter | Byte address |
|---|---|
| `CNT_LATE` | 0x0F54 |
| `CNT_CRCERR` | 0x0F80 |
| `CNT_STUFFERR` | 0x0F84 |
| `CNT_RESETS` | 0x0F88 |
| `CNT_PKTOK` | 0x0F8C |
| `CNT_EOPERR` | 0x0F98 |
| `CNT_RUNERR` | 0x0F9C |
