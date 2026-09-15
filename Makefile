# TEMPO top-level developer Makefile.
# See docs/spec/VERIFICATION.md for the full test-layer map (L0-L6) and
# test/README.md for environment variables used by the system tests.
#
#   make lint     verilator --lint-only over src/*.v (L0)
#   make test     system-level cocotb tests (L3), via test/Makefile
#   make unit     per-module cocotb unit tests (L1), test/unit/<module>/
#   make clean    clean sim/lint artifacts everywhere

SRC_DIR  := src
BLACKBOX := $(SRC_DIR)/RM_IHPSG13_1P_1024x32_c2_bm_bist.v
LINT_SOURCES := $(filter-out $(BLACKBOX),$(wildcard $(SRC_DIR)/*.v))

.PHONY: lint test unit clean

lint:
	verilator --lint-only -Wall -I$(SRC_DIR) $(LINT_SOURCES)

test:
	$(MAKE) -C test

# Runs every test/unit/<module>/Makefile that exists yet; a no-op until
# the L1 unit-test directories are populated.
unit:
	@for d in test/unit/*/; do \
		if [ -f "$$d/Makefile" ]; then \
			echo "== unit: $$d =="; \
			$(MAKE) -C "$$d" || exit 1; \
		fi; \
	done

clean:
	$(MAKE) -C test clean
	@for d in test/unit/*/; do \
		if [ -f "$$d/Makefile" ]; then $(MAKE) -C "$$d" clean; fi; \
	done; true
