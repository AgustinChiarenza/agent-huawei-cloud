# Huawei Cloud Copilot — Contexto del proyecto

> Agustin Chiarenza · 2026-09-04
> Repo: `agent-huawei-cloud` (private). Stack: FastAPI + vanilla JS (ES modules) + PostgreSQL 16 + Docker Compose + 2 MCP servers.

## Qué es

Copilot SRE/FinOps de **Huawei Cloud**. Un solo agente de IA (deepseek-v4.1-flash-1017 vía MaaS, OpenAI-compatible) que opera tu cuenta de Huawei Cloud desde el navegador:

- **Chat IaC**: generá `.tf` desde lenguaje natural → `init → validate → plan → apply` con auto-curación.
- **Ops & FinOps**: inventario live (ECS/RDS/ELB/VPC/CCE/EVS/…), métricas CloudEye en tiempo real, facturación BSS exacta, historial multi-mes, breakdown por servicio.
- **Insights**: agente proactivo — reporte diario narrativo, detectores deterministas (ECS ocioso, CPU spike, SG abierto a 0.0.0.0/0, drift de costo, ELB 5xx, IPs raras en CTS, disco lleno) + chat ask con datos live.
- **Política & Drift**: guardrails pre-apply (bloquean `terraform apply` si violan políticas) + detección de drift (state vs live) + reconciliación.
- **Módulos**: catálogo de módulos Terraform instanciables.

## Arquitectura

```
frontend/ (vanilla JS, ES modules, sin bundler)
  └─ app.js → js/{auth,chat,obs,insights,policy,modules,mcp,account,api,state,...}.js
  └─ styles/*.css (tokens, layout, obs, insights, …)
  └─ servido desde /static vía StaticFiles; index.html con nonce CSP anti-FOUC

app/ (FastAPI, Python 3.11)
  ├─ main.py            — endpoints REST + SSE, mount /static, TLS self-signed (443→8000)
  ├─ chat_service.py    — orquestación del agente (pipeline TF + MCP routing)
  ├─ mcp_client.py      — 2 MCPs via Streamable HTTP (JSON-RPC 2.0)
  ├─ observability_service.py — SDK Huawei Cloud (listers, métricas, BSS billing)
  ├─ insights_{service,report,detectors,loop}.py — agente proactivo (split por <800 LOC)
  ├─ tf_{executor,modules,drift,guardrails}.py — Terraform + política
  ├─ terraform_executor.py — corre TF en subprocess con timeout
  ├─ models.py / database.py — SQLAlchemy ORM + Alembic
  └─ maas_client.py — LLM deepseek-v4.1-flash-1017 (OpenAI-compatible)

migrations/ (Alembic)
  ├─ 0001_baseline
  └─ 0002_multi_credential (alias + is_active, N:N user↔creds)

docker-compose.yml
  ├─ app            — FastAPI (build .), 443→8000, TLS self-signed fallback
  ├─ postgres       — postgres:16-alpine
  ├─ terraform-mcp  — registry público de Terraform (lookups provider/módulo)
  └─ hwc-ops-mcp    — Huawei Cloud Ops (38 tools live: ECS/VPC/EIP/EVS/OBS/BSS/…)
```

## Auth — flujo de dos pasos

1. **Email + password** → JWT (app login/registro). Password ≥ 8 chars.
2. **AK/SK + región** → creds de Huawei Cloud cifradas en DB (Fernet, `HWC_CRED_MASTER_KEY`). Multi-cuenta N:N (alias + `is_active`).

`rehydrate()` al cargar: si hay JWT → valida `/users/me` → mira `/auth/status`. Si `configured:true` → boot app; si no → muestra paso 2 (conectar Huawei).

## MCPs

- **terraform-mcp** (`MCP_TERRAFORM_URL`): lookup de versión/source de providers y módulos.
- **hwc-ops-mcp** (`MCP_HUAWEI_URL`): tools live de Huawei Cloud (read-only: list, metrics, billing). El contenedor tiene AK/SK; el app pasa la región.
- Routing por intención (`_is_live_ops_query` / `_is_registry_query`): lecturas de recursos → hwc-ops; versiones → terraform-mcp; resto → pipeline TF local.
- Badges en el sidebar: `TF` (terraform-mcp) + `HWC` (hwc-ops-mcp). Health: `GET /api/mcp/health`.

## Config (`.env`)

Variables clave (ver `.env.example` si existe, o `docker-compose.yml`):

