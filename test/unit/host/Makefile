SIM ?= icarus
TOPLEVEL_LANG ?= verilog

PWD := $(shell pwd)

VERILOG_SOURCES = $(PWD)/tb_host.v $(PWD)/../../../src/tempo_host.v
COMPILE_ARGS += -I$(PWD)/../../../src

TOPLEVEL = tb_host
MODULE   = test_host_basic,test_host_mem,test_host_csr,test_host_fifo

include $(shell cocotb-config --makefiles)/Makefile.sim
