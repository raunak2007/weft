set clock_port __VIRTUAL_CLK__
if { [info exists ::env(CLOCK_PORT)] } {
    set port_count [llength $::env(CLOCK_PORT)]

    if { $port_count == "0" } {
        puts "\[WARNING] No CLOCK_PORT found. A dummy clock will be used."
    } elseif { $port_count != "1" } {
        puts "\[WARNING] Multi-clock files are not currently supported by the base SDC file. Only the first clock will be constrained."
    }

    if { $port_count > "0" } {
        set ::clock_port [lindex $::env(CLOCK_PORT) 0]
    }
}
set port_args [get_ports $clock_port]
puts "\[INFO] Using clock $clock_port…"
create_clock {*}$port_args -name $clock_port -period $::env(CLOCK_PERIOD)

set input_delay_value [expr $::env(CLOCK_PERIOD) * $::env(IO_DELAY_CONSTRAINT) / 100]
set output_delay_value [expr $::env(CLOCK_PERIOD) * $::env(IO_DELAY_CONSTRAINT) / 100]
puts "\[INFO] Setting output delay to: $output_delay_value"
puts "\[INFO] Setting input delay to: $input_delay_value"

set_max_fanout $::env(MAX_FANOUT_CONSTRAINT) [current_design]
if { [info exists ::env(MAX_TRANSITION_CONSTRAINT)] } {
    set_max_transition $::env(MAX_TRANSITION_CONSTRAINT) [current_design]
}
if { [info exists ::env(MAX_CAPACITANCE_CONSTRAINT)] } {
    set_max_capacitance $::env(MAX_CAPACITANCE_CONSTRAINT) [current_design]
} 

set clk_input [get_port $clock_port]
set clk_indx [lsearch [all_inputs] $clk_input]
set all_inputs_wo_clk [lreplace [all_inputs] $clk_indx $clk_indx ""]

#set rst_input [get_port resetn]
#set rst_indx [lsearch [all_inputs] $rst_input]
#set all_inputs_wo_clk_rst [lreplace $all_inputs_wo_clk $rst_indx $rst_indx ""]
set all_inputs_wo_clk_rst $all_inputs_wo_clk

# correct resetn
set clocks [get_clocks $clock_port]

set_input_delay $input_delay_value -clock $clocks $all_inputs_wo_clk_rst
set_output_delay $output_delay_value -clock $clocks [all_outputs]

if { ![info exists ::env(SYNTH_CLK_DRIVING_CELL)] } {
    set ::env(SYNTH_CLK_DRIVING_CELL) $::env(SYNTH_DRIVING_CELL)
}

set_driving_cell \
    -lib_cell [lindex [split $::env(SYNTH_DRIVING_CELL) "/"] 0] \
    -pin [lindex [split $::env(SYNTH_DRIVING_CELL) "/"] 1] \
    $all_inputs_wo_clk_rst

set_driving_cell \
    -lib_cell [lindex [split $::env(SYNTH_CLK_DRIVING_CELL) "/"] 0] \
    -pin [lindex [split $::env(SYNTH_CLK_DRIVING_CELL) "/"] 1] \
    $clk_input

set cap_load [expr $::env(OUTPUT_CAP_LOAD) / 1000.0]
puts "\[INFO] Setting load to: $cap_load"
set_load $cap_load [all_outputs]

puts "\[INFO] Setting clock uncertainty to: $::env(CLOCK_UNCERTAINTY_CONSTRAINT)"
set_clock_uncertainty $::env(CLOCK_UNCERTAINTY_CONSTRAINT) $clocks

puts "\[INFO] Setting clock transition to: $::env(CLOCK_TRANSITION_CONSTRAINT)"
set_clock_transition $::env(CLOCK_TRANSITION_CONSTRAINT) $clocks

puts "\[INFO] Setting timing derate to: $::env(TIME_DERATING_CONSTRAINT)%"
set_timing_derate -early [expr 1-[expr $::env(TIME_DERATING_CONSTRAINT) / 100.0]]
set_timing_derate -late [expr 1+[expr $::env(TIME_DERATING_CONSTRAINT) / 100.0]]

