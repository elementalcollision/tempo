# TEMPO system-test Makefile -- Tiny Tapeout template style (cocotb 2.0.1 /
# Icarus Verilog). See test/README.md for the full variable reference.
#
#   make                 RTL sim, generic memory (tempo_mem IMPL="generic")
#   make MEM=ihp         RTL sim against the behavioural IHP SRAM macro
#   make GATES=yes       gate-level sim (TT gl_test flow) against
#                        $(PDK_ROOT)/ihp-sg13cmos5l and gate_level_netlist.v
#
# `make -C test` (this Makefile) must work from the repo root; see the
# top-level Makefile's `test` target.

SIM ?= icarus
TOPLEVEL_LANG ?= verilog

TEST_DIR := $(PWD)
SRC_DIR  := $(PWD)/../src

# Make test/tempo_tb (the harness package) and test/system (test_system.py,
# enc_min.py) importable regardless of where `make` was invoked from.
export PYTHONPATH := $(TEST_DIR)/system:$(TEST_DIR):$(PYTHONPATH)

COCOTB_TOPLEVEL = tb
COCOTB_TEST_MODULES = test_system

# cocotb 2.0.1 sets up its native GPI log filter only when GPI_LOG_LEVEL is
# set; left unset, every GPI debug message is still formatted and handed to
# Python before being dropped. INFO keeps the log output as it was and takes
# about 5-9% of the instructions out of an Icarus run.
export GPI_LOG_LEVEL ?= INFO

# make SHORTCUTS=no runs the harness as it was before the speed-ups of
# 3d3ec56: cocotb's Python clock, no GPI log filter, every uio_in write
# made even when unchanged, and the 1 ns settle wait in RTL as well as at
# gate level. make SPI_LOAD=yes makes SpiHost(backdoor=True) load over SPI
# as well. Both exist to re-record the equivalence evidence (test/README.md,
# "Proving a harness or simulator change") and change only the Python side,
# so they share the build directory.
ifeq ($(SHORTCUTS),no)
unexport GPI_LOG_LEVEL
export TEMPO_TB_NO_SHORTCUTS := 1
endif
ifeq ($(SPI_LOAD),yes)
export TEMPO_SPI_LOAD := 1
endif

# Mirrors info.yaml's source_files, minus RM_IHPSG13_1P_1024x32_c2_bm_bist.v:
# that blackbox stub is synthesis-only ("(* blackbox *)", see its header) and
# is not simulatable; the MEM=ihp variant below substitutes the behavioural
# model instead. GATES=yes doesn't use this list at all (it simulates the
# post-synthesis gate-level netlist).
PROJECT_SOURCES = \
	tt_um_elementalcollision_tempo.v \
	tempo_top.v \
	tempo_core.v \
	tempo_alu.v \
	tempo_arb.v \
	tempo_mem.v \
	tempo_tio.v \
	tempo_ser.v \
	tempo_ser_block.v \
	tempo_crc.v \
	tempo_crc_block.v \
	tempo_sys.v \
	tempo_host.v \
	tempo_fifo.v

# make NO_DUMP=yes skips tb.v's $dumpvars (test/tb.v's own note on why): a
# full-hierarchy FST of the gate-level netlist can grow unboundedly on a
# long GATES=yes run without changing whether the test passes or fails.
# cocotb's Icarus makefile keys sim.vvp's rebuild only on the Verilog
# sources, never on COMPILE_ARGS, so toggling NO_DUMP against an existing
# $(SIM_BUILD) directory would silently reuse the old binary (the dump
# either comes back or a debug run gets none, `docs/USB_BRINGUP.md`
# "Running the acceptance tests"). NO_DUMP_SUFFIX keeps its own build
# directory instead, so switching it always forces a real rebuild.
# SIM=verilator: tb.v's dump block has a `#1` delay (Verilator would then want
# --timing) and Verilator writes no waves without --trace anyway, so a
# Verilator build is always a NO_DUMP build; its own build directory suffix
# keeps it apart from Icarus's. Verilator is RTL-only here: GATES=yes stays on
# Icarus, whose 4-state X handling and 50 ps flop model gate-level runs need.
VLT_PUBLIC ?= tb
SIM_SUFFIX :=
ifeq ($(SIM),verilator)
ifeq ($(GATES),yes)
$(error SIM=verilator is RTL-only; run GATES=yes on Icarus)
endif
override NO_DUMP := yes
SIM_SUFFIX := _vlt
ifneq ($(VLT_SEED),)
SIM_SUFFIX := $(SIM_SUFFIX)_xrand
endif
ifneq ($(VLT_PUBLIC),tb)
SIM_SUFFIX := $(SIM_SUFFIX)_puball
endif
endif

