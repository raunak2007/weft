#!/bin/bash
# Quick area estimate: synthesize to the IHP CMOS5L std-cell library.
# usage: scripts/area.sh <liberty> <top> files...
LIB=$1; TOP=$2; shift 2
yosys -q -p "read_verilog $*; synth -top $TOP -flatten; dfflibmap -liberty $LIB; abc -liberty $LIB -D 16000; opt_clean; stat -liberty $LIB" 2>&1 | grep -E "Chip area|cells$|^ +[0-9]+ +[0-9.E+]+ +cells" | tail -3
