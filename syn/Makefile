# syn/Makefile - TEMPO synthesis/lint/FPGA convenience targets.
#
# There was no root Makefile in this project when these were added, so they
# live here instead of being appended to one - see syn/README.md. Run with
# `make -C syn <target>` from anywhere, or `cd syn && make <target>`.
#
# Every target is a thin wrapper around a script that also runs standalone;
# see that script's header comment (or syn/README.md) for the environment
# variables it reads (TOP, SRC_OVERRIDE, TEMPO_MEM_IHP, LIB, ...).

SHELL := /bin/bash
PYTHON ?= $(shell [ -x ../.venv/bin/python ] && echo ../.venv/bin/python || echo python3)

.PHONY: syn area lint fpga dummy dummy-fpga clean help

help:
	@echo "targets: syn area lint fpga dummy dummy-fpga clean"

## Run Yosys ASIC synthesis (TOP/SRC_OVERRIDE/TEMPO_MEM_IHP env-overridable).
syn:
	./synth_cmos5l.sh

## Render syn/out/stat.json into syn/out/area.md.
area:
	$(PYTHON) report.py

## Verilator lint of whatever RTL currently exists.
lint:
	./lint.sh

## Build an ICE40UP5K bitstream via the tt_fpga_top wrapper.
fpga:
	./fpga/build_ice40.sh

## Prove synth_cmos5l.sh + report.py work end to end on a small design that
## does not depend on any not-yet-written TEMPO RTL.
dummy:
	TOP=dummy_top SRC_OVERRIDE=syn/dummy/dummy_top.v ./synth_cmos5l.sh
	$(PYTHON) report.py --top dummy_top

## Same, but through the FPGA flow.
dummy-fpga:
	TOP_MODULE=dummy_top SRC_OVERRIDE=syn/dummy/dummy_top.v ./fpga/build_ice40.sh

clean:
	rm -rf out/*.v out/*.json out/*.log out/*.ys out/area.md out/top_module.txt
	rm -rf fpga/build
