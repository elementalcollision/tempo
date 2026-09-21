# Custom PDN configuration for SRAM macro integration on sg13cmos5l.
#
# Partially derived from
# https://github.com/urish/ttihp-sram-test/blob/main/src/pdn_cfg.tcl.
#
# This file SHOULD work with all IHP SRAM macros (after rotation and patching
# with extend_pdn.py, although the rotation should be fixable), but was only
# tested with RM_IHPSG13_1P_1024x8_c2_bm_bist as of March 2026.
#
# TODO: bring up to date with changes made to LibreLane 3's default
# configuration (if any).

source $::env(SCRIPTS_DIR)/openroad/common/set_global_connections.tcl
set_global_connections

set secondary []
foreach vdd $::env(VDD_NETS) gnd $::env(GND_NETS) {
    if { $vdd != $::env(VDD_NET)} {
        lappend secondary $vdd
        set db_net [[ord::get_db_block] findNet $vdd]
        if {$db_net == "NULL"} {
            set net [odb::dbNet_create [ord::get_db_block] $vdd]
            $net setSpecial
            $net setSigType "POWER"
        }
    }
    if { $gnd != $::env(GND_NET)} {
        lappend secondary $gnd
        set db_net [[ord::get_db_block] findNet $gnd]
        if {$db_net == "NULL"} {
            set net [odb::dbNet_create [ord::get_db_block] $gnd]
            $net setSpecial
            $net setSigType "GROUND"
        }
    }
}

set_voltage_domain -name CORE -power $::env(VDD_NET) -ground $::env(GND_NET) \
    -secondary_power $secondary

# STDCELL grid exports Metal4 (Vertical) ONLY
define_pdn_grid \
    -name stdcell_grid \
    -starts_with POWER \
    -voltage_domain CORE \
    -pins "$::env(PDN_VERTICAL_LAYER)"

