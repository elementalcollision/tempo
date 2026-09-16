# RM_IHPSG13_1P_1024x32_c2_bm_bist

IHP foundry-provided 1024x32 single-port SRAM macro with bit mask and BIST.
Copied from IHP-Open-PDK commit `2bbec755dc67ca3db0261c3d6163e15735d66710`
(`ihp-sg13cmos5l/libs.ref/sg13cmos5l_sram` -> `ihp-sg13g2/libs.ref/sg13g2_sram`),
the revision pinned by `TinyTapeout/tt-gds-action@ihp-cmos5l`.
License: Apache-2.0 (IHP PDK Authors). Physical size 416.64 x 336.46 um.
Simulation models live in `test/models/`.

**Modified views:** `extend_pdn.py` has been applied to the GDS and LEF: the
vertical Metal4 power straps (VDD!, VDDARRAY!, VSS!) are extended 19 um above
the macro's top edge and 27 um below its bottom edge so that the Metal2/Metal3 power ring in
`src/pdn_cfg.tcl` can be via-connected to them (Tiny Tapeout reserves
TopMetal1 on ihp-sg13cmos5l). Re-copy the files from the PDK before re-running
the script. Approach from Liamolucko/ttihp0p4-sram-test.
