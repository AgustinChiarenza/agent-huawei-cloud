# Huawei IaC Studio — tasks comunes.
.PHONY: help install dev test lint format migrate migrate-prod build prod up down logs traces

PYTHON ?= python

help:
	@echo "Targets:"
	@echo "  install      - pip install -r requirements.txt (dev)"
	@echo "  dev          - uvicorn reload (sqlite, sin auto-migrate)"
	@echo "  test         - pytest"
	@echo "  lint         - ruff check app tests"
	@echo "  format       - ruff format + black app tests"
	@echo "  migrate      - alembic upgrade head (dev DB)"
	@echo "  migrate-prod - alembic upgrade head (DATABASE_URL del env)"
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

lint:
	ruff check app tests migrations || true

format:
	ruff format app tests migrations || true
	black app tests migrations 2>/dev/null || true

migrate:
	alembic upgrade head

migrate-prod:
	alembic upgrade head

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
