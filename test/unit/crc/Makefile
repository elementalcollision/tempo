SIM ?= icarus
TOPLEVEL_LANG ?= verilog

TOPLEVEL = tempo_crc_block
MODULE   = test_crc

VERILOG_SOURCES = $(PWD)/../../../src/tempo_crc.v $(PWD)/../../../src/tempo_crc_block.v
COMPILE_ARGS += -I$(PWD)/../../../src

include $(shell cocotb-config --makefiles)/Makefile.sim
