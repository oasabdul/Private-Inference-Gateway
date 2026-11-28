.PHONY: install lint typecheck test test-integration validate demo build docker-build compose-config clean keys

PYTHON ?= python3
UV ?= uv

install:
	test -d .venv || $(UV) venv
	$(UV) pip install -e '.[dev]'

lint:
	$(UV) run ruff check .

typecheck:
	$(UV) run mypy src

test:
	$(UV) run pytest -m "not integration" -q

test-integration:
	$(UV) run pytest -m integration -q

validate:
	$(UV) run inference-gateway validate --config examples/gateway.yaml

demo:
	./examples/demo.sh

build:
	$(UV) build

docker-build:
	docker build -t private-inference-gateway:0.1.0 .

compose-config:
	docker compose config --quiet

keys:
	@test -f keys.local.yaml || $(UV) run inference-gateway hash-key \
		--tenant_id tenant_local --models chat,completions \
		--output keys.local.yaml
	@echo "Key file: keys.local.yaml"
	@echo "Set GATEWAY_KEYS_MOUNT=./keys.local.yaml for docker compose."

clean:
	rm -rf dist build .pytest_cache .mypy_cache .ruff_cache .coverage htmlcov
	find . -name '__pycache__' -type d -prune -exec rm -rf {} +