# RM_IHPSG13_1P_1024x32_c2_bm_bist

IHP foundry-provided 1024x32 single-port SRAM macro with bit mask and BIST.
Copied from IHP-Open-PDK commit `2bbec755dc67ca3db0261c3d6163e15735d66710`
(`ihp-sg13cmos5l/libs.ref/sg13cmos5l_sram` -> `ihp-sg13g2/libs.ref/sg13g2_sram`),
the revision pinned by `TinyTapeout/tt-gds-action@ihp-cmos5l`.
License: Apache-2.0 (IHP PDK Authors). Physical size 416.64 x 336.46 um.
Simulation models live in `test/models/`.

**Modified views:** `extend_pdn.py` has been applied to the GDS and LEF: the
vertical Metal4 power straps (VDD!, VDDARRAY!, VSS!) are extended 19 um above
the macro's top edge, and VDD! and VSS! also 27 um below its bottom edge (the
VDDARRAY! straps start inside the macro and are extended above only), so that the Metal2/Metal3 power ring in
`src/pdn_cfg.tcl` can be via-connected to them (Tiny Tapeout reserves
TopMetal1 on ihp-sg13cmos5l). Re-copy the files from the PDK before re-running
the script. Approach from Liamolucko/ttihp0p4-sram-test.

## Files, origin and checksums

In the PDK, `ihp-sg13cmos5l/libs.ref/sg13cmos5l_sram` is a symbolic link to
`ihp-sg13g2/libs.ref/sg13g2_sram`; "upstream" below is that directory at the
commit named above. Checked on 2026-11-11 against a checkout at that commit.

| File here | Upstream file | Modified | sha256 of the file here |
|---|---|---|---|
| `RM_IHPSG13_1P_1024x32_c2_bm_bist.gds` | `gds/` same name | yes (`extend_pdn.py`) | `6232c109b0a2ec6509275098fe2180e33ba03125d024e2f00b4446e2a0f7942f` |
| `RM_IHPSG13_1P_1024x32_c2_bm_bist.lef` | `lef/` same name | yes (`extend_pdn.py`) | `bf061a132f1ad86f7df0088d21b84fa427e07ef97a05e1be1e30b316ae44d159` |
| `RM_IHPSG13_1P_1024x32_c2_bm_bist.cdl` | `cdl/` same name | no, byte-identical | `58561ee0e35e4b77191318aa5ac7924e64550d9ae797c9b6d3f35ff25b540302` |
| `..._fast_1p32V_m55C.lib` | `lib/` same name | no, byte-identical | `d9102b5ca8be02e7d4837fde022f1a229f30d899d51a0e67ef09354c95a09adb` |
| `..._slow_1p08V_125C.lib` | `lib/` same name | no, byte-identical | `34497364ed23734a929454b451ee9d209b16923e03b80cba258379069af1908c` |
| `..._typ_1p20V_25C.lib` | `lib/` same name | no, byte-identical | `4eba4f904ad61e1c0dbb78a6b636e486335be19803370048276438e41a0c26d3` |
| `extend_pdn.py` | none: this project's script (approach credited above) | - | - |

The unmodified upstream views the two modified files were made from have
sha256 `4d1178811e3b83a8f6fc85f017fdd8d9b43629f785929ad60dbbaa2a763b96b1`
(GDS) and `b345b6c44defa630a7266fb1ee878b153e4b22b88461aa8216d3883592c18db2`
(LEF). The cell name is the foundry's and is unchanged.

To reproduce the modified views, in an empty directory:

```bash
U=$PDK_ROOT/ihp-sg13g2/libs.ref/sg13g2_sram        # IHP-Open-PDK at 2bbec755
N=RM_IHPSG13_1P_1024x32_c2_bm_bist
cp $U/gds/$N.gds $U/lef/$N.lef path/to/this/directory/extend_pdn.py .
python extend_pdn.py                               # needs the klayout Python module
sha256sum $N.lef                                   # bf061a13..., the LEF here
```

The LEF comes out byte-identical to the one here (klayout 0.29.12 and
0.30.12). The GDS does not, because a GDS file carries its write time, so it
is compared by content: `klayout.db.LayoutDiff().compare()` of the reproduced
GDS and the one here reports them identical (141 cells), and reports the
upstream GDS and the one here as different, as expected.
