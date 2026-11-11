SIM ?= icarus
TOPLEVEL_LANG ?= verilog

# The Tiny Tapeout wrapper, with the whole design under it (the same list as
# test/Makefile's PROJECT_SOURCES): the reset synchronizer lives in the wrapper.
TOPLEVEL = tt_um_elementalcollision_tempo
MODULE   = test_top_reset

SRC = $(PWD)/../../../src
VERILOG_SOURCES = $(addprefix $(SRC)/, \
	tt_um_elementalcollision_tempo.v tempo_top.v tempo_core.v tempo_alu.v tempo_arb.v \
	tempo_mem.v tempo_tio.v tempo_ser.v tempo_ser_block.v tempo_crc.v tempo_crc_block.v \
	tempo_sys.v tempo_host.v tempo_fifo.v)
COMPILE_ARGS += -I$(SRC)

include $(shell cocotb-config --makefiles)/Makefile.sim