# Vertical stripes (Metal4) -- HEDGE OPTION C ("no stripes over the macro").
#
# Tiny Tapeout's precheck Pin check requires every Metal4 VPWR/VGND pin
# rectangle to reach within 10 um of both the top and the bottom tile edge.
# The stdcell_grid exports every Metal4 shape as a pin (-pins above), and a
# stripe that crosses the SRAM's x-range has to be cut around the macro's own
# Metal4 (its straps, horizontal in orientation E), leaving two half-stripe
# pins that each fail the check. So no stripe is drawn in the macro column:
#   * the regular pitch/offset stripes are kept only west of the column
#     (-number_of_straps), at exactly the positions they had before;
#   * the next on-grid pairs east of the column are kept if any fit, else one
#     extra pair is centred in the strip between the column and the core edge
#     (it feeds the short rows east of the macro, which the pdngen channel
#     repair fed before with two partial-height, hence failing, straps);
#   * the rows above and below the macro are fed along their Metal1 rails from
#     the nearest full-height stripes on both sides;
#   * the macro ring is fed through the Metal1 rails under its west Metal2
#     sides (Metal1-Metal2 connect in the macro grid, below), because it no
#     longer has half-stripes landing on its Metal3 sides.
# Every stripe drawn here is therefore full height and a valid TT power pin.
set _tt_blk  [ord::get_db_block]
set _tt_dbu  [$_tt_blk getDbUnitsPerMicron]
set _tt_core [$_tt_blk getCoreArea]
set _tt_cx0  [expr {double([$_tt_core xMin]) / $_tt_dbu}]
set _tt_cx1  [expr {double([$_tt_core xMax]) / $_tt_dbu}]
set _tt_w    $::env(PDN_VWIDTH)
set _tt_s    $::env(PDN_VSPACING)
set _tt_p    $::env(PDN_VPITCH)
set _tt_o    $::env(PDN_VOFFSET)
set _tt_halo [expr {max($::env(PDN_HORIZONTAL_HALO), $::env(PDN_VERTICAL_HALO))}]
set _tt_sp   [expr {double([[[ord::get_db_tech] findLayer $::env(PDN_VERTICAL_LAYER)] getSpacing]) / $_tt_dbu}]
set _tt_margin 1.0
# keep-out column: every block instance's body (bloated by the PDN halo, as
# pdngen bloats instance obstructions) and all of its pin shapes (the straps
# extended by extend_pdn.py), plus Metal4 spacing and a margin
set _tt_k0 1e30
set _tt_k1 -1e30
foreach _tt_inst [$_tt_blk getInsts] {
    if { ![[$_tt_inst getMaster] isBlock] } { continue }
    set _tt_bb [$_tt_inst getBBox]
    set _tt_k0 [expr {min($_tt_k0, double([$_tt_bb xMin]) / $_tt_dbu - $_tt_halo - $_tt_sp - $_tt_margin)}]
    set _tt_k1 [expr {max($_tt_k1, double([$_tt_bb xMax]) / $_tt_dbu + $_tt_halo + $_tt_sp + $_tt_margin)}]
    foreach _tt_it [$_tt_inst getITerms] {
        set _tt_ib [$_tt_it getBBox]
        if { [$_tt_ib xMin] >= [$_tt_ib xMax] } { continue }
        set _tt_k0 [expr {min($_tt_k0, double([$_tt_ib xMin]) / $_tt_dbu - $_tt_sp - $_tt_margin)}]
        set _tt_k1 [expr {max($_tt_k1, double([$_tt_ib xMax]) / $_tt_dbu + $_tt_sp + $_tt_margin)}]
    }
}
# pair k spans [x0 + o + p*k - w/2, x0 + o + p*k + s + 3w/2] (POWER first)
proc _tt_pair_l {k} { upvar 1 _tt_cx0 x0 _tt_o o _tt_p p _tt_w w; return [expr {$x0 + $o + $p * $k - $w / 2.0}] }
proc _tt_pair_r {k} { upvar 1 _tt_cx0 x0 _tt_o o _tt_p p _tt_w w _tt_s s; return [expr {$x0 + $o + $p * $k + $s + 1.5 * $w}] }
if { $_tt_k0 > $_tt_k1 } {
    # no macro: the template's regular grid
    set _tt_nwest [expr {int(floor(($_tt_cx1 - [_tt_pair_r 0]) / $_tt_p)) + 1}]
    set _tt_k0 $_tt_cx1
    set _tt_k1 $_tt_cx1
} else {
    set _tt_nwest 0
    while { [_tt_pair_r $_tt_nwest] < $_tt_k0 } { incr _tt_nwest }
}
set _tt_east_first -1
set _tt_neast 0
for {set _tt_k $_tt_nwest} {[_tt_pair_r $_tt_k] <= $_tt_cx1} {incr _tt_k} {
    if { [_tt_pair_l $_tt_k] > $_tt_k1 } {
        if { $_tt_east_first < 0 } { set _tt_east_first $_tt_k }
        incr _tt_neast
    }
}
puts "\[INFO TT-HEDGE\] macro keep-out column x [format %.3f $_tt_k0] .. [format %.3f $_tt_k1] um; core x [format %.3f $_tt_cx0] .. [format %.3f $_tt_cx1]"
if { $_tt_nwest > 0 } {
    puts "\[INFO TT-HEDGE\] $_tt_nwest regular stripe pairs west of the column (last pair x [format %.3f [_tt_pair_l [expr {$_tt_nwest - 1}]]] .. [format %.3f [_tt_pair_r [expr {$_tt_nwest - 1}]]])"
    add_pdn_stripe \
        -grid stdcell_grid \
        -layer $::env(PDN_VERTICAL_LAYER) \
        -width $::env(PDN_VWIDTH) \
        -pitch $::env(PDN_VPITCH) \
        -offset $::env(PDN_VOFFSET) \
        -spacing $::env(PDN_VSPACING) \
        -number_of_straps $_tt_nwest \
        -starts_with POWER -extend_to_core_ring
}
if { $_tt_neast > 0 } {
    set _tt_eoff [expr {$_tt_o + $_tt_p * $_tt_east_first}]
    puts "\[INFO TT-HEDGE\] $_tt_neast regular stripe pairs east of the column (offset $_tt_eoff)"
    add_pdn_stripe \
        -grid stdcell_grid \
        -layer $::env(PDN_VERTICAL_LAYER) \
        -width $::env(PDN_VWIDTH) \
        -pitch $::env(PDN_VPITCH) \
        -offset $_tt_eoff \
        -spacing $::env(PDN_VSPACING) \
        -number_of_straps $_tt_neast \
        -starts_with POWER -extend_to_core_ring
} elseif { $_tt_k1 < $_tt_cx1 } {
    set _tt_pw [expr {2 * $_tt_w + $_tt_s}]
    if { $_tt_cx1 - $_tt_k1 < $_tt_pw } {
        error "TT-HEDGE: no room for a stripe pair between the macro column (x <= $_tt_k1) and the core edge ($_tt_cx1)"
    }
    # centre the pair in [k1, cx1]; offset is the POWER stripe's centre - core x0
    set _tt_l [expr {$_tt_k1 + ($_tt_cx1 - $_tt_k1 - $_tt_pw) / 2.0}]
    set _tt_eoff [expr {round(($_tt_l + $_tt_w / 2.0 - $_tt_cx0) * 100.0) / 100.0}]
    puts "\[INFO TT-HEDGE\] one extra stripe pair east of the column (offset $_tt_eoff, pair x [format %.3f [expr {$_tt_cx0 + $_tt_eoff - $_tt_w / 2.0}]] .. [format %.3f [expr {$_tt_cx0 + $_tt_eoff + $_tt_s + 1.5 * $_tt_w}]])"
    add_pdn_stripe \
        -grid stdcell_grid \
        -layer $::env(PDN_VERTICAL_LAYER) \
        -width $::env(PDN_VWIDTH) \
        -pitch $::env(PDN_VPITCH) \
        -offset $_tt_eoff \
        -spacing $::env(PDN_VSPACING) \
        -number_of_straps 1 \
        -starts_with POWER -extend_to_core_ring
}

