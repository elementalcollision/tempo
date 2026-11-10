# FPGA fit check on a local Dagger engine

**Scope.** This is synthesis and place-and-route only: no FPGA board was used and no bitstream was loaded or run. The memory is the generic RAM of `src/tempo_mem.v` (`TEMPO_MEM_IHP` is never defined; the IHP SRAM macro stub is excluded from the sizing runs), not the IHP SRAM macro the ASIC uses. The firmware and the ASIC timing assume exactly 50 MHz (`info.yaml` `clock_hz`); the TT FPGA action's own nextpnr target is 12 MHz, the sizing runs use 50 MHz, and an Fmax above 50 MHz on one of these tools is not a statement about a board.

## Summary

- iCE40UP5K (the `fpga` workflow): **NO FIT: nextpnr reports more resources than the device has**; ICESTORM_LC 10543 used of 5280 (199%)
- ECP5: smallest part that fits with margin is **LFE5U-25K CABGA381** (TRELLIS_COMB 9804 of 24288, 40%); 25k Fmax 40.58 MHz; 45k Fmax 38.57 MHz; 85k Fmax 37.87 MHz against the 50 MHz target
- Gowin GW2A-18: placed and routed; Fmax 42.13 MHz, FAIL at 50 MHz; LUT4 11655 of 20736 (56%)
- Xilinx xc7: synthesized (no place and route); 5894 LUTs

## Run

