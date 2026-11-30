.PHONY: install lint build parity test-core verify dev-control dev-bridge

install:
	cd control-plane && npm install

lint:
	cd control-plane && npm run lint

build:
	cd control-plane && npm run build

parity:
	python3 -m py_compile execution-plane/bridge_adapter.py execution-plane/vanguard_bridge_agent.py
	python3 verify_parity.py

test-core:
	cd execution-plane && python3 -m unittest -v tests.test_sre

verify: lint build parity test-core

dev-control:
	cd control-plane && npm run dev

dev-bridge:
	cd execution-plane && set -a && . ./.env && set +a && python3 vanguard_bridge_agent.py
