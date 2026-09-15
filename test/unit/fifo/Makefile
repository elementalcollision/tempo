SIM ?= icarus
TOPLEVEL_LANG ?= verilog

TOPLEVEL = tempo_fifo
MODULE   = test_fifo

VERILOG_SOURCES = $(PWD)/../../../src/tempo_fifo.v
COMPILE_ARGS += -I$(PWD)/../../../src

include $(shell cocotb-config --makefiles)/Makefile.sim