```
DATABASE_URL=postgresql://agent_huawei_cloud:agent_huawei_cloud@postgres:5432/agent_huawei_cloud
HWC_CRED_MASTER_KEY=<Fernet key — generar con: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())">
MCP_TERRAFORM_URL=http://terraform-mcp:8080
MCP_HUAWEI_URL=http://hwc-ops-mcp:8080
# LLM (MaaS deepseek-v4.1-flash-1017)
HWC_MaaS_*  (ver maas_client.py)
# Guardrails
HWC_GUARDRAILS_ENABLED=1
HWC_ALLOWED_REGIONS=la-south-2
# Inventario multi-región (default: todas las regiones de la cuenta)
HUAWEI_MULTI_REGION=1
HUAWEI_MAX_REGIONES=6
HUAWEI_REGIONS=          (opcional: lista fija en vez de descubrir por IAM)
HUAWEI_SDK_TIMEOUT=10,30 (conectar,leer; el SDK trae 60,120)
HUAWEI_REGION_CAIDA_TTL=60 (segundos que se saltea una región tras un timeout)
POD_METRICS_PROM_URL= (Prometheus del cluster para el costo por pod; sin esto /api/obs/pods/costs da 424)
POD_METRICS_PROM_TOKEN= (si el Prometheus está detrás de proxy, o es AOM)
POD_METRICS_TIMEOUT=30
POD_COST_CPU_SHARE=0.85 (reparto CPU/RAM cuando la familia de flavors no se parte lineal)
# `/api/obs/pods/costs` corrige cada nodo con su $/h efectivo de BSS (amount /
# horas facturadas del ciclo); `?reconcile=false` deja precio de lista,
# `?cycle=YYYY-MM` usa otro ciclo. `cost_basis` dice qué base salió.
SPOT_DISCOUNT=0.095 (descuento de spot sobre el on-demand; es un dato comercial)
# Huawei no publica precio de spot ("Dynamic Price Spot": es de mercado) y no hay
# producto de spot en BSS ni en el catálogo. `billing_mode="spot"` ratea
# on-demand y descuenta SPOT_DISCOUNT **sólo al compute** — disco y licencia de
# Windows se facturan igual. La línea queda rotulada "Spot (estimated)" y con el
# factor en la nota: no es un precio que haya devuelto Huawei.
# Insights
INSIGHTS_ENABLED=1
INSIGHTS_TICK_SEC=300
INSIGHTS_DAILY_HOUR=8
INSIGHTS_BUDGET_MONTHLY=   (opcional)
```

**`.env` está en `.gitignore` — no se commitea.** En otra máquina, copiar `.env` a mano o regenerar `HWC_CRED_MASTER_KEY`.

## Cómo levantarlo (en otra máquina)

```bash
git clone --recurse-submodules <este-repo> && cd agent-huawei-cloud
# Si ya estaba clonado sin el submodule:  git submodule update --init --recursive
cp .env.example .env   # o crear a mano (ver arriba)
# generar Fernet key y pegarla en .env:
python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
docker compose up -d --build
# App en https://localhost (self-signed, puerto 443→8000)
```

Requiere Docker + Docker Compose, nada más: `terraform-mcp` sale de la imagen pública de HashiCorp y `hwc-ops-mcp` se buildea local desde `MCP/mcp-huawei-cloud/hwc-ops-bss`. Ese directorio es un **submodule** del repo `mcp-huawei-cloud`, que es la fuente única del código de los MCPs — de ahí el `--recurse-submodules`. Sin él queda vacío y el build del compose falla.

## Decisiones de diseño

- **Vanilla JS sin bundler**: módulos ES servidos desde `/static`. `node --check` no detecta errores de ES modules (trata como CommonJS) — usar `node --input-type=module --check`.
- **Cifrado Fernet** para AK/SK en DB (no plaintext). Master key en env.
- **CSP con nonce** para script inline anti-FOUC.
- **Auto-migrate** (`HWC_AUTO_MIGRATE=1`): Alembic corre al arrancar el contenedor.
- **TLS self-signed** efímero si no hay `cert.pem`/`key.pem` (suficiente para review vía EIP; rotar para prod).
- **Insights split** en 4 módulos (`service`, `report`, `detectors`, `loop`) para mantener archivos <800 LOC.
- **Inventario multi-región**: `list_resources` hace fan-out por (región × lister) sobre las regiones donde la cuenta tiene proyecto habilitado (descubiertas vía IAM, `obs_regions.py`). Antes miraba sólo la del login: un cliente con infra en tres regiones veía un tercio, y los costos y detectores salían de esa parte sin aviso. Una región que falla no tira las demás; si fallan **todas** se levanta `ObsError` en vez de devolver una lista vacía que parece "no hay nada".
- **`credentials.en_region(fn, region)`**: todo lo que pregunta algo *por recurso* (métricas CES, costo, rightsizing) corre en la región de ESE recurso. CloudEye es regional y desde la región equivocada no falla — devuelve vacío, que es peor.

## Historial reciente de fixes

- `7438910` — migración 0002 usaba `DEFAULT 1` para BOOLEAN (Postgres lo rechaza) → `text("true")`.
- `c2bc35e` — errores de sintaxis ES module que crasheaban el grafo de imports (`toast` duplicada en `insights.js`, ternario mal formado en `account.js`).
- `bb777ee` — `import asyncio` faltante en `insights_report.py` (daily report HTTP 500) + merge vista Ops/FinOps + UX política (banner de prereqs + parseo de errores) + badge MCP Huawei.

## Notas

- El agente usa **deepseek-v4.1-flash-1017** vía MaaS (OpenAI-compatible). Si cambiás de modelo, ver `maas_client.py`.
- Los detectores de insights son deterministas (no LLM); la narrativa del daily report sí usa LLM con fallback determinista si falla.
- `observability_service` usa el SDK de Huawei Cloud síncrono — se despacha al executor (`asyncio.to_thread`) para no bloquear el event loop.
