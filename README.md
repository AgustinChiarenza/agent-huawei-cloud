# Huawei IaC Studio

Copiloto SRE/FinOps para Huawei Cloud. Un agente de IA que opera tu cuenta
desde el navegador:

- **Terraform**: genera los `.tf` desde lenguaje natural y corre
  `init → validate → plan → apply` con auto-curación. El `apply` pide
  aprobación explícita por default.
- **Cotizador**: cotiza una migración desde una factura de AWS/Azure/GCP, un
  inventario o un documento (Word, PDF, Excel o CSV) con precios reales de
  Huawei, y exporta la cotización a Excel.
- **Observabilidad y FinOps**: inventario multi-región, métricas de CloudEye,
  facturación de BSS, rightsizing y dashboards de Grafana.
- **Insights**: detectores de recursos ociosos, picos de CPU, security groups
  abiertos y drift de costo, más un reporte diario.
- **Landing Zone**: OUs, cuentas y accesos vía RGC e Identity Center.

## Arquitectura

```
Usuario (navegador)
  │  1. Login con email + password (JWT)
  │  2. Conecta su AK/SK de Huawei (se guarda cifrada)
  │  3. Pide infraestructura, cotizaciones o datos de la cuenta
  ▼
Frontend (HTML/CSS/JS) ── servido por FastAPI en /
  │  HTTP
  ▼
Backend FastAPI ── /api/*
  ├──► Huawei Cloud MaaS  (OpenAI-compatible)
  ├──► MCP Terraform (registro de módulos, opcional)
  └──► terraform CLI (subprocess, hereda TF_VAR_* del env)
```

- **Credenciales**: cada usuario conecta una o más cuentas (AK/SK + región),
  que se guardan cifradas con Fernet. Al correr `terraform`, el backend se las
  pasa al subprocess como `TF_VAR_access_key` / `TF_VAR_secret_key`. **El agente nunca escribe las credenciales en el código `.tf` ni en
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

Tres comandos en una máquina limpia. Lo único que hace falta tener es Docker.

```bash
git clone --recurse-submodules https://github.com/AgustinChiarenza/agent-huawei-cloud.git
cd agent-huawei-cloud
make setup && make up
```

Y después, en **https://localhost:8444**: registrarse (el primer usuario queda
admin automáticamente) y cargar la AK/SK de Huawei desde el login. Con eso ya
cotiza y se ve la observabilidad. No hay que editar ningún archivo.

Las tres cosas que esos comandos resuelven y que antes había que saber:

- **`--recurse-submodules` no es opcional.** Los MCP viven en un submodule; sin
  eso el build de `hwc-ops-mcp` falla.
- **`make setup` genera el `.env`** con los cinco secretos
  (`JWT_SECRET`, `HWC_CRED_MASTER_KEY`, `POSTGRES_PASSWORD`,
  `GRAFANA_ADMIN_PASSWORD`, `PROM_SCRAPE_TOKEN`). Es idempotente: si ya hay
  `.env` no lo toca, porque rotar `HWC_CRED_MASTER_KEY` dejaría las
  credenciales ya guardadas imposibles de desencriptar.
- **El catálogo de precios viene en el repo** (`data/bss_catalog/`). Docker
  siembra el volumen desde la imagen en el primer arranque. Sin él, el
  cotizador cae a los 45 precios hardcodeados de `_KNOWN_PRICES` en vez de
  9469, y no da error: devuelve "sin precio en catálogo" para casi todo.

Levanta **app + postgres + prometheus + grafana + los dos MCP**. Prometheus
scrapea el exporter CES→Prom de la app cada 30s (`/api/obs/prometheus`) y
Grafana sirve el dashboard `huawei-overview` embebido en la vista
"Observabilidad" (iframe same-origin vía proxy `/grafana`). Datasource y
dashboard se aprovisionan solos (`grafana/provisioning/`).

> **No uses `docker-compose.prod.yml`.** Rompe postgres. El compose bueno es
> `docker-compose.yml`, que es el que usan `make up` y `make logs`.

Lo único que queda para completar a mano en el `.env` es `MAAS_API_KEY`, y sólo
si se quiere usar el **chat del agente**: el cotizador, la observabilidad y la
landing zone andan sin eso.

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

`make setup` deja el `.env` listo con los secretos generados. Queda completar
`MAAS_API_KEY` (y `MAAS_BASE_URL` si no es el default) sólo para el chat del
agente.

Las credenciales de Huawei Cloud (AK/SK) **no van en `.env`**: se cargan desde
el login del front y se guardan encriptadas con `HWC_CRED_MASTER_KEY`.
(Opcionalmente pueden ir en `.env` como fallback single-tenant.)

## Endpoints principales

| Método | Path | Descripción |
|--------|------|-------------|
| POST | `/api/users/register` · `/api/users/login` | Cuenta de la app (JWT) |
| POST | `/api/auth/login` | Conectar una cuenta de Huawei (AK/SK + región) |
| GET  | `/api/auth/credentials` | Cuentas conectadas (enmascaradas) |
| POST | `/api/chat/stream` | Chat con el agente (SSE) |
| POST | `/api/extract` | Extraer texto de un documento para cotizar |
| POST | `/api/quote` · `/api/quote/fleet` | Cotizar recursos o una flota |
| GET  | `/api/quote/{id}/export.xlsx` | Exportar una cotización a Excel |
| POST | `/api/tf/run` | init/validate/plan/apply/destroy |
| POST | `/api/tf/pipeline` | init→validate→plan con auto-curación |
| GET  | `/api/obs/*` | Inventario, métricas y facturación |
| GET  | `/api/insights/*` | Hallazgos y reporte diario |
| GET  | `/api/health` | Health check (público) |

## Seguridad

- **Usuarios**: login con email + password y JWT. El primer usuario que se
  registra queda admin; los siguientes registros se pueden cerrar con
  `ALLOW_PUBLIC_REGISTRATION=0`.
- **Credenciales de Huawei**: cifradas en la base con Fernet
  (`HWC_CRED_MASTER_KEY`). Nunca se escriben en `.tf` ni en `terraform.tfvars`.
  El MCP de Huawei no guarda credenciales propias: usa las del usuario de cada
  request.
- **Mutaciones**: el modo por default de una conversación es `plan`. Un
  `apply` o `destroy` pide aprobación explícita y pasa por guardrails.
- **Red**: TLS self-signed si no se montan certificados reales; Postgres y
  Prometheus no se publican; Grafana sólo se alcanza a través de la app, con
  sesión.

Para exponerlo a internet: certificados reales, `ALLOW_PUBLIC_REGISTRATION=0`
después de crear tu usuario, y no publicar los puertos `8088` y `8888` de los
MCP (cerrarlos en el firewall o el security group).

## Licencia

[MIT](LICENSE).
