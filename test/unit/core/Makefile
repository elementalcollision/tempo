SIM ?= icarus
TOPLEVEL_LANG ?= verilog

PWD := $(shell pwd)
SRC_DIR := $(PWD)/../../../src

VERILOG_SOURCES  = $(SRC_DIR)/tempo_alu.v
VERILOG_SOURCES += $(SRC_DIR)/tempo_arb.v
VERILOG_SOURCES += $(SRC_DIR)/tempo_mem.v
VERILOG_SOURCES += $(SRC_DIR)/tempo_core.v
VERILOG_SOURCES += $(PWD)/unit_stub.v
VERILOG_SOURCES += $(PWD)/tb_core.v

TOPLEVEL = tb_core
COCOTB_TEST_MODULES = test_isa,test_system

COMPILE_ARGS += -I$(SRC_DIR)

include $(shell cocotb-config --makefiles)/Makefile.sim