# Standard cell rails on Metal1
if { $::env(PDN_ENABLE_RAILS) == 1 } {
    add_pdn_stripe \
        -grid stdcell_grid \
        -layer $::env(PDN_RAIL_LAYER) \
        -width $::env(PDN_RAIL_WIDTH) \
        -followpins

    add_pdn_connect \
        -grid stdcell_grid \
        -layers "$::env(PDN_RAIL_LAYER) $::env(PDN_VERTICAL_LAYER)"
}

# SRAM macro grid & connections
define_pdn_grid \
    -macro \
    -default \
    -name macro \
    -starts_with POWER \
    -halo "$::env(PDN_HORIZONTAL_HALO) $::env(PDN_VERTICAL_HALO)"

# openroad doesn't like connecting power straps to rings on the same layer, even if the layer on the side the strap is touching is different, so avoid using Metal4.
# Offsets are {left bottom right top} from the macro boundary. The west side
# is 19 um (others 11 um): the macro is placed rotated (orientation E) so that
# its pin edge -- all 716 signal pins are on the macro's own bottom edge --
# faces west, and the Metal3 tracks between the ring and the macro on that
# side are the pin fan-in channel (an 11 um channel was ~90% full and left a
# persistent short). The macro's Metal4 straps are extended 27 um beyond that
# edge (extend_pdn.py) so they still cross this ring.
add_pdn_ring \
    -grid macro \
    -layers "Metal2 Metal3" \
    -spacings "$::env(PDN_HSPACING) $::env(PDN_VSPACING)" \
    -widths "$::env(PDN_HWIDTH) $::env(PDN_VWIDTH)" \
    -core_offsets {19 11 11 11} \
    -add_connect

add_pdn_connect \
    -grid macro \
    -layers "Metal3 Metal4"

add_pdn_connect \
    -grid macro \
    -layers "Metal2 Metal4"

# HEDGE OPTION C: with no stripe crossing the macro column, the ring would
# float. Its west Metal2 sides lie over the standard-cell rows west of the
# macro, so drop Via1 onto the same-net Metal1 rails there; the rails carry
# the SRAM current ~20 um west to the nearest full-height stripe pair.
add_pdn_connect \
    -grid macro \
    -layers "$::env(PDN_RAIL_LAYER) Metal2"