# MEM=ihp compiles a different memory in (-DTEMPO_MEM_IHP), so it gets its
# own build directory too; sharing one would let a later plain `make` reuse
# the IHP binary without TEMPO_MEM_IHP set.
MEM_SUFFIX :=
ifeq ($(MEM),ihp)
MEM_SUFFIX := _ihp
endif

NO_DUMP_SUFFIX :=
ifeq ($(NO_DUMP),yes)
COMPILE_ARGS += -DNO_DUMP
NO_DUMP_SUFFIX := _nodump
endif

# make REC=yes compiles tb.v's equivalence recorder (TEMPO_REC) in, with its
# own build directory for the same reason as NO_DUMP. REC_PREFIX names the
# log files (an absolute prefix keeps parallel runs apart); compare two runs
# with scripts/sim_equiv/compare.py.
REC_SUFFIX :=
ifeq ($(REC),yes)
COMPILE_ARGS += -DTEMPO_REC
REC_SUFFIX := _rec
REC_PREFIX ?= $(TEST_DIR)/rec
override COCOTB_PLUSARGS += +rec=$(REC_PREFIX)
endif

ifneq ($(GATES),yes)

# --- RTL simulation ----------------------------------------------------
SIM_BUILD := sim_build/rtl$(MEM_SUFFIX)$(NO_DUMP_SUFFIX)$(REC_SUFFIX)$(SIM_SUFFIX)
VERILOG_SOURCES += $(addprefix $(SRC_DIR)/,$(PROJECT_SOURCES))

ifeq ($(MEM),ihp)
# Simulate tempo_mem's IMPL="ihp" path against the behavioural IHP SRAM
# macro (test/models/) instead of letting tempo_mem fall back to its
# generic `reg [31:0] mem[]` array. -DFUNCTIONAL selects the macro
# wrapper's plain (non-SDF-timing-checked) instantiation of the
# behavioural core -- see test/models/RM_IHPSG13_1P_1024x32_c2_bm_bist.v.
COMPILE_ARGS += -DTEMPO_MEM_IHP -DFUNCTIONAL
VERILOG_SOURCES += $(TEST_DIR)/models/RM_IHPSG13_1P_core_behavioral_bm_bist.v
VERILOG_SOURCES += $(TEST_DIR)/models/RM_IHPSG13_1P_1024x32_c2_bm_bist.v
# tells SpiHost(backdoor=True) there is no generic RTL array to preload
export TEMPO_MEM_IHP := 1
endif

else

