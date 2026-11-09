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
