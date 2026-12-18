PYTHON ?= python3
COMPOSE = docker compose -f compose.yaml --env-file .env --env-file .env.auth
export BUILDX_CONFIG := $(CURDIR)/.runtime/buildx

.PHONY: configure up health seed index reindex-memory down clean test check check-environment check-domain check-rag check-memory check-agent check-observability check-faults check-injections check-release check-delivery metrics eval load

configure:
	$(PYTHON) tools/configure.py

up: configure
	CONFIG="$${CONFIG:-baseline}" $(COMPOSE) up --build --wait agent-api domain-api jaeger

health:
	$(COMPOSE) exec -T agent-api python - < tools/check_llm_health.py

seed:
	$(COMPOSE) run --rm seed-domain
	$(COMPOSE) run --rm seed-documents

index:
	$(COMPOSE) run --rm index

reindex-memory:
	$(COMPOSE) run --rm reindex-memory

down:
	$(COMPOSE) down

clean:
	$(COMPOSE) down --volumes

test: configure
	$(COMPOSE) run --build --rm --no-deps tests
	$(PYTHON) -m tools.check_domain
	$(PYTHON) -m tools.check_rag
	$(PYTHON) -m tools.check_memory
	$(PYTHON) -m tools.check_agent
	$(PYTHON) -m tools.check_agent --observability
	$(PYTHON) -m tools.check_agent --verification faults
	$(PYTHON) -m tools.check_agent --verification release

check: configure
	$(COMPOSE) run --build --rm --no-deps tests ruff check src tests tools evaluation benchmarks
	$(COMPOSE) run --rm --no-deps tests ruff format --check src tests tools evaluation benchmarks
	$(COMPOSE) run --rm --no-deps tests mypy src
	$(COMPOSE) run --rm --no-deps tests python tools/check_source.py

check-environment: configure
	$(PYTHON) -m tools.check_environment

check-domain: configure
	$(PYTHON) -m tools.check_domain

check-rag: configure
	$(PYTHON) -m tools.check_rag

check-memory: configure
	$(PYTHON) -m tools.check_memory

check-agent: configure
	$(PYTHON) -m tools.check_agent

check-observability: configure
	$(PYTHON) -m tools.check_agent --observability

check-faults: configure
	$(PYTHON) -m tools.check_agent --verification faults

check-injections:
	$(PYTHON) -m tools.check_agent --verification injections --live-key-file "$(OPENAI_KEY_FILE)"

check-release: configure
	$(PYTHON) -m tools.check_agent --verification release

check-delivery:
	$(PYTHON) -m tools.check_delivery

metrics: configure
	$(COMPOSE) exec -T agent-api python -m nimbusdesk.observability.metrics

eval:
	$(PYTHON) -m tools.evaluate

load:
	$(PYTHON) -m tools.evaluate --load
