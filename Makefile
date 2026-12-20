.PHONY: help data report eval lock lint deps-check ci clean

PY ?= python3
TRACES = data/fleet.jsonl

help:
	@echo "  make data        generate a labelled trace fleet"
	@echo "  make report      score it and print"
	@echo "  make eval        detection, false positives, and the strict/volatile trade"
	@echo "  make lock        relock eval/baseline.json"
	@echo "  make deps-check  assert trace/ imports nothing outside the stdlib"
	@echo "  make lint        ruff"
	@echo "  make ci          everything CI runs"

data:
	$(PY) eval/traces.py

report: data
	@$(PY) trace/cli.py --traces $(TRACES) || true

eval:
	$(PY) eval/cases.py

lock:
	$(PY) eval/cases.py --write

deps-check:
	@$(PY) -c "import sys; sys.path.insert(0,'trace'); \
	import schema, detect, score, cli; \
	ours={'schema','detect','score','cli','sitecustomize'}; \
	bad=[m for m in sorted(sys.modules) if '.' not in m \
	     and m not in sys.stdlib_module_names and m not in ours \
	     and not m.startswith('_')]; \
	print('third-party imports:', bad or 'none'); \
	sys.exit(1 if bad else 0)"

lint:
	ruff check trace eval

ci: deps-check lint
	$(PY) eval/cases.py --check
	$(PY) eval/cases.py
	$(MAKE) data
	@echo "--- a fleet inside budget exits 0"
	@$(PY) trace/cli.py --traces $(TRACES) --no-color --max-defect-rate 0.10 > /dev/null
	@echo "--- a fleet over budget exits 1"
	@! $(PY) trace/cli.py --traces $(TRACES) --no-color --max-defect-rate 0.01 > /dev/null
	$(PY) -c "import yaml; yaml.safe_load(open('observability/agent.rules.yml')); print('rules yaml ok')"

clean:
	rm -rf data __pycache__ trace/__pycache__ eval/__pycache__ .ruff_cache
