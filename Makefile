# Huawei IaC Studio — tasks comunes.
.PHONY: help install dev test test-front evals evals-llm smoke lint format migrate migrate-prod submodules build prod up down logs traces

PYTHON ?= python

help:
	@echo "Targets:"
	@echo "  install      - pip install -r requirements.txt (dev)"
	@echo "  dev          - uvicorn reload (sqlite, sin auto-migrate)"
	@echo "  test         - pytest"
	@echo "  test-front   - tests del frontend (node:test, sin build)"
	@echo "  evals        - evals de comportamiento del agente (offline, gratis)"
	@echo "  evals-llm    - + los casos que llaman al modelo (cuestan plata)"
	@echo "  smoke        - levanta el stack con volumen limpio y verifica health"
	@echo "  lint         - ruff check app tests migrations evals"
	@echo "  format       - ruff format + black app tests"
	@echo "  migrate      - alembic upgrade head (dev DB)"
	@echo "  migrate-prod - alembic upgrade head (DATABASE_URL del env)"
	@echo "  submodules   - git submodule update --init --recursive"
	@echo "  up           - docker compose up --build -d (inicializa submodules)"
	@echo "  build        - docker build"
	@echo "  prod         - docker compose -f docker-compose.prod.yml up --build -d"
	@echo "  down         - docker compose -f docker-compose.prod.yml down"
	@echo "  logs         - docker compose -f docker-compose.prod.yml logs -f app"
	@echo "  traces       - open Jaeger UI (http://localhost:16686)"

install:
	pip install -r requirements.txt

dev:
	HWC_AUTO_MIGRATE=0 uvicorn app.main:app --reload --host 0.0.0.0 --port 8000

test:
	pytest -q

test-front:
	node --test "frontend/tests/*.test.mjs"

evals:
	$(PYTHON) -m evals.runner

evals-llm:
	$(PYTHON) -m evals.runner --llm

smoke:
	./scripts/smoke.sh

lint:
	ruff check app tests migrations evals

format:
	ruff format app tests migrations || true
	black app tests migrations 2>/dev/null || true

migrate:
	alembic upgrade head

migrate-prod:
	alembic upgrade head

submodules:
	git submodule update --init --recursive

# `up` estaba declarado en .PHONY pero no tenía regla. Depende de submodules
# porque el compose buildea hwc-ops-mcp desde MCP/mcp-huawei-cloud.
up: submodules
	docker compose up --build -d

build:
	docker build -t huawei-iac-studio:dev .

prod:
	docker compose -f docker-compose.prod.yml up --build -d

down:
	docker compose -f docker-compose.prod.yml down

logs:
	docker compose -f docker-compose.prod.yml logs -f app

traces:
	@echo "Jaeger UI: http://localhost:16686"
