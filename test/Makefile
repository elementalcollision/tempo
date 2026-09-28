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
NO_DUMP_SUFFIX :=
ifeq ($(NO_DUMP),yes)
COMPILE_ARGS += -DNO_DUMP
NO_DUMP_SUFFIX := _nodump
endif

ifneq ($(GATES),yes)

# --- RTL simulation ----------------------------------------------------
SIM_BUILD := sim_build/rtl$(NO_DUMP_SUFFIX)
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
endif

else

# --- Gate-level simulation (TT gl_test flow) ----------------------------
SIM_BUILD := sim_build/gl$(NO_DUMP_SUFFIX)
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

# Allow sharing tempo_defs.vh between design and testbench via `include`.
COMPILE_ARGS += -I$(SRC_DIR)

VERILOG_SOURCES += $(TEST_DIR)/tb.v

include $(shell cocotb-config --makefiles)/Makefile.sim

clean::
	rm -rf sim_build
	rm -rf __pycache__ system/__pycache__ tempo_tb/__pycache__ tempo_tb/models/__pycache__
	rm -rf tempo_tb/tests/__pycache__ tempo_tb/tests/.pytest_cache
	rm -f tb.fst results.xml
	rm -f system/expect/*.actual