- Tree: origin/main (293d57bd40e86f50962fb8e873d76dc5fcbd1e00); tree object 6ff6e4f5806f1e4cd31fe4a915054d9196c62285
- Started: 2026-11-09 22:08:52 UTC; finished: 2026-11-09 22:21:23 UTC
- Wall time: jobs 0:12:26; whole script 0:12:30; base container build 1.4 s (tt-support-tools clone cached, tt pip install cached, test pip install cached, suite download cached)
- Dagger: v1.0.0-beta.21; engine on this machine, aarch64 container (Debian GNU/Linux 13 (trixie)); image docker.io/library/python:3.11@sha256:731670a425deabbc48d39f0ee3115cfa665b2a4002c19939ad3e88b2832b4549
- GitHub equivalent: `.github/workflows/fpga.yaml` runs `TinyTapeout/tt-gds-action/fpga/ice40up5k@ihp-cmos5l` (same steps at `@ttihp27a`); this run does the same steps in the container, listed below
- tt-support-tools: `https://github.com/TinyTapeout/tt-support-tools` at main = `9d13ff3e3e6202090740110438c6a10c1d62ca0f` (the SHA of its `main` at run time; the action's `tools-ref` default is `main`)
- OSS CAD Suite: release `2026-11-09`, asset `oss-cad-suite-linux-arm64-20261109.tgz` (688068158 bytes), sha256 `39f1dcc67591517a0f60e8b586c6f244dd6c7bb0ad19f6e6676bccc43483bbb5` verified in the build
- Tools: Yosys 0.70+360 (git sha1 5e740962d, Release, GNU /usr/bin/aarch64-linux-gnu-g++ 15.2.0); "nextpnr-ice40" -- Next Generation Place and Route (Version nextpnr-0.11.1-89-g445e2a65); "nextpnr-ecp5" -- Next Generation Place and Route (Version nextpnr-0.11.1-89-g445e2a65); "nextpnr-himbaechel" -- Next Generation Place and Route (Version nextpnr-0.11.1-89-g445e2a65); Python 3.11.18
- Run id (cache bust of the job steps): 20261110-090854-28981141

### Commands

Base container (cached by its pinned inputs): `python:3.11` image above; `git clone https://github.com/TinyTapeout/tt-support-tools /opt/tt && git -C /opt/tt checkout <sha>`; `pip install -r /opt/tt/requirements.txt`; `pip install -r test/requirements.txt`; the suite tarball extracted to `/opt/oss-cad-suite`. `/opt/oss-cad-suite/bin` is first on PATH for the jobs (as `setup-oss-cad-suite` does), and python is called by its absolute path so that the pip packages stay visible.

```
# ice40 (the GitHub steps, in /work = the tree, ./tt = tt-support-tools)
python tt/tt_tool.py --create-user-config
python tt/tt_fpga.py harden      # = yosys -DSYNTH synth_ice40 -top tt_fpga_top; nextpnr-ice40 --package sg48 --up5k
                                 #   --freq 12 --seed 10 --pcf-allow-unconstrained --pcf tt_fpga_fabricfoxv2.pcf; icepack
# sizing (top and sources from syn/_list_sources.py, blackbox stub excluded, no -D)
yosys -p 'read_verilog -sv $SRC; synth_ecp5 -top $TOP -json d.json'
nextpnr-ecp5 --{25k,45k,85k} --package CABGA381 --json d.json --freq 50 --lpf-allow-unconstrained --timing-allow-fail --seed 1
yosys -p 'read_verilog -sv $SRC; synth_gowin -top $TOP -json d.json'
nextpnr-himbaechel --device GW2A-LV18PG256C8/I7 --vopt family=GW2A-18 --vopt cst=d.cst --json d.json --freq 50 --timing-allow-fail --seed 1
# d.cst: IO_LOC lines for every top-level port bit on arbitrary plain I/O balls (placer exercise only)
yosys -p 'read_verilog -sv $SRC; synth_xilinx -family xc7 -flatten -top $TOP -json d.json'
```

Differences from GitHub, all forced by the container: aarch64 Linux instead of x86_64 (the suite and the pip wheels are the linux-arm64 builds); `python:3.11` (Debian) instead of the runner's Ubuntu 24.04 with `actions/setup-python` 3.11; the tree has no `.git` (it is a `git archive`), and tt-support-tools is cloned with git instead of `actions/checkout`. `synth_xilinx` is run with `-flatten` so that the table is one design, not a hierarchy. The `ice40` job takes `info.yaml`'s whole source list, the SRAM stub included, as `tt_fpga.py` does (the stub is never instantiated without `TEMPO_MEM_IHP`); the sizing jobs exclude it as `syn/fpga/build_ice40.sh` does. The Gowin job gives nextpnr-himbaechel a throw-away constraint file (one arbitrary plain I/O ball per port bit) because it refuses unconstrained I/O.

## Verdicts

| job | device | verdict | time in the container |
|---|---|---|---|
| ice40 | iCE40UP5K sg48 (TT FPGA board) | NO FIT: nextpnr reports more resources than the device has | create 2.4 s, harden 21.1 s, pnr_allowfail 3.1 s (wall 30.6 s) |
| ecp5-25k | LFE5U-25K CABGA381 | placed and routed; Fmax 40.58 MHz, FAIL at 50 MHz | synth 12.0 s, pnr 0:03:04 (wall 0:03:18) |
| ecp5-45k | LFE5U-45K CABGA381 | placed and routed; Fmax 38.57 MHz, FAIL at 50 MHz | synth 12.1 s, pnr 0:03:08 (wall 0:03:24) |
| ecp5-85k | LFE5U-85K CABGA381 | placed and routed; Fmax 37.87 MHz, FAIL at 50 MHz | synth 12.0 s, pnr 0:03:22 (wall 0:03:36) |
| gowin | GW2A-LV18PG256C8/I7 (family GW2A-18) | placed and routed; Fmax 42.13 MHz, FAIL at 50 MHz | synth 20.1 s, pnr 0:11:56 (wall 0:12:26) |
| xilinx | xc7 (synthesis only) | synthesized (no place and route) | synth 10.1 s (wall 11.9 s) |

## iCE40UP5K fit check (what the `fpga` workflow runs)

**NO FIT: nextpnr reports more resources than the device has.**

- nextpnr reports more resources than the device has: ICESTORM_LC 10543/5280

Yosys `synth_ice40` cell counts (wrapper `tt_fpga_top` plus the project; the last `stat` of the run):

| resource | count | yosys line |
|---|---|---|
| SB_LUT4 | 8468 | `8468 SB_LUT4` |
| SB_DFF* (all flip-flop types) | 2833 | `24 SB_DFF; 376 SB_DFFE; 2072 SB_DFFESR; 11 SB_DFFESS; 348 SB_DFFSR; 2 SB_DFFSS` |
| SB_CARRY | 1006 | `1006 SB_CARRY` |
| SB_RAM40_4K | 8 | `8 SB_RAM40_4K` |
| SB_SPRAM256KA | 0 | (cell not present) |

nextpnr-ice40 `Device utilisation` (last block of the log):

| resource | used | available | % | nextpnr line |
|---|---|---|---|---|
| ICESTORM_LC | 10543 | 5280 | 199% | `Info: ICESTORM_LC: 10543/ 5280 199%` |
| ICESTORM_RAM | 8 | 30 | 26% | `Info: ICESTORM_RAM: 8/ 30 26%` |
| SB_IO | 26 | 39 | 66% | `Info: SB_IO: 26/ 39 66%` |
| SB_GB | 8 | 8 | 100% | `Info: SB_GB: 8/ 8 100%` |

Unused (0 of the device's): ICESTORM_PLL, SB_WARMBOOT, ICESTORM_DSP, ICESTORM_HFOSC, ICESTORM_LFOSC, SB_I2C, SB_SPI, IO_I3C, SB_LEDDA_IP, SB_RGBA_DRV, ICESTORM_SPRAM, SB_FILTER_50NS.

- Exit statuses: create-user-config 0, harden 1

## ECP5 (nextpnr-ecp5)

Smallest part that fits with margin (nextpnr succeeds and every logic, flip-flop, RAM, multiplier and I/O resource at or below 85%): **LFE5U-25K CABGA381**.

### ecp5-25k: placed and routed; Fmax 40.58 MHz, FAIL at 50 MHz

| resource | count | yosys line |
|---|---|---|
| LUT4 | 8382 | `8382 LUT4` |
| TRELLIS_FF | 2576 | `2576 TRELLIS_FF` |
| CCU2C | 548 | `548 CCU2C` |
| DP16KD | 2 | `2 DP16KD` |
| MULT18X18D | 0 | (cell not present) |
| TRELLIS_DPR16X4 | 16 | `16 TRELLIS_DPR16X4` |
| L6MUX21 + PFUMX | 1947 | `433 L6MUX21; 1514 PFUMX` |

| resource | used | available | % | nextpnr line |
|---|---|---|---|---|
| TRELLIS_IO | 43 | 197 | 21% | `Info: TRELLIS_IO: 43/ 197 21%` |
| DCCA | 1 | 56 | 1% | `Info: DCCA: 1/ 56 1%` |
| DP16KD | 2 | 56 | 3% | `Info: DP16KD: 2/ 56 3%` |
| GND | 1 | 1 | 100% | `Info: GND: 1/ 1 100%` |
| TRELLIS_FF | 2576 | 24288 | 10% | `Info: TRELLIS_FF: 2576/ 24288 10%` |
| VCC | 1 | 1 | 100% | `Info: VCC: 1/ 1 100%` |
| TRELLIS_COMB | 9804 | 24288 | 40% | `Info: TRELLIS_COMB: 9804/ 24288 40%` |
| TRELLIS_RAMW | 16 | 3036 | 0% | `Info: TRELLIS_RAMW: 16/ 3036 0%` |

Unused (0 of the device's): MULT18X18D, ALU54B, EHXPLLL, EXTREFB, DCUA, PCSCLKDIV, IOLOGIC, SIOLOGIC, GSR, JTAGG, OSCG, SEDGA, DTR, USRMCLK, CLKDIVF, ECLKSYNCB, DLLDELD, DDRDLL, DQSBUFM, TRELLIS_ECLKBUF, ECLKBRIDGECS, DCSC.

- Fmax of `$glbnet$clk$TRELLIS_IO_IN`: 40.58 MHz (FAIL at 50 MHz): `Warning: Max frequency for clock '$glbnet$clk$TRELLIS_IO_IN': 40.58 MHz (FAIL at 50.00 MHz)`
- timing at 50 MHz not met (see Fmax); placed and routed

### ecp5-45k: placed and routed; Fmax 38.57 MHz, FAIL at 50 MHz

| resource | count | yosys line |
|---|---|---|
| LUT4 | 8382 | `8382 LUT4` |
| TRELLIS_FF | 2576 | `2576 TRELLIS_FF` |
| CCU2C | 548 | `548 CCU2C` |
| DP16KD | 2 | `2 DP16KD` |
| MULT18X18D | 0 | (cell not present) |
| TRELLIS_DPR16X4 | 16 | `16 TRELLIS_DPR16X4` |
| L6MUX21 + PFUMX | 1947 | `433 L6MUX21; 1514 PFUMX` |

| resource | used | available | % | nextpnr line |
|---|---|---|---|---|
| TRELLIS_IO | 43 | 245 | 17% | `Info: TRELLIS_IO: 43/ 245 17%` |
| DCCA | 1 | 56 | 1% | `Info: DCCA: 1/ 56 1%` |
| DP16KD | 2 | 108 | 1% | `Info: DP16KD: 2/ 108 1%` |
| GND | 1 | 1 | 100% | `Info: GND: 1/ 1 100%` |
| TRELLIS_FF | 2576 | 43848 | 5% | `Info: TRELLIS_FF: 2576/ 43848 5%` |
| VCC | 1 | 1 | 100% | `Info: VCC: 1/ 1 100%` |
| TRELLIS_COMB | 9804 | 43848 | 22% | `Info: TRELLIS_COMB: 9804/ 43848 22%` |
| TRELLIS_RAMW | 16 | 5481 | 0% | `Info: TRELLIS_RAMW: 16/ 5481 0%` |

Unused (0 of the device's): MULT18X18D, ALU54B, EHXPLLL, EXTREFB, DCUA, PCSCLKDIV, IOLOGIC, SIOLOGIC, GSR, JTAGG, OSCG, SEDGA, DTR, USRMCLK, CLKDIVF, ECLKSYNCB, DLLDELD, DDRDLL, DQSBUFM, TRELLIS_ECLKBUF, ECLKBRIDGECS, DCSC.

- Fmax of `$glbnet$clk$TRELLIS_IO_IN`: 38.57 MHz (FAIL at 50 MHz): `Warning: Max frequency for clock '$glbnet$clk$TRELLIS_IO_IN': 38.57 MHz (FAIL at 50.00 MHz)`
- timing at 50 MHz not met (see Fmax); placed and routed

### ecp5-85k: placed and routed; Fmax 37.87 MHz, FAIL at 50 MHz

| resource | count | yosys line |
|---|---|---|
| LUT4 | 8382 | `8382 LUT4` |
| TRELLIS_FF | 2576 | `2576 TRELLIS_FF` |
| CCU2C | 548 | `548 CCU2C` |
| DP16KD | 2 | `2 DP16KD` |
| MULT18X18D | 0 | (cell not present) |
| TRELLIS_DPR16X4 | 16 | `16 TRELLIS_DPR16X4` |
| L6MUX21 + PFUMX | 1947 | `433 L6MUX21; 1514 PFUMX` |

| resource | used | available | % | nextpnr line |
|---|---|---|---|---|
| TRELLIS_IO | 43 | 365 | 11% | `Info: TRELLIS_IO: 43/ 365 11%` |
| DCCA | 1 | 56 | 1% | `Info: DCCA: 1/ 56 1%` |
| DP16KD | 2 | 208 | 0% | `Info: DP16KD: 2/ 208 0%` |
| GND | 1 | 1 | 100% | `Info: GND: 1/ 1 100%` |
| TRELLIS_FF | 2576 | 83640 | 3% | `Info: TRELLIS_FF: 2576/ 83640 3%` |
| VCC | 1 | 1 | 100% | `Info: VCC: 1/ 1 100%` |
| TRELLIS_COMB | 9804 | 83640 | 11% | `Info: TRELLIS_COMB: 9804/ 83640 11%` |
| TRELLIS_RAMW | 16 | 10455 | 0% | `Info: TRELLIS_RAMW: 16/ 10455 0%` |

Unused (0 of the device's): MULT18X18D, ALU54B, EHXPLLL, EXTREFB, DCUA, PCSCLKDIV, IOLOGIC, SIOLOGIC, GSR, JTAGG, OSCG, SEDGA, DTR, USRMCLK, CLKDIVF, ECLKSYNCB, DLLDELD, DDRDLL, DQSBUFM, TRELLIS_ECLKBUF, ECLKBRIDGECS, DCSC.

- Fmax of `$glbnet$clk$TRELLIS_IO_IN`: 37.87 MHz (FAIL at 50 MHz): `Warning: Max frequency for clock '$glbnet$clk$TRELLIS_IO_IN': 37.87 MHz (FAIL at 50.00 MHz)`
- timing at 50 MHz not met (see Fmax); placed and routed

## Gowin (synth_gowin, nextpnr-himbaechel)

**GW2A-LV18PG256C8/I7 (family GW2A-18): placed and routed; Fmax 42.13 MHz, FAIL at 50 MHz.**

| resource | count | yosys line |
|---|---|---|
| LUT1-4 | 10295 | `1430 LUT1; 1370 LUT2; 2756 LUT3; 4739 LUT4` |
| ALU | 1092 | `1092 ALU` |
| DFF* (all flip-flop types) | 2576 | `24 DFF; 752 DFFE; 348 DFFR; 1439 DFFRE; 2 DFFS; 11 DFFSE` |
| BSRAM (SP*, SDP*, DP*, pROM*) | 2 | `2 SPX9` |
| RAM16SDP4 (LUT RAM) | 16 | `16 RAM16SDP4` |
| MUX2_LUT5-8 | 3292 | `2250 MUX2_LUT5; 651 MUX2_LUT6; 289 MUX2_LUT7; 102 MUX2_LUT8` |
| MULT* | 0 | (cell not present) |

| resource | used | available | % | nextpnr line |
|---|---|---|---|---|
| VCC | 1 | 1 | 100% | `Info: VCC: 1/ 1 100%` |
| IOB | 43 | 384 | 11% | `Info: IOB: 43/ 384 11%` |
| LUT4 | 11655 | 20736 | 56% | `Info: LUT4: 11655/ 20736 56%` |
| MUX2_LUT5 | 2250 | 10368 | 21% | `Info: MUX2_LUT5: 2250/ 10368 21%` |
| MUX2_LUT6 | 651 | 5184 | 12% | `Info: MUX2_LUT6: 651/ 5184 12%` |
| MUX2_LUT7 | 289 | 2592 | 11% | `Info: MUX2_LUT7: 289/ 2592 11%` |
| MUX2_LUT8 | 102 | 2592 | 3% | `Info: MUX2_LUT8: 102/ 2592 3%` |
| ALU | 1196 | 15552 | 7% | `Info: ALU: 1196/ 15552 7%` |
| GND | 1 | 1 | 100% | `Info: GND: 1/ 1 100%` |
| DFF | 2706 | 15552 | 17% | `Info: DFF: 2706/ 15552 17%` |
| RAM16SDP4 | 16 | 648 | 2% | `Info: RAM16SDP4: 16/ 648 2%` |
| BSRAM | 2 | 46 | 4% | `Info: BSRAM: 2/ 46 4%` |
| GSR | 1 | 1 | 100% | `Info: GSR: 1/ 1 100%` |
| BUFG | 1 | 24 | 4% | `Info: BUFG: 1/ 24 4%` |

Unused (0 of the device's): IOLOGICI, IOLOGICO, ALU54D, MULTADDALU18X18, MULTALU18X18, MULTALU36X18, MULT36X36, MULT18X18, MULT9X9, PADD18, PADD9, OSC, rPLL, DQCE, DCS, DHCEN, CLKDIV, CLKDIV2.

- Fmax of `u_top.clk`: 42.13 MHz (FAIL at 50 MHz): `Warning: Max frequency for clock 'u_top.clk': 42.13 MHz (FAIL at 50.00 MHz)`
- timing at 50 MHz not met (see Fmax); placed and routed

## Xilinx 7-series (synth_xilinx, no place and route)

**xc7 (synthesis only): synthesized (no place and route).**

| resource | count | yosys line |
|---|---|---|
| LUT1-6 | 5894 | `1153 LUT2; 1002 LUT3; 1059 LUT4; 1735 LUT5; 945 LUT6` |
| FD* (flip-flops and latches) | 2577 | `2564 FDRE; 13 FDSE` |
| CARRY4 | 250 | `250 CARRY4` |
| RAMB18E1 / RAMB36E1 | 1 | `1 RAMB36E1` |
| DSP48E1 | 0 | (cell not present) |
| MUXF7 / MUXF8 | 41 | `34 MUXF7; 7 MUXF8` |
| RAM32M/RAM64M/RAM*X1D (LUT RAM) | 12 | `12 RAM32M` |


## Notes

- Cold build of the base container (first run, nothing cached): 6 min 30 s, of which about 6 min is klayout 0.29.12 compiled from source (no linux-aarch64 wheel); gdstk 0.9.60 also has no aarch64 wheel and needs Debian's libqhull-dev, which the script installs. The 688 MB suite download and the pip layers are cached afterwards, so the base build of this run took 1.4 s.
- A first attempt failed in the base build for want of Qhull (gdstk). Four further attempts failed in the sizing jobs (three at yosys synthesis, from the source-list handling, and one at Gowin's unconstrained I/O check); all are fixed, produced no result and are not reported. The ice40 job also ran in the first of those (run2) and gave the same utilisation as here (ICESTORM_LC 10543/5280). The Gowin-alone time comes from a Gowin-only run.
- Timing varies with the machine: the Gowin place and route took 2 min 16 s when run alone and 11 min 56 s in this run (placer 187 s plus simulated annealing 140 s plus router1 188 s). The Fmax figures are one seed each (seed 1) and will move with the seed; none is a statement about a board.
- The dagger CLI tries to export its trace to Dagger Cloud and is refused (HTTP 402, inactive subscription) at every call; the runs themselves are unaffected, and everything above ran on the local engine.
- Not done: no nextpnr-himbaechel or ECP5 run was retried with other seeds or with a timing-driven flow, no run tried synth_ice40 -dsp or SPRAM inference, and no hardware was used.
- Review fixes after this run, no number changed: (1) the sources.txt list was written with a mangled separator (backslashes instead of newlines); the script now uses printf, and the sources.txt of the five sizing jobs was rewritten from the same text with the separators restored (the yosys read_verilog line, which was correct, lists the same 14 files). (2) The ice40 judge now reports TIMING FAIL only when nextpnr's last ERROR line is the timing check (a pre-route Info Fmax estimate no longer counts); any other nonzero harden within the device is an ERROR. This run's NO FIT is a placement failure with ICESTORM_LC 10543/5280 and is unaffected.

## Result: every job reached a verdict

Every job of the fit check reached a verdict; see the table above.

## 50 MHz sweep (2026-11-10)

**Question.** The firmware needs exactly 50 MHz and the plain fit check above reaches 38 to 42 MHz in nextpnr. Do other ECP5 speed grades, other yosys synthesis variants, other placer seeds or the faster Gowin grade reach 50 MHz? The target and the constraint are unchanged in every job (`nextpnr --freq 50`); a job PASSes only when nextpnr's post-route report says the clock meets 50.00 MHz and routing finished. As above, this is synthesis and place-and-route only: no board, generic RAM, and an Fmax is a nextpnr estimate, not a statement about a board.

**Answer.** 13 of 195 jobs PASS. Only ECP5 **speed grade 8 with `synth_ecp5 -cmp2softlogic`** passes on every seed (9 of 9 jobs, all three parts). Nothing at speed 6 or 7 passes, and the Gowin GW2A-18 does not pass at C8/I7 or C9/I8.

### Run

- Tree: `origin/main` at 293d57b (`293d57bd40e86f50962fb8e873d76dc5fcbd1e00`), tree object `6ff6e4f5806f1e4cd31fe4a915054d9196c62285`. `scripts/dagger_fpga.py` with the sweep options of this change, on the local Dagger engine (v1.0.0-beta.21), 8 jobs at a time, linux/aarch64 container (Debian 13), python:3.11 image `sha256:731670a425de...`.
- Tools: Yosys 0.70+360 (git sha1 5e740962d); nextpnr-ecp5 and nextpnr-himbaechel `nextpnr-0.11.1-89-g445e2a65`; OSS CAD Suite 2026-11-09; tt-support-tools 9d13ff3e3e6202090740110438c6a10c1d62ca0f.
- Jobs (195): ECP5 25k, 45k, 85k (CABGA381) x speed 6, 7, 8 x seven synthesis variants x seeds 1, 2, 3 = 189, plus Gowin GW2A-LV18PG256 at C8/I7 and C9/I8 x seeds 1, 2, 3 = 6. The iCE40 and Xilinx jobs were not part of the sweep. The variants `nowidelut` and `dff-nowidelut` exist as options but were not run.
- Time: the jobs' files run from 2026-11-09 22:49 UTC to 2026-11-10 00:34 UTC (about 1 h 45 min by the clock; an ECP5 job takes about 1 min and a Gowin job about 2.5 to 3 min). The script's own timer reports 36 min 28 s for the jobs, because it uses a monotonic clock that does not run while the Mac sleeps; the host was probably suspended for part of the run, which I did not verify. Treat 1 h 45 min as the elapsed time and the timer figure as an under-count.
- The run was made by an earlier agent whose connection dropped; its sweep process finished. This change did not re-run it: it re-read the logs with `--rejudge` (same options) and the regenerated report is byte-identical to the run's `report.md`.
- Complete per-job results: `extracts/sweep/sweep-results.csv` (one row per job: LUT4, FF, nextpnr comb. cells, Fmax, result, times).

### Clock Fmax in MHz per configuration (lowest to highest over seeds 1 to 3; n passing of 3)

| part, speed | default | abc9 | retime | noabc9 | dff | noccu2 | cmp2softlogic |
|---|---|---|---|---|---|---|---|
| 25k, speed 6 | 37.2 to 40.6 (0/3) | 37.2 to 40.6 (0/3) | 37.2 to 40.6 (0/3) | 31.2 to 33.4 (0/3) | 37.5 to 38.6 (0/3) | 36.8 to 38.7 (0/3) | 39.6 to 42.2 (0/3) |
| 25k, speed 7 | 40.6 to 43.9 (0/3) | 40.6 to 43.9 (0/3) | 40.6 to 43.9 (0/3) | 35.2 to 37.0 (0/3) | 41.2 to 43.5 (0/3) | 40.1 to 42.5 (0/3) | 46.8 to 48.0 (0/3) |
| 25k, speed 8 | 46.9 to 48.8 (0/3) | 46.9 to 48.8 (0/3) | 46.9 to 48.8 (0/3) | 40.4 to 43.2 (0/3) | 46.2 to 47.9 (0/3) | 47.8 to 48.7 (0/3) | **50.0 to 58.3 (3/3)** |
| 45k, speed 6 | 37.8 to 38.6 (0/3) | 37.8 to 38.6 (0/3) | 37.8 to 38.6 (0/3) | 32.4 to 34.2 (0/3) | 35.5 to 37.7 (0/3) | 35.8 to 38.2 (0/3) | 40.6 to 41.7 (0/3) |
| 45k, speed 7 | 43.0 to 44.4 (0/3) | 43.0 to 44.4 (0/3) | 43.0 to 44.4 (0/3) | 36.1 to 38.9 (0/3) | 41.4 to 42.6 (0/3) | 40.1 to 42.2 (0/3) | 44.6 to 47.8 (0/3) |
| 45k, speed 8 | 49.6 to 49.9 (0/3) | 49.6 to 49.9 (0/3) | 49.6 to 49.9 (0/3) | 42.8 to 43.5 (0/3) | 48.1 to 50.8 (1/3) | 46.0 to 49.4 (0/3) | **53.9 to 54.5 (3/3)** |
| 85k, speed 6 | 36.4 to 37.9 (0/3) | 36.4 to 37.9 (0/3) | 36.4 to 37.9 (0/3) | 32.0 to 32.2 (0/3) | 37.4 to 37.5 (0/3) | 35.3 to 37.9 (0/3) | 41.5 to 42.4 (0/3) |
| 85k, speed 7 | 41.5 to 42.7 (0/3) | 41.5 to 42.7 (0/3) | 41.5 to 42.7 (0/3) | 37.1 to 38.9 (0/3) | 40.5 to 41.6 (0/3) | 41.0 to 42.9 (0/3) | 48.3 to 48.7 (0/3) |
| 85k, speed 8 | 46.5 to 50.1 (1/3) | 46.5 to 50.1 (1/3) | 46.5 to 50.1 (1/3) | 42.0 to 45.5 (0/3) | 45.3 to 49.9 (0/3) | 48.1 to 49.6 (0/3) | **51.7 to 53.8 (3/3)** |

The sweep's speed-6 jobs pass `--speed 6` (and `--report`) explicitly. Their seed-1 figures in the default column, 40.58 / 38.57 / 37.87 MHz for the 25k / 45k / 85k parts, equal the plain fit-check jobs above, which pass no `--speed`, so grade 6 is nextpnr's default. With all sweep options at their defaults, the script emits the same commands as the fit-check commit (checked by reading the job generator).

Gowin GW2A-18 (nextpnr-himbaechel, `synth_gowin`): C8/I7 41.27 to 42.13 MHz (0/3), C9/I8 46.20 to 48.05 MHz (0/3). No Gowin job passes.

### The 13 passing jobs

| job | clock Fmax MHz | LUT4 (yosys) | TRELLIS_COMB used (nextpnr) |
|---|---|---|---|
| ecp5-25k-sp8-cmp2softlogic-seed2 | 58.31 | 8191 | 9597 of 24288 (39%) |
| ecp5-25k-sp8-cmp2softlogic-seed1 | 54.44 | 8191 | 9597 of 24288 (39%) |
| ecp5-25k-sp8-cmp2softlogic-seed3 | 50.03 | 8191 | 9597 of 24288 (39%) |
| ecp5-45k-sp8-cmp2softlogic-seed2 | 54.53 | 8191 | 9597 of 43848 (21%) |
| ecp5-45k-sp8-cmp2softlogic-seed3 | 54.28 | 8191 | 9597 of 43848 (21%) |
| ecp5-45k-sp8-cmp2softlogic-seed1 | 53.93 | 8191 | 9597 of 43848 (21%) |
| ecp5-45k-sp8-dff-seed3 | 50.83 | 8028 | 9450 of 43848 (21%) |
| ecp5-85k-sp8-cmp2softlogic-seed3 | 53.80 | 8191 | 9597 of 83640 (11%) |
| ecp5-85k-sp8-cmp2softlogic-seed1 | 53.79 | 8191 | 9597 of 83640 (11%) |
| ecp5-85k-sp8-cmp2softlogic-seed2 | 51.70 | 8191 | 9597 of 83640 (11%) |
| ecp5-85k-sp8-seed2 (default synthesis; the abc9 and retime jobs of the same seed give the identical result) | 50.15 | 8382 | 9804 of 83640 (11%) |
| ecp5-85k-sp8-abc9-seed2 | 50.15 | 8382 | 9804 of 83640 (11%) |
| ecp5-85k-sp8-retime-seed2 | 50.15 | 8382 | 9804 of 83640 (11%) |

All pass at speed grade 8. Only `cmp2softlogic` passes on all seeds; the default 85k pass (seed 2, 50.15 MHz, 0.15 MHz above the target) and the 45k `dff` pass (seed 3) are single-seed passes of a configuration that fails on its other seeds, so they are luck of the placer seed and not a configuration to rely on. The 25k seed 3 pass of `cmp2softlogic` is also only 0.03 MHz over.

### Best configuration

**ECP5 speed grade 8, `synth_ecp5 -cmp2softlogic -top tt_um_elementalcollision_tempo`, nextpnr-ecp5 `--package CABGA381 --speed 8 --freq 50`.** Best job `ecp5-25k-sp8-cmp2softlogic-seed2`: 58.31 MHz (LFE5U-25K), the smallest part, 39% of its TRELLIS_COMB, 10% of TRELLIS_FF, 2 of 56 DP16KD. For margin, seeds matter: over the three seeds the same configuration spans 50.03 to 58.31 MHz on the 25k, so a 50 MHz claim needs a fixed seed (the passing seeds above should reproduce with the same tool versions; I did not re-run any) or a larger margin than these three samples show. The 45k and 85k parts, in contrast, pass with 1.7 to 4.5 MHz of margin on all three seeds.

Critical path of the best job (nextpnr JSON timing report, `--report`): 17.15 ns top path (58.3 MHz before the clock-skew term nextpnr reports as Fmax), from `u_top.u_ser.u_ser0.wdata` (a flip-flop) to the port ADA5 of the memory block `u_top.u_mem.mem`; 72% of it is routing (12.33 ns), logic 4.23 ns, clk-to-q 0.40 ns, setup 0.20 ns; 16 logic cells outside carry chains plus 30 carry-chain hops (FCI to FCO). The same start point and the same kind of end point (memory address or write-enable pins, or a register-file input) appear in the top path of every speed-8 job, default or `cmp2softlogic`; the default jobs' top paths are 19.9 to 21.5 ns and the `cmp2softlogic` ones 17.2 to 20.0 ns. The log extracts are in `extracts/sweep/`: the yosys command and stat block, the nextpnr utilisation block, the pre-route and post-route Fmax lines and the post-route critical-path report (with the per-sink "Defined in" lines dropped, carry-chain name runs folded and long names cut) for

- `ecp5-25k-sp8-cmp2softlogic-seed2` (best job and the 25k passing job) and `ecp5-25k-sp8-cmp2softlogic-seed3` (narrowest pass),
- `ecp5-45k-sp8-cmp2softlogic-seed2` (45k passing job) and `ecp5-45k-sp8-dff-seed3`,
- `ecp5-85k-sp8-cmp2softlogic-seed3` (85k passing job),
- the default speed-8 jobs `ecp5-{25k,45k,85k}-sp8-seed{1,2,3}` (nine files; `ecp5-85k-sp8-seed2` is the passing one).

### What `cmp2softlogic` is

It is the `-cmp2softlogic` option of yosys `synth_ecp5` (a wrapper around `synth_lattice -family ecp5`; yosys's own help text: "implement constant comparisons in soft logic, do not involve hard carry chains"). It is not a separate script. The job's command line is `synth_ecp5 -cmp2softlogic -top $TOP -json /tmp/d.json` (the default job is the same without the flag); the script's `SYNTH_MODES` table maps the name `cmp2softlogic` to exactly that flag. In the yosys log it appears as one extra `techmap` step in the coarse stage: `Executing Verilog-2005 frontend: .../share/yosys/cmp2softlogic.v` (modules `constgtge`, `constltle`, `_map_const_cmp_`), which is applied before the usual `cmp2lut.v` techmap that every `synth_ecp5` run has. In the 25k seed 1 job the log shows 12 distinct `_map_const_cmp_` templates (`$gt` x1, `$lt` x8, `$le` x1, `$ge` x2, from the `Using template ..._map_const_cmp_` lines); yosys prints a template once per parameterisation, so this is at least 12 comparison cells against constants rewritten into soft logic, and at least 13 in fact: the `tempo_ser.v:526` `$le` cells of `u_ser0` and `u_ser1` share one line. Four of them (`tempo_arb.v:52` `$ge`, `tempo_core.v:332` `$ge`, and the two `tempo_ser.v:526` `$le`) become carry-chain `$alu` cells in the default flow (ALUMACC step of the default yosys log) and do not in this one, which is what the option's help text says it does (the log does not name the cells' carry-chain use). Effect on the netlist, 25k, from the yosys stat blocks: CCU2C 548 to 544, LUT4 8382 to 8191, PFUMX 1514 to 1436, L6MUX21 433 to 412, nextpnr TRELLIS_COMB 9804 to 9597; flip-flops unchanged (2576). What these logs do not show is which of the 12 comparators is responsible for the higher Fmax: the top critical path of the `cmp2softlogic` jobs still has 23 to 30 carry-chain hops, so the gain is not simply "the critical path no longer uses a carry chain", and no experiment here isolates it. The size of the effect is measured (about 2 to 9 MHz over the default column in the table, largest at speed 7 and 8); the mechanism beyond "constant comparisons are no longer mapped to carry chains" is not.

The other variants, for reference: `noabc9` re-runs the old pre-abc9 flow by hand (same `-run` labels, `abc -dress -lut 4:7` in place of the abc9 step): 9976 LUT4 instead of 8382 and about 4 to 7 MHz lower Fmax than default. `dff` is `synth_ecp5 -dff` (abc9 with `-dff`): 8028 LUT4, 2504 FF, no consistent gain. `noccu2` is `-noccu2` (no CCU2C carry cells in the output): 9964 LUT4, about the same or lower Fmax than default.

### Why the `abc9` and `retime` columns equal the default column

They are the same netlist. The commands were `synth_ecp5 -abc9 -top ...` and `synth_ecp5 -retime -top ...` against `synth_ecp5 -top ...`. In this yosys (0.70+360, with the local 0.70+post help text as the reference for the option list; the sweep's own log is the evidence below) `synth_ecp5` is only a wrapper of `synth_lattice -family ecp5`, whose help lists `-dff`, `-noccu2`, `-nowidelut`, `-cmp2softlogic` and others but neither `-abc9` nor `-retime`, and whose `map_luts` step is `abc9 -W 300` unconditionally. Both flags are nevertheless accepted without any message (an unknown flag such as `-bogus` stops with "Command syntax error: Unknown option", which I checked on the host's yosys 0.70+post; `-abc9`, `-retime` and both together run to completion) and do nothing:

- the yosys logs of the default, `abc9` and `retime` jobs all contain an `Executing ABC9 pass` and no retiming step, and the word "retime" occurs once in the `retime` log, in the command line;
- after removing the command line and the timing figures, the yosys logs of the default job and its `abc9` and `retime` twins are identical for all 27 part/speed/seed combinations (54 comparisons), and so are nextpnr's utilisation, Fmax and checksum lines, which is why the columns match to the last digit: same input, same seed, same result. (The speed grade and seed change nextpnr only, not the netlist.)

So `abc9` is already the default flow, and `retime` is silently ignored in this yosys. I did not read yosys's source to see how the parser accepts the two names; that they are legacy no-op options is an inference from the help text and the identical logs. The script marks each such job with a note, and a yosys that rejects the flags gives status UNSUPPORTED instead.

### Real ECP5 boards with a speed-grade-8 part

Not established. I found two boards whose retailer listings name a `-8` part, but I could not reach a vendor page, schematic or BOM that states it, so these are leads and not confirmed facts:

- OrangeCrab r0.2 25F (GroupGets): a retailer listing's title reads "OrangeCrab r0d2 25 ... LFE5U-25F-8MG285C" ([tanotis.com listing](https://www.tanotis.com/products/groupgets-llc-orangecrab-r0d2-25-orangecrab-r0d2-25-development-board-orange-crab-lfe5u-25f-8mg285c-ecp5-family-fpga)), which would be speed grade 8 in a csfBGA285 package; the board's own repository says only "ECP5-25F or ECP5-85F FPGA in csfBGA285" with no grade ([orangecrab-hardware](https://github.com/orangecrab-fpga/orangecrab-hardware)). The Farnell/element14 listing of the board did not load for me.
- Lattice ECP5-5G Versa board: a search result for the Arrow listing "LFE5UM5G-45F-VERSA" names LFE5UM5G-45F-8BG381C ([Arrow](https://www.arrow.com/en/products/lfe5um5g-45f-versa-promo/lattice-semiconductor)); I could not open the page, so this is the search snippet only.

For every other ECP5 board (for example Colorlight, ULX3S and similar), the speed grade is unknown here. Two further cautions if either lead is used: the sweep's parts are the non-SERDES `--25k/--45k/--85k` devices in CABGA381, whereas OrangeCrab is csfBGA285 and the Versa device is a SERDES ("UM5G") part whose timing database is separate in Project Trellis; and nextpnr's grade-8 numbers here are a placer estimate. Whether a grade-8 part is the part number actually bought for a given board must be read from that board's BOM.

### What changed in `scripts/dagger_fpga.py` for this sweep

See `syn/fpga/README.md`. Options `--speed`, `--synth`, `--seed`, `--gowin-speed`, `--crit` (and the existing `--parallel`) generate one job per combination; with all defaults the dagger scripts are byte-identical to the fit check above. There is deliberately no option to change the 50 MHz target.