if { [info exists ::env(OPENLANE_SDC_IDEAL_CLOCKS)] && $::env(OPENLANE_SDC_IDEAL_CLOCKS) } {
    unset_propagated_clock [all_clocks]
} else {
    set_propagated_clock [all_clocks]
}


###############################################################################
# Weft additions (everything above is LibreLane's default base.sdc, unchanged)
###############################################################################
# Weft is an FPGA fabric. Its routing can structurally chain every LUT in the chip
# and form thousands of combinational loops, but a real bitstream uses only a few
# LUT levels per clock. Static timing therefore checks the fabric one hop at a time:
#
#   hop = (flop, pad or LUT output) -> routing muxes -> LUT -> weft_cut/A
#
# Each weft_cut buffer (one per BLE, src/weft_ble.v) is cut from the timing graph.
# Its output is a startpoint at time 0 and its input is an endpoint that must be
# reached within WEFT_HOP_NS. Paths from weft_cut/X to flops and pads keep the full
# clock period. The Weft toolchain then checks timing per bitstream by summing the
# hops along a design's longest chain, using delays from this layout's SDF.

# Budget for one fabric hop (flip-flop or cut output -> global and local routing muxes
# -> LUT -> next cut input), checked at every corner. Measured after detailed routing
# (GDS run 50269122075): worst hop ~14 ns at nom_slow_1p08V_125C, ~9 ns at nom_typ.
# 15 ns at the slow corner corresponds to ~10 ns typical. A bitstream whose deepest
# path is d LUTs therefore runs at up to 1 / (d * 15 ns) in the worst case.
set weft_hop_ns 15.0

set weft_cuts [get_cells {*weft_cut}]
puts "\[INFO] Weft: [llength $weft_cuts] fabric timing cut points"
if { [llength $weft_cuts] != 96 } {
    error "Weft: expected 96 weft_cut cells, found [llength $weft_cuts]"
}
set_disable_timing $weft_cuts
# Setup: a hop may start right at the clock edge (input delay 0, as before).
set_input_delay -max 0 -clock $clocks [get_pins {*weft_cut/X}]
# Hold: a real hop never starts at the ideal clock edge. Whatever drives a cut was launched
# by a fabric flip-flop on the same clock tree, then went through its clock-to-Q, at least
# one local input mux and the LUT's own mux tree before reaching the cut. So the earliest
# arrival at a cut output is referenced to the clock as it arrives at a flip-flop (its
# propagated latency), plus a 0.3 ns floor for clock-to-Q and two mux levels. Referencing
# the ideal clock instead (input delay 0, no latency) made every cut fail hold by about
# the clock tree insertion delay and made the router fill the fabric with hold buffers.
set weft_ref_ff [lindex [get_cells -filter "ref_name =~ sg13cmos5l_dfrbpq*" *runrep*] 0]
if { $weft_ref_ff == "" } {
    error "Weft: no run register flip-flop found to reference cut hold timing"
}
set_input_delay -min 0.3 -clock $clocks -reference_pin [get_pins -of_objects $weft_ref_ff -filter "name == CLK"] [get_pins {*weft_cut/X}]
set_output_delay [expr $::env(CLOCK_PERIOD) - $weft_hop_ns] -clock $clocks [get_pins {*weft_cut/A}]

# Configuration memory: the latches only change while the fabric is held in reset
# (run = 0), so nothing is timed through their outputs into the fabric.
set weft_cfg [get_cells -filter "ref_name =~ sg13cmos5l_dlhrq*" *]
puts "\[INFO] Weft: [llength $weft_cfg] configuration latches"
if { [llength $weft_cfg] < 4000 } {
    error "Weft: expected about 4402 configuration latches, found [llength $weft_cfg]"
}
set_false_path -through [get_pins -of_objects $weft_cfg -filter "direction == output"]
