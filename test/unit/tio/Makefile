SIM ?= icarus
TOPLEVEL_LANG ?= verilog

VERILOG_SOURCES = $(PWD)/../../../src/tempo_tio.v
COMPILE_ARGS   += -I$(PWD)/../../../src

TOPLEVEL = tempo_tio
MODULE   = test_time,test_pins,test_waitt,test_outt,test_int,test_watch,test_misc,test_late,test_serpins

export PYTHONPATH := $(PWD):$(PYTHONPATH)

include $(shell cocotb-config --makefiles)/Makefile.sim
