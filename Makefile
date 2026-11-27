# Billwarden — Makefile
# Everything runs offline, stdlib only, zero keys. `make demo` is the
# judge's entrypoint: fresh clone -> pip install -> make demo.

PYTHON ?= python3
export PYTHONPATH := src
PYTEST ?= python3 -m pytest

.PHONY: demo test reliability lint fresh-clone watch kill verify-trace help

help:  ## Show targets.
	@grep -E '^[a-z-]+:.*?## ' $(MAKEFILE_LIST) | sed 's/:.*## / — /'

demo:  ## One unattended run on the bundled fixtures (offline, no keys).
	@if grep -q -v -e '^\s*#' -e '^\s*$$' requirements.txt; then \
		$(PYTHON) -m pip install --user -r requirements.txt || $(PYTHON) -m pip install --user --break-system-packages -r requirements.txt; \
	fi
	PYTHONPATH=src $(PYTHON) -m billwarden demo

test:  ## Full test suite (pytest if installed, else stdlib unittest).
	@if $(PYTEST) --version >/dev/null 2>&1; then \
		$(PYTEST) -q tests/; \
	else \
		$(PYTHON) -m unittest discover -s tests -v; \
	fi

reliability:  ## N=50 harness -> RELIABILITY.md (see scripts/reliability.py).
	$(PYTHON) scripts/reliability.py --runs 50

reliability-quick:  ## N=5 harness for CI.
	$(PYTHON) scripts/reliability.py --runs 5 --quick

lint:  ## Byte-compile every source file (no formatter/linter dependency).
	$(PYTHON) -m py_compile $$(find src scripts tests -name '*.py' 2>/dev/null)

fresh-clone:  ## Clean-room rehearsal: clone, follow README only, time it.
	bash scripts/fresh_clone_check.sh

watch:  ## Live dashboard on localhost:8787.
	$(PYTHON) -m billwarden watch

kill:  ## Stop a running agent (STOP file + CLI).
	$(PYTHON) -m billwarden kill

verify-trace:  ## Verify a trace file's hash chain: make verify-trace TRACE=traces/<id>/trace.jsonl
	$(PYTHON) -m billwarden verify-trace $(TRACE)
