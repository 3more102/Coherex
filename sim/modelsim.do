# Coherex - ModelSim/Questa flow with the SVA layer enabled.
#
# The regression runs on Icarus, which has no concurrent assertions.  This
# script compiles and elaborates tb/sva/coherex_sva.sv so the assertion layer is
# at least proven to be valid SystemVerilog.
#
# READ THIS BEFORE TRUSTING A GREEN RUN: on ModelSim ASE 10.5b (the edition
# bundled with Quartus Lite 18.1) vsim prints
#   ** Warning: (vsim-8311) System Verilog assertions are supported only in
#      Questasim
# and the properties are never evaluated.  A passing run here means the SVA
# compiles, NOT that it holds.  Point this script at Questa to actually check
# it; everything below works unchanged.
#
#   vsim -c -do sim/modelsim.do
#   vsim -c -do "set PROG_DIR sim/work/MP_sep; do sim/modelsim.do"
#   vsim -c -do "set DEFS BUG_MI_NO_CANCEL; do sim/modelsim.do"
#
# Variables (set before `do`, or edit the defaults):
#   PROG_DIR   directory holding core0.hex .. core3.hex, as written by
#              model/run_litmus.py.  Run that first to generate one.
#   SEED MAXD SKEW TIMEOUT   the same knobs the Python driver sweeps.
#   DEFS       extra defines, e.g. a bug from the mutation catalog.
#
# DEFS injects a bug from the mutation catalog, which is how you check that a
# property is live rather than vacuous - on an SVA-capable simulator, the
# matching assertion should fail:
#
#   set DEFS BUG_MI_NO_CANCEL     -> ap_r2_cancel
#   set DEFS BUG_SM_NO_DOWNGRADE  -> ap_r1_state, ap_r1_reissue
#   set DEFS BUG_S_NO_INV_ON_GETM -> ap_inv_kills_sharer
#
# Under ASE these produce ERROR lines from tb/bus_protocol_checker.v instead -
# useful, but do not mistake them for assertion failures.

if {![info exists PROG_DIR]} { set PROG_DIR "sim/work/EVICTRACE_set" }
if {![info exists SEED]}     { set SEED    2369 }
if {![info exists MAXD]}     { set MAXD    5 }
if {![info exists SKEW]}     { set SKEW    64 }
if {![info exists TIMEOUT]}  { set TIMEOUT 20000 }
if {![info exists DEFS]}     { set DEFS    "" }

# Must be run from the repo root.  `info script` is not usable to find it:
# under ModelSim it returns the tool's own pref.tcl, not this file, so deriving
# the root from it silently lands in the install directory.
if {![file exists rtl/coherex_defs.vh]} {
    puts "ERROR: run this from the repo root, e.g."
    puts "         cd <coherex> && vsim -c -do sim/modelsim.do"
    quit -code 2
}

if {[file exists work]} { vdel -all -lib work }
vlib work

# Read from sim/sources.txt rather than hand-listing files here: that is the
# same list model/simrun.py builds the regression from and run_icarus.sh now
# reads too, so this flow can no longer silently compile a different DUT than
# the one the regression - and the SVA layer's own claim to be checked against
# the current design - actually runs.
set RTL {}
set TB  {}
set SRC_FH [open "sim/sources.txt" r]
while {[gets $SRC_FH SRC_LINE] >= 0} {
    set SRC_LINE [string trim [lindex [split $SRC_LINE "#"] 0]]
    if {$SRC_LINE eq ""} { continue }
    if {[lindex $SRC_LINE 0] eq "RTL"} { lappend RTL [lindex $SRC_LINE 1] }
    if {[lindex $SRC_LINE 0] eq "TB"}  { lappend TB  [lindex $SRC_LINE 1] }
}
close $SRC_FH

# +define+SVA pulls the assertion module into the testbench; +incdir+rtl finds
# coherex_defs.vh, which every one of these files includes.
set VFLAGS "+incdir+rtl -sv +define+SVA"
foreach d $DEFS { append VFLAGS " +define+$d" }

foreach f $RTL { eval vlog -quiet $VFLAGS $f }
eval vlog -quiet $VFLAGS tb/sva/coherex_sva.sv
foreach f $TB  { eval vlog -quiet $VFLAGS $f }

if {![file exists $PROG_DIR/core0.hex]} {
    puts "ERROR: no program images in $PROG_DIR"
    puts "       run:  cd model && python run_litmus.py -k EVICTRACE"
    quit -code 2
}

# -assertdebug keeps the pass/fail counts per assertion so the report below is
# not just "no failures" but "these properties were actually evaluated".
# -onfinish stop is required, not cosmetic: the testbench ends with $finish,
# which in batch mode terminates vsim outright and would skip every command
# after `run -all` - including the assertion report this flow exists for.
# -assertdebug keeps per-assertion pass/fail counts.
vsim -c -onfinish stop -assertdebug work.tb_cluster \
    +prog0=$PROG_DIR/core0.hex +prog1=$PROG_DIR/core1.hex \
    +prog2=$PROG_DIR/core2.hex +prog3=$PROG_DIR/core3.hex \
    +seed=$SEED +maxd=$MAXD +skew=$SKEW +timeout=$TIMEOUT +cov

run -all

puts "\n---- done ----"
puts "SVA layer: tb/sva/coherex_sva.sv (compiled with +define+SVA)"
if {$DEFS ne ""} {
    puts "injected:  $DEFS"
    puts "expect assertion failures above; a clean run here would mean the"
    puts "assertion layer is not actually watching this defect."
}

quit -f
