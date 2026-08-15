#!/usr/bin/env bash
# Coherex - compile and run one simulation directly, without the Python driver.
#
# The regression normally goes through model/run_litmus.py, which also builds
# the programs and judges the result.  This script exists for the case where
# you want to poke at a single run by hand:
#
#   ./sim/run_icarus.sh                                   # defaults
#   ./sim/run_icarus.sh +seed=48879 +maxd=7 +skew=24      # one config
#   ./sim/run_icarus.sh +vcd=1                            # dump waves
#   DEFINES=BUG_S_NO_INV_ON_GETM ./sim/run_icarus.sh      # inject a bug
#
# It does NOT load any program, so the cores run whatever is in their image
# memory (all HALT) unless you pass +prog0=...  Use run_litmus.py for real work.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUILD="$ROOT/sim/build"
mkdir -p "$BUILD"

# Read from sim/sources.txt rather than hand-listing files here: that is the
# same list model/simrun.py builds the regression from, so this script can no
# longer silently compile a different DUT than the one the regression runs.
RTL="$(awk '$1=="RTL"{print $2}' "$ROOT/sim/sources.txt")"
TB="$(awk '$1=="TB"{print $2}' "$ROOT/sim/sources.txt")"

DFLAGS=""
for d in ${DEFINES:-}; do DFLAGS="$DFLAGS -D$d"; done

cd "$ROOT"
iverilog -g2005 -Irtl -o "$BUILD/coherex.vvp" $DFLAGS $RTL $TB
exec vvp "$BUILD/coherex.vvp" "$@"
