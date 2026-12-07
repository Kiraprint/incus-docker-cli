.PHONY: test unit contract integration e2e e2e-docker e2e-shim lint install clean

PY ?= python3

## test — быстрые тесты (без Incus и сети)
test: unit contract integration

unit:
	$(PY) -m unittest discover -s tests/unit -v

contract:
	$(PY) -m unittest discover -s tests/contract -v

integration:
	$(PY) -m unittest discover -s tests/integration -v

## e2e — дифференциальные, нужен хост с Docker + Incus
e2e:
	@echo "CLI обязателен: make e2e-docker | make e2e-shim"
	@echo "  CLI=$(CLI) E2E_WORK_DIR=$(E2E_WORK_DIR) ./tests/e2e/run.sh --cli \$$CLI"

e2e-docker:
	./tests/e2e/run.sh --cli docker

e2e-shim:
	./tests/e2e/run.sh --cli $(SHIM)

## lint — синтаксис скриптов и python
lint:
	@bash -n bin/docker-shim && echo "docker-shim: ok"
	@sh -n install.sh && echo "install.sh: ok"
	@for f in tests/e2e/*.sh tests/e2e/cases/*.sh; do bash -n "$$f" || exit 1; done && echo "e2e: ok"
	@$(PY) -m py_compile incus_docker/broker.py && echo "broker.py: ok"
	@command -v shellcheck >/dev/null && shellcheck -S warning bin/docker-shim install.sh tests/e2e/*.sh tests/e2e/cases/*.sh || true

install:
	./install.sh

clean:
	rm -rf tests/e2e/.work tests/integration/ws
	find . -name __pycache__ -type d -exec rm -rf {} + 2>/dev/null || true
