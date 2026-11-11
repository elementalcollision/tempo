SIM ?= icarus
TOPLEVEL_LANG ?= verilog

VERILOG_SOURCES = $(PWD)/../../../src/tempo_ser.v
VERILOG_SOURCES += $(PWD)/../../../src/tempo_ser_block.v
VERILOG_SOURCES += $(PWD)/tb_ser.v
COMPILE_ARGS += -I$(PWD)/../../../src

TOPLEVEL = tb_ser
MODULE   = test_tx_nrz,test_tx_manchester,test_rx_timeline,test_clocked,test_master,test_misc,test_late_start,test_below_floor

export PYTHONPATH := $(PWD):$(PYTHONPATH)

include $(shell cocotb-config --makefiles)/Makefile.sim
