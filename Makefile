# Huawei IaC Studio — tasks comunes.
.PHONY: help setup install dev test test-front evals evals-llm smoke lint format migrate migrate-prod submodules build prod up down logs traces

PYTHON ?= python

help:
	@echo "Targets:"
	@echo "  setup        - crea .env con los secretos generados (idempotente)"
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
	@echo "  prod         - NO USAR: docker-compose.prod.yml rompe postgres"
	@echo "  down         - baja el stack"
	@echo "  logs         - sigue los logs de la app"
	@echo "  traces       - open Jaeger UI (http://localhost:16686)"

# Genera el .env de una instalación nueva. Los cinco secretos se generan acá y
# no se piden por pantalla: pedirlos garantiza que alguien ponga "admin" en
# GRAFANA_ADMIN_PASSWORD. Lo único que queda para completar a mano es
# MAAS_API_KEY (el chat del agente); el cotizador y la observabilidad andan sin
# eso, sólo con la AK/SK que se cargan desde el login.
#
# Idempotente: si ya hay .env no lo toca. Un `make setup` repetido que rotara
# HWC_CRED_MASTER_KEY dejaría las credenciales guardadas imposibles de
# desencriptar, que es una forma silenciosa de perder datos.
setup:
	@if [ -f .env ]; then \
		echo "Ya existe .env — no lo toco. Borralo si querés regenerarlo."; \
	else \
		cp .env.example .env; \
		for k in JWT_SECRET:hex32 HWC_CRED_MASTER_KEY:b64 POSTGRES_PASSWORD:hex16 \
		         GRAFANA_ADMIN_PASSWORD:hex16 PROM_SCRAPE_TOKEN:hex32; do \
			nombre=$${k%%:*}; tipo=$${k##*:}; \
			case $$tipo in \
				hex32) v=$$(openssl rand -hex 32) ;; \
				hex16) v=$$(openssl rand -hex 16) ;; \
				b64)   v=$$(openssl rand -base64 32) ;; \
			esac; \
			tmp=$$(mktemp); \
			awk -v n="$$nombre" -v v="$$v" \
				'$$0 ~ "^" n "=" { print n "=" v; hecho=1; next } { print } \
				 END { if (!hecho) print n "=" v }' .env > "$$tmp" && mv "$$tmp" .env; \
		done; \
		chmod 600 .env; \
		echo "Listo: .env creado con los secretos generados (chmod 600)."; \
		echo "Falta sólo MAAS_API_KEY si querés usar el chat del agente."; \
	fi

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

# docker-compose.prod.yml rompe postgres. Se deja el target para no romper
# a quien lo tenga en un script, pero avisa en vez de levantar algo que falla.
prod:
	@echo "docker-compose.prod.yml rompe postgres — usá 'make up'."; exit 1

down:
	docker compose -f docker-compose.yml down

logs:
	docker compose -f docker-compose.yml logs -f app

traces:
	@echo "Jaeger UI: http://localhost:16686"
