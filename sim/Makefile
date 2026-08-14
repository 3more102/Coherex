#============================================================================
# Coherex - regression entry points.
#
# Every target below is a layer of the verification, in the order they are
# meant to be trusted.  `make all` runs the whole thing and is what CI runs.
#
#   make encodings  cross-check the RTL `defines against mesi_spec.py - runs
#                   first because a drifted encoding makes every layer below
#                   it pass while checking the wrong thing
#   make model      Layer 0 - exhaustive protocol model check (no RTL, no
#                   simulator; pure Python BFS over the state space)
#   make selftest   the SC oracle checking itself against known litmus results
#   make litmus     Layer 2 - the RTL regression judged by the oracle
#   make cov        the functional coverage report for the last regression
#   make mutate     Layer 3 - mutation qualification of the environment
#   make smoke      a fast subset, for "did I just break the build"
#
# Run from the repo root or from sim/; both work.
#============================================================================
ROOT   := $(patsubst %/,%,$(dir $(abspath $(lastword $(MAKEFILE_LIST)))))/..
MODEL  := $(ROOT)/model
# Prefer python3: a WSL/Linux box typically has only `python3`, while a Windows
# Python install typically has only `python`, and this flow is routinely run
# from both.
PY     ?= $(shell command -v python3 2>/dev/null || command -v python 2>/dev/null || echo python)

# Passed through to the litmus driver: make litmus JOBS=16 RAND=40
JOBS   ?= 8
RAND   ?= 12

.PHONY: all encodings model selftest litmus cov mutate smoke clean

all: encodings model selftest litmus cov mutate

encodings:
	@echo "== RTL / model encoding cross-check =="
	@cd $(MODEL) && $(PY) check_encodings.py

model:
	@echo "== Layer 0: exhaustive protocol model check =="
	@cd $(MODEL) && $(PY) mesi_model_check.py

selftest:
	@echo "== SC oracle self-test =="
	@cd $(MODEL) && $(PY) sc_oracle.py

litmus:
	@echo "== Layer 2: litmus regression =="
	@cd $(MODEL) && $(PY) run_litmus.py -r $(RAND) -j $(JOBS)

cov:
	@echo "== Functional coverage =="
	@cd $(MODEL) && $(PY) coverage.py

mutate:
	@echo "== Layer 3: mutation qualification =="
	@cd $(MODEL) && $(PY) mutate.py -j $(JOBS)

# Enough to catch a broken build or an obviously broken protocol, in seconds
# rather than minutes.  Not a substitute for `make litmus`.
smoke:
	@cd $(MODEL) && $(PY) run_litmus.py -k MP -j $(JOBS) -c 4
	@cd $(MODEL) && $(PY) run_litmus.py -k IRIW -j $(JOBS) -c 4

clean:
	@rm -rf $(ROOT)/sim/build $(ROOT)/sim/work
	@rm -rf $(MODEL)/__pycache__
	@echo "cleaned build products (results/ kept)"
