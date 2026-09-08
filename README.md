# Huawei IaC Studio

Agente único de Terraform para Huawei Cloud. Genera IaC archivo por archivo y
corre el pipeline `init → validate → plan → apply` con auto-curación.

> Antes era un PoC multi-agente (General, Cloud Architect, Terraform, Gmail,
> Multi-Agent Dashboard). Se redujo a un único agente Terraform y se rebrandeó
> a **Huawei IaC Studio**.

## Arquitectura

```
Usuario (navegador)
  │  1. Login AK/SK + región
  │  2. Pide infraestructura en lenguaje natural
  ▼
Frontend (HTML/CSS/JS) ── servido por FastAPI en /
  │  HTTP
  ▼
Backend FastAPI ── /api/*
  ├──► Huawei Cloud MaaS  (OpenAI-compatible)
  ├──► MCP Terraform (registro de módulos, opcional)
  └──► terraform CLI (subprocess, hereda TF_VAR_* del env)
```

- **Login**: el usuario carga su AK/SK y región. El backend los vuelca a
  `TF_VAR_access_key` / `TF_VAR_secret_key` / `HUAWEI_DEFAULT_REGION` en el
  entorno del proceso. Cuando el subprocess de `terraform` corre, hereda esas
  vars. **El agente nunca escribe las credenciales en el código `.tf` ni en
  `terraform.tfvars`** — el reconciliador las stripea de tfvars justamente para
  que `TF_VAR_*` sea la única fuente.
- **Agente**: un solo agente (`Terraform Assistant`). Genera los archivos con
  marcadores `<<<FILE:main.tf>>> ... <<<ENDFILE>>>`, los escribe a disco y
  corre el pipeline.
- **Auto-curación**: si `validate` o `plan` fallan, el sistema le pasa el error
  al modelo, regenera los archivos rotos y reintenta. Errores de credenciales
  no se auto-curan (avisan al usuario).
- **Sanitizadores deterministas** (defense in depth, porque el modelo igual falla):
  - strip de argumentos inválidos (`delete_eip`, …)
  - guarantee del provider block `huaweicloud` + vars `region`/`access_key`/`secret_key`
  - auto-declarar `var.X` referenciadas pero no declaradas
  - remapear keys huérfanas de `terraform.tfvars`

## Levantar

Los MCP viven en un submodule, así que el clone lo tiene que traer:

```bash
git clone --recurse-submodules https://github.com/AgustinChiarenza/agent-huawei-cloud.git
```

Si ya lo clonaste sin eso: `git submodule update --init --recursive` (o `make up`,
que lo hace solo).

```bash
docker compose up --build
# → https://localhost
```

Esto levanta **app + postgres + prometheus + grafana + MCPs** todo junto
(llave en mano). Prometheus scrapea el exporter CES→Prom de la app cada 30s
(`/api/obs/prometheus`) y Grafana sirve el dashboard `huawei-overview` embebido
en la vista "Observabilidad" del front (iframe same-origin vía proxy `/grafana`).
Datasource y dashboard se aprovisionan solos (`grafana/provisioning/`), no hay
que configurar nada a mano. Para prod: `docker compose -f docker-compose.prod.yml
up --build -d` (idem, suma Jaeger/OTel).

o local:

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

### MCP servers

Los dos MCP se buildean/bajan solos con el compose, sin registries privados:

| MCP | Origen | Puerto host |
|-----|--------|-------------|
| `hwc-ops-mcp` | build local desde `MCP/mcp-huawei-cloud/hwc-ops-bss` | 8888 |
| `terraform-mcp` | imagen pública `hashicorp/terraform-mcp-server` | 8088 |

`MCP/mcp-huawei-cloud` es un **submodule** de
[`mcp-huawei-cloud`](https://github.com/AgustinChiarenza/mcp-huawei-cloud), que es
la fuente única de los servers. Antes era una copia vendorizada acá adentro, y la
copia se desincronizó: las descripciones de las tools de BSS se mejoraron en este
repo y nunca volvieron al de origen. Para tocar un MCP: commitear en el submodule,
pushear allá, y acá commitear el gitlink nuevo (`git add MCP/mcp-huawei-cloud`).

`hwc-ops-mcp` expone 41 tools (38 ops read-only + 3 de BSS/billing) y corre en
**modo multi-tenant**: no guarda credenciales propias. La app manda las del
usuario del request en headers y el contenedor las usa; si un request llega sin
credenciales, el tool **falla** en vez de responder con la cuenta del operador
(`HWC_REQUIRE_PER_REQUEST_CREDS=1` + `MCP_HUAWEI_PER_REQUEST_CREDS=1`).

Para volver a single-tenant (una sola cuenta para todos), poner ambos en `0` y
completar `TF_VAR_access_key`/`TF_VAR_secret_key`.

## Configuración

Copiar `.env.example` a `.env` y completar `MAAS_BASE_URL`, `MAAS_API_KEY`.
Las credenciales de Huawei Cloud (AK/SK) **no van en `.env`**: se cargan desde
el login del front. (Opcionalmente pueden ir en `.env` como fallback.)

## Endpoints principales

| Método | Path | Descripción |
|--------|------|-------------|
| POST | `/api/auth/login` | Login AK/SK + región |
| GET  | `/api/auth/status` | Estado de credenciales (mascaradas) |
| GET  | `/api/agents` | Lista el agente Terraform |
| POST | `/api/chat` | Chat (genera .tf + pipeline) |
| POST | `/api/chat/stream` | SSE streaming en vivo |
| POST | `/api/tf/run` | init/validate/plan/apply/destroy |
| POST | `/api/tf/pipeline` | init→validate→plan con auto-curación |

## Seguridad

PoC single-user. Las credenciales viven solo en la sesión del backend (no se
persisten a disco). Para producción: HTTPS, auth real (JWT/OAuth), rotación de
AK/SK, no exponer PostgreSQL, rate limiting.