# --- Gate-level simulation (TT gl_test flow) ----------------------------
SIM_BUILD := sim_build/gl$(NO_DUMP_SUFFIX)$(REC_SUFFIX)
COMPILE_ARGS += -DGL_TEST
COMPILE_ARGS += -DFUNCTIONAL
COMPILE_ARGS += -DUSE_POWER_PINS
COMPILE_ARGS += -DSIM
COMPILE_ARGS += -DUNIT_DELAY=#1
VERILOG_SOURCES += $(PDK_ROOT)/ihp-sg13cmos5l/libs.ref/sg13cmos5l_io/verilog/sg13cmos5l_io.v
VERILOG_SOURCES += $(PDK_ROOT)/ihp-sg13cmos5l/libs.ref/sg13cmos5l_stdcell/verilog/sg13cmos5l_udp.v
# The cell models are zero-delay (their specify blocks are (0,0) and they ignore
# UNIT_DELAY); a zero-delay flat netlist races in delta cycles between the clock
# tree and flop-to-flop paths. test/models/gl/ is the same file with a 50 ps
# clock-to-Q on every flop/latch UDP, which removes the race (GL_ZERO_DELAY=1
# selects the unmodified PDK models).
ifeq ($(GL_ZERO_DELAY),1)
VERILOG_SOURCES += $(PDK_ROOT)/ihp-sg13cmos5l/libs.ref/sg13cmos5l_stdcell/verilog/sg13cmos5l_stdcell.v
else
VERILOG_SOURCES += $(TEST_DIR)/models/gl/sg13cmos5l_stdcell_gl.v
endif
# the SRAM macro is a blackbox in the netlist: simulate its behavioural model
VERILOG_SOURCES += $(TEST_DIR)/models/RM_IHPSG13_1P_core_behavioral_bm_bist.v
VERILOG_SOURCES += $(TEST_DIR)/models/RM_IHPSG13_1P_1024x32_c2_bm_bist.v

# copied in by the GDS action workflow (or by hand for a local gl_test run)
VERILOG_SOURCES += $(TEST_DIR)/gate_level_netlist.v
# tells the tests' boot() to X-initialise the flops (tempo_tb/gl_init.py)
export TEMPO_GL_NETLIST := $(TEST_DIR)/gate_level_netlist.v


endif

# --- Verilator (make SIM=verilator; cocotb 2.0.1 needs Verilator >= 5.036) ----
# cocotb's Makefile.verilator passes --public-flat-rw (every signal public),
# which costs some speed (5-10% here) and trips SPLITVAR/UNOPTFLAT on
# tempo_tio.v's split_var pout_stage[]. The system tests touch only tb's ports
# and the memory array SpiHost(backdoor=True) preloads, so test/verilator.vlt
# publishes just those (VLT_PUBLIC=all keeps cocotb's default, for anything
# that reaches further into dut.user_project, and then needs -Wno-fatal in
# VLT_WARN). Verilator is 2-state: VLT_SEED=<n> randomises the power-on state
# of every flop (with that seed) instead of zeroing it, to recover some of
# the uninitialised-state coverage Icarus's X gives; tempo_mem's array keeps
# its simulation zero-fill (src/tempo_mem.v).
ifeq ($(SIM),verilator)
ifeq ($(VLT_PUBLIC),tb)
VERILOG_SOURCES += $(TEST_DIR)/verilator.vlt
endif
ifeq ($(MEM),ihp)
# the behavioural SRAM model's `#` delays; irrelevant to a cycle-based run
COMPILE_ARGS += --no-timing -Wno-STMTDLY
endif
ifneq ($(VLT_SEED),)
COMPILE_ARGS += --x-assign unique --x-initial unique
override COCOTB_PLUSARGS += +verilator+rand+reset+2 +verilator+seed+$(VLT_SEED)
endif
COMPILE_ARGS += $(VLT_WARN) $(VLT_ARGS)
BUILD_ARGS   += $(VLT_BUILD)
endif

# Allow sharing tempo_defs.vh between design and testbench via `include`.
COMPILE_ARGS += -I$(SRC_DIR)

VERILOG_SOURCES += $(TEST_DIR)/tb.v

include $(shell cocotb-config --makefiles)/Makefile.sim

ifeq ($(SIM)/$(VLT_PUBLIC),verilator/tb)
# (recipes expand lazily, so this reaches the verilator command line)
COMPILE_ARGS := $(filter-out --public-flat-rw,$(COMPILE_ARGS))
endif

clean::
	rm -rf sim_build
	rm -rf __pycache__ system/__pycache__ tempo_tb/__pycache__ tempo_tb/models/__pycache__
	rm -rf tempo_tb/tests/__pycache__ tempo_tb/tests/.pytest_cache
	rm -f tb.fst results.xml
	rm -f system/expect/*.actual
