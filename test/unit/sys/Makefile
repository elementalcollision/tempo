SIM ?= icarus
TOPLEVEL_LANG ?= verilog

TOPLEVEL = tempo_sys
MODULE   = test_sys

VERILOG_SOURCES = $(PWD)/../../../src/tempo_fifo.v $(PWD)/../../../src/tempo_sys.v
COMPILE_ARGS += -I$(PWD)/../../../src

include $(shell cocotb-config --makefiles)/Makefile.sim
