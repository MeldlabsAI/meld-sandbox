.PHONY: api runner dev check test rust-check e2e firecracker-assets firecracker-up benchmark-agent load-test integration ts-sdk mcp clean

api:
	python3 -m meldsandbox.api

runner:
	python3 -m meldsandbox.runner --api-url http://127.0.0.1:3000

dev:
	bash scripts/dev.sh

check:
	python3 -m py_compile meldsandbox/*.py tests/*.py scripts/*.py

test:
	python3 -m pytest -q

rust-check:
	cargo check --manifest-path rust/Cargo.toml --workspace

firecracker-assets:
	bash scripts/firecracker-assets.sh .firecracker

firecracker-up:
	docker compose -f compose.firecracker.yml up --build

benchmark-agent:
	python3 scripts/benchmark-agent-workloads.py


load-test:
	python3 scripts/load-test.py --environments 10000 --runners 4

integration:
	python3 scripts/integration-firecracker.py --url $${MELD_SANDBOX_URL:-http://127.0.0.1:3000} --key $${MELD_SANDBOX_API_KEY:-dev-key}

ts-sdk:
	cd sdk/typescript && npm ci && npm test

mcp:
	python3 -m meldsandbox.mcp_server

e2e:
	python3 scripts/e2e.py

clean:
	rm -rf .pytest_cache meldsandbox/__pycache__ tests/__pycache__
