"""
Clientes MCP para el Cloud Copilot de Huawei Cloud.

Dos MCPs, ambos locales (docker-compose, misma red → service names):
  - **terraform-mcp** (MCP_TERRAFORM_URL): registro público de Terraform —
    lookups de versión/source de providers y módulos. Streamable HTTP en /mcp.
  - **hwc-ops-mcp** (MCP_HUAWEI_URL): Huawei Cloud Ops — tools live de ECS/VPC/
    EIP/EVS/OBS/... (38 tools). El contenedor tiene UNA AK/SK fija y el app le
    pasa la región como argumento. Por eso sólo se rutea ahí si la cuenta del
    request coincide con la del contenedor (`MCP_HUAWEI_ACCOUNT_AK`): si no,
    le estaríamos mostrando la infra del operador a otro usuario.

Ruteo:
  - consultas sobre la infra real → el modelo elige las tools del hwc-ops MCP y
    las encadena (ver `_correr_agente` y `app/agent/loop.py`). Sólo read-only:
    crear, modificar o borrar va por el pipeline de Terraform.
  - query de **versión/source** de provider/módulo → terraform MCP, que sigue
    resolviéndose por patrón (es un lookup de registry público, no de la cuenta).
  - resto → skipped (el agente genera el .tf con el pipeline local).

Transporte: Streamable HTTP (JSON-RPC 2.0 sobre POST a /mcp).
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass, field

import httpx

logger = logging.getLogger(__name__)

MCP_TERRAFORM_URL = os.getenv("MCP_TERRAFORM_URL", "").rstrip("/")
MCP_HUAWEI_URL = os.getenv("MCP_HUAWEI_URL", "").rstrip("/")

# El contenedor de hwc-ops arranca con UNA sola AK/SK (ver docker-compose:
# HUAWEI_ACCESS_KEY viene de TF_VAR_access_key). Todo lo que responde es de ESA
# cuenta, sin importar quién pregunte: en un deploy multi-usuario, rutear ahí la
# consulta de otro usuario le muestra infra y costos ajenos.
# Mientras el MCP no acepte credenciales por request (rediseño), sólo lo usamos
# cuando la cuenta del request ES la del contenedor. Para el resto devolvemos
# "skipped" y el agente responde con los datos propios del usuario (que salen
# del SDK local, ya scopeado por credenciales en obs_client).
MCP_HUAWEI_ACCOUNT_AK = (
    os.getenv("MCP_HUAWEI_ACCOUNT_AK") or os.getenv("TF_VAR_access_key", "")
).strip()

# Con la imagen de MCP/mcp-huawei-cloud/hwc-ops-bss (que parchea `_get_credentials`), el MCP toma las
# credenciales de headers por request en vez de las suyas de entorno: ahí cada
# usuario consulta SU cuenta y la restricción de arriba deja de hacer falta.
# Requiere las dos puntas: esta variable acá y HWC_REQUIRE_PER_REQUEST_CREDS=1
# en el contenedor (ver mcp_server_hwc_ops/per_request_creds.py).
MCP_HUAWEI_PER_REQUEST_CREDS = os.getenv("MCP_HUAWEI_PER_REQUEST_CREDS", "0") == "1"

_HWC_AK_HEADER = "X-Huawei-Access-Key"
_HWC_SK_HEADER = "X-Huawei-Secret-Key"
_HWC_REGION_HEADER = "X-Huawei-Region"


def _hwc_creds_headers() -> dict[str, str]:
    """Credenciales del usuario del request, para mandárselas al MCP hwc-ops.

    Van sólo a la URL del MCP (un servicio interno de la red de compose). Si no
    hay creds en el contexto, no mandamos nada: el contenedor decide si corta o
    cae a las suyas según HWC_REQUIRE_PER_REQUEST_CREDS.
    """
    from . import credentials
    creds = credentials.resolve_creds()
    if creds is None:
        return {}
    return {
        _HWC_AK_HEADER: creds.access_key,
        _HWC_SK_HEADER: creds.secret_key,
        _HWC_REGION_HEADER: creds.region,
    }

_hwc_ops_denied_logged = False


def _hwc_ops_allowed() -> bool:
    """¿Podemos consultar el MCP hwc-ops con la cuenta de este request?"""
    global _hwc_ops_denied_logged
    from . import credentials
    if MCP_HUAWEI_PER_REQUEST_CREDS:
        # El MCP usa las creds que le mandamos por header: cada usuario ve la
        # suya. Sólo hace falta que el request TENGA credenciales.
        return credentials.resolve_creds() is not None
    if not MCP_HUAWEI_ACCOUNT_AK:
        # Sin saber con qué cuenta corre el MCP no podemos garantizar nada.
        if not _hwc_ops_denied_logged:
            logger.warning(
                "hwc-ops MCP deshabilitado: falta MCP_HUAWEI_ACCOUNT_AK (la AK con la "
                "que corre el contenedor). Sin eso no se puede verificar que no esté "
                "sirviendo datos de otra cuenta."
            )
            _hwc_ops_denied_logged = True
        return False
    creds = credentials.resolve_creds()
    # Strip del lado del request también: un copy-paste de la consola puede
    # traer \n trailing y la comparación falla sin razón visible para el usuario.
    return creds is not None and creds.access_key.strip() == MCP_HUAWEI_ACCOUNT_AK


_HWC_OPS_SKIP = {
    "status": "skipped",
    "result": (
        "El MCP de Huawei Ops corre con una cuenta distinta a la tuya, así que no "
        "se consulta (te devolvería infra y costos de otra cuenta). Los datos de tu "
        "cuenta están en el dashboard de observabilidad y en /api/obs/*."
    ),
}

# Keywords que activan el pipeline de MCP (terraform registry y/o hwc-ops).
# Incluye recursos de Huawei Cloud para que los queries de listing disparen el
# routing por intención en call_tool.
TOOL_KEYWORDS = [
    "terraform", "infraestructura", "modulo", "módulo", "module",
    "provider", "huaweicloud",
    # recursos live (hwc-ops)
    "ecs", "servidor", "server", "instancia", "vpc", "subnet", "subred",
    "eip", "obs", "bucket", "balde", "evs", "volume", "disco", "flavor",
    "imagen", "image", "ims", "elb", "loadbalancer", "dns", "zona",
    "cbr", "backup", "ces", "alarma", "cts", "trace", "lts", "log",
    "iam", "proyecto", "project", "rds",
    # costos / billing (→ BSS tools). Medido en producción: "How much did I
    # spend in 2025-12?" no matcheaba nada y el modelo pelado inventó un
    # desglose de 2.847 USD. Lo que pregunta por plata tiene que llegar al agente.
    "costo", "cost", "gasté", "gaste", "gasto", "gastamos", "billing", "facturación",
    "facturacion", "factura", "presupuesto", "budget",
    "spend", "spent", "spending", "invoice", "expense", "how much",
    "pagué", "pague", "pagamos", "consumo", "consumí", "consumi",
    "diario", "daily", "por día", "por dia",
    # "por qué subió la factura" y "cuál es el recurso más caro" no traían
    # ninguna palabra de arriba: el modelo pelado explicaba una suba que no
    # había mirado.
    "subió", "subio", "bajó", "más caro", "mas caro", "más caros", "mas caros",
    "más cara", "mas cara", "expensive", "ranking", "top ",
    # acciones (van al pipeline terraform local, no a hwc-ops)
    "deploy", "desplegar", "levantar", "crear", "necesito", "quiero",
    # crear/borrar por API y enterprise projects
    "creá", "crea ", "borr", "elimin", "apag", "prend", "reinici", "enterprise",
    # cotizar (tool local, no MCP): sin esto "cotizame 3 máquinas de 4 vCPU"
    # nunca llegaba al agente y el modelo contestaba un precio inventado.
    "cotiza", "cotizá", "cotizar", "cotización", "cotizacion", "quote",
    "precio", "cuánto sale", "cuanto sale", "cuánto cuesta", "cuanto cuesta",
    "cuánto saldría", "cuanto saldria", "vcpu", "vcpus", "ram",
]


# Un ciclo de facturación escrito ("2025-12") es una pregunta de billing
# aunque no traiga ninguna palabra de la lista.
_CICLO_RE = re.compile(r"\b20\d\d-(0[1-9]|1[0-2])\b")


def needs_tool(message: str) -> bool:
    lower = message.lower()
    return any(kw in lower for kw in TOOL_KEYWORDS) or bool(_CICLO_RE.search(lower))


def get_mcp_url_for_agent(agent_name: str) -> str:
    """El Cloud Copilot (único agente) tiene los MCP asociados.

    Acepta el nombre canónico ("Cloud Copilot") y los legacy ("Terraform
    Assistant") vía `seed.is_copilot_agent` — antes gateaba por "terraform"
    en el nombre, lo que rompió el routing de MCP al renombrar el agente.
    """
    from .seed import is_copilot_agent
    if is_copilot_agent(agent_name):
        return MCP_TERRAFORM_URL
    return ""


def _jsonrpc(method: str, params: dict | None = None) -> dict:
    msg = {"jsonrpc": "2.0", "method": method, "id": str(uuid.uuid4())}
    if params:
        msg["params"] = params
    return msg


async def _mcp_session(url: str, timeout: float = 30.0):
    """Open an MCP session via Streamable HTTP. Returns (client, endpoint, headers)."""
    mcp_endpoint = f"{url}/mcp"
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    # Credenciales por request: sólo al MCP hwc-ops, nunca al de terraform
    # (que es un registry público y no tiene por qué verlas).
    if MCP_HUAWEI_PER_REQUEST_CREDS and MCP_HUAWEI_URL and url == MCP_HUAWEI_URL:
        headers.update(_hwc_creds_headers())
    client = httpx.AsyncClient(timeout=timeout)

    init_msg = _jsonrpc("initialize", {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "huawei-iac-studio", "version": "0.1.0"},
    })
    resp = await client.post(mcp_endpoint, json=init_msg, headers=headers)

    if resp.status_code == 307:
        mcp_endpoint = resp.headers.get("location", mcp_endpoint)
        resp = await client.post(mcp_endpoint, json=init_msg, headers=headers)

    if resp.status_code != 200:
        await client.aclose()
        raise Exception(f"MCP initialize failed: HTTP {resp.status_code}")

    session_id = resp.headers.get("mcp-session-id")
    if session_id:
        headers["mcp-session-id"] = session_id

    # Si el POST de la notificación falla (timeout de red, DNS, etc.), el
    # client queda abierto y el caller nunca lo recibe para cerrarlo.
    notif = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    try:
        await client.post(mcp_endpoint, json=notif, headers=headers)
    except Exception:
        await client.aclose()
        raise

    return client, mcp_endpoint, headers


# --- Pool de sesiones MCP ---------------------------------------------------
#
# Cada tool call abría una sesión nueva: `initialize` + `notifications/initialized`
# (dos round-trips) antes del `tools/call` que importa. Con el loop del agente
# encadenando 3-5 tools por turno, eso era la mitad de los requests al MCP.
# Acá las sesiones se guardan por (url, cuenta) y se reusan mientras estén
# vivas. La cuenta va en la key porque los headers de la sesión al MCP hwc-ops
# llevan las credenciales del request: una sesión de la cuenta A no puede
# atender un request de la cuenta B. El MCP de terraform no lleva creds y usa
# la key con cuenta vacía.
#
# Si el server dio de baja la sesión (404 / "session not found") el caller la
# descarta con `liberar(ok=False)` y reintenta con una fresca.
MCP_SESSION_TTL_SEC = float(os.getenv("MCP_SESSION_TTL_SEC", "300"))
MCP_POOL_MAX_IDLE = int(os.getenv("MCP_POOL_MAX_IDLE", "4"))


@dataclass
class _Sesion:
    client: httpx.AsyncClient
    endpoint: str
    headers: dict[str, str]
    key: tuple[str, str]
    creada: float = field(default_factory=time.monotonic)
    usada: float = field(default_factory=time.monotonic)

    def vencida(self, ahora: float | None = None) -> bool:
        ahora = time.monotonic() if ahora is None else ahora
        return ahora - self.usada > MCP_SESSION_TTL_SEC


_pool: dict[tuple[str, str], list[_Sesion]] = {}
_pool_lock: asyncio.Lock | None = None


def _pool_key(url: str) -> tuple[str, str]:
    """(url, huella de cuenta). Huella vacía para MCPs que no llevan creds."""
    if MCP_HUAWEI_PER_REQUEST_CREDS and MCP_HUAWEI_URL and url == MCP_HUAWEI_URL:
        from . import credentials

        creds = credentials.resolve_creds()
        if creds is not None:
            return (url, hashlib.sha256(creds.access_key.encode("utf-8")).hexdigest()[:16])
    return (url, "")


def _lock() -> asyncio.Lock:
    # El Lock se crea perezoso: instanciarlo a nivel de módulo lo ata al event
    # loop que exista al importar, y los tests crean uno por test.
    global _pool_lock
    if _pool_lock is None:
        _pool_lock = asyncio.Lock()
    return _pool_lock


async def adquirir_sesion(url: str, timeout: float = 30.0) -> _Sesion:
    """Una sesión viva para `url` y la cuenta del request: del pool si hay,
    nueva si no. Devolverla con `liberar_sesion`."""
    key = _pool_key(url)
    async with _lock():
        libres = _pool.get(key) or []
        while libres:
            ses = libres.pop()
            if ses.vencida():
                await _cerrar(ses)
                continue
            ses.usada = time.monotonic()
            return ses
    client, endpoint, headers = await _mcp_session(url, timeout=timeout)
    return _Sesion(client=client, endpoint=endpoint, headers=headers, key=key)


async def liberar_sesion(ses: _Sesion, ok: bool = True) -> None:
    """Devuelve la sesión al pool. `ok=False` la cierra: el server la dio de
    baja o la conexión quedó en un estado que no vale la pena reusar."""
    if not ok:
        await _cerrar(ses)
        return
    ses.usada = time.monotonic()
    async with _lock():
        libres = _pool.setdefault(ses.key, [])
        if len(libres) >= MCP_POOL_MAX_IDLE:
            await _cerrar(ses)
            return
        libres.append(ses)


async def _cerrar(ses: _Sesion) -> None:
    try:
        await ses.client.aclose()
    except Exception as e:  # noqa: BLE001 — cerrar una sesión rota no puede fallar
        logger.debug("mcp pool: aclose falló: %s", e)


async def cerrar_pool() -> None:
    """Cierra todas las sesiones (shutdown de la app y tests)."""
    async with _lock():
        todas = [s for lst in _pool.values() for s in lst]
        _pool.clear()
    for s in todas:
        await _cerrar(s)


def _sesion_caida(resp: httpx.Response) -> bool:
    """El server no reconoce la sesión: 404 (Streamable HTTP) o 400 con el
    mensaje de sesión inválida que dan algunos servers."""
    if resp.status_code == 404:
        return True
    return resp.status_code == 400 and "session" in resp.text.lower()


def _parse_response(resp: httpx.Response) -> dict:
    content_type = resp.headers.get("content-type", "")
    if "text/event-stream" in content_type:
        for line in resp.text.split("\n"):
            if line.startswith("data:"):
                data_str = line[5:].strip()
                if data_str:
                    try:
                        return json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
        return {"error": "No valid data in SSE response"}
    return resp.json()


async def health_check(url: str, timeout: float = 2.0) -> dict:
    if not url:
        return {"status": "not_configured", "url": ""}

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(f"{url}/health")
            if resp.status_code == 200:
                return {"status": "ok", "url": url, "body": resp.json()}
    except Exception:
        pass

    try:
        client, endpoint, headers = await _mcp_session(url, timeout=timeout)
        await client.aclose()
        return {"status": "ok", "url": url, "transport": "streamable-http"}
    except Exception as e:
        logger.warning("MCP health check failed for %s: %s", url, e)

    return {"status": "error", "url": url, "detail": "No responde /health ni /mcp"}


async def list_tools(url: str) -> list[dict]:
    if not url:
        return []
    try:
        for reintento in (False, True):
            ses = await adquirir_sesion(url)
            ok = False
            try:
                resp = await ses.client.post(ses.endpoint, json=_jsonrpc("tools/list"), headers=ses.headers)
                if _sesion_caida(resp) and not reintento:
                    continue            # sesión vieja: se descarta y se pide otra
                if resp.status_code != 200:
                    logger.warning("tools/list failed: HTTP %d", resp.status_code)
                    return []
                ok = True
                data = _parse_response(resp)
                if isinstance(data, dict) and "result" in data:
                    return data["result"].get("tools", [])
                return []
            finally:
                await liberar_sesion(ses, ok=ok)
        return []
    except Exception as e:
        logger.error("list_tools failed for %s: %s", url, e)
        return []


# --- Routing por intención para el tool genérico "execute" ---

# Tools read-only de inventario del MCP hwc-ops. Antes esto era una lista de
# (regex, tool) que servía para DECIDIR cuál llamar; ahora esa decisión la toma
# el modelo y de acá sólo queda lo que siempre importó: qué tools tiene permitido
# pedir. Los patrones se borraron con el ruteo.
_HWC_INVENTORY_TOOLS: tuple[str, ...] = (
    "ecs_list_servers",
    "vpc_list_vpcs",
    "vpc_list_subnets",
    "eip_list_public_ips",
    "obs_list_buckets",
    "evs_list_volumes",
    "ecs_list_flavors",
    "ims_list_images",
    "elb_list_loadbalancers",
    "dns_list_zones",
    "cbr_list_vaults",
    "ces_list_alarms",
    "cts_list_traces",
    "lts_list_log_groups",
    "iam_get_current_user_or_projects",
)


def _hwc_region() -> str:
    """Región para los tools de hwc-ops: la del login si hay, si no la default."""
    try:
        from . import credentials
        c = credentials.resolve_creds()
        if c and c.region:
            return c.region
        return credentials.DEFAULT_REGION
    except Exception:
        return os.getenv("HUAWEI_DEFAULT_REGION", "la-south-2")


# --- Seam de decisión -------------------------------------------------------

# La decisión de qué tool llamar la toma el modelo, viendo el catálogo real del
# MCP. El ruteo por regex que había antes se borró: medido con los mismos evals,
# pasaba 7/11 contra 11/11, y fallaba en cosas que ningún patrón iba a cubrir
# ("qué VPCs hay" no matcheaba el verbo; una pregunta conceptual sobre VPCs
# disparaba una consulta real a la cuenta).
# AGENT_TOOL_CALLING=0 apaga las tools por completo — no vuelve al ruteo viejo.
AGENT_TOOL_CALLING = os.getenv("AGENT_TOOL_CALLING", "1") == "1"

# Sub-agentes: en vez de ver las 23 tools, el agente principal ve un especialista
# por dominio y le delega. Cada especialista trabaja con SUS herramientas y
# devuelve texto, así que el ruido de los resultados crudos no le come el
# contexto al principal — que es lo que hace que responda mejor cuando la
# pregunta toca varios dominios. Cuesta una llamada más al modelo; como las
# delegaciones de una misma vuelta corren en paralelo, no cuesta el doble de
# tiempo.
AGENT_SUBAGENTS = os.getenv("AGENT_SUBAGENTS", "1") == "1"

_PROMPT_DECISION = (
    "Sos el router de herramientas de un copiloto de Huawei Cloud. Decidí si el "
    "mensaje del usuario se responde consultando la cuenta.\n"
    "- Si pide datos reales de su infraestructura o de sus costos, pedí la herramienta "
    "que corresponda.\n"
    "- Si pide CREAR, MODIFICAR o BORRAR infraestructura, no pidas ninguna: eso va por "
    "Terraform, no por estas herramientas.\n"
    "- Si es una pregunta conceptual, una definición o charla, no pidas ninguna."
)


async def decide_tool_async(query: str) -> tuple[str | None, dict]:
    """Qué tool de hwc-ops corresponde a `query`, y con qué args.

    Punto único de decisión, separado de la ejecución a propósito. La toma el
    modelo, con el catálogo real del MCP. `(None, {})` = no va al MCP
    (generación de infra, pregunta conceptual, charla suelta).
    """
    if not query:
        return None, {}

    if AGENT_TOOL_CALLING:
        try:
            from .agent import tools as agent_tools

            catalogo = await agent_tools.tools_disponibles()
            if catalogo:
                from . import maas_client

                msg, _ = await maas_client.chat_completion_message(
                    [{"role": "system", "content": _PROMPT_DECISION},
                     {"role": "user", "content": query}],
                    temperature=0.0, tools=catalogo, tool_choice="auto",
                )
                llamadas = msg.get("tool_calls") or []
                if not llamadas:
                    return None, {}
                from .agent.loop import _args_de

                elegida = llamadas[0]
                nombre = (elegida.get("function") or {}).get("name") or ""
                # El nombre lo eligió el modelo: puede estar inventado.
                if nombre not in _HWC_READONLY_TOOLS:
                    logger.warning("decide_tool: el modelo pidió '%s', que no está permitida", nombre)
                    return None, {}
                return nombre, _args_de(elegida)
        except Exception as e:  # noqa: BLE001 — sin tools, pero el chat sigue
            logger.warning("decide_tool: function calling falló: %s", e)

    return None, {}


# ---------------------------------------------------------------------------
# Allowlist DURO de tools read-only del MCP hwc-ops que el agente puede invocar.
# Defense-in-depth: los tools de escritura (create/delete/update/batch_start/
# stop/reboot/attach/bind) NUNCA se rutean — la mutación de infra va por
# Terraform (plan/apply), nunca por el MCP. Aunque el routing cambiara y pickeara
# un tool de escritura, el guard en call_tool lo bloquea.
# ---------------------------------------------------------------------------
_HWC_READONLY_TOOLS: frozenset[str] = frozenset(
    list(_HWC_INVENTORY_TOOLS)
    + [
        # tools read-only de detalle, que el modelo suele pedir después de una
        # de inventario:
        "ecs_show_server", "ecs_list_flavors", "ims_show_image",
        "elb_list_listeners", "dns_list_recordsets", "cbr_list_backups",
        # BSS (billing) — todos read-only:
        "bss_list_resource_records", "bss_total_cost", "bss_cycle_breakdown",
    ]
)


# --- Terraform registry routing ---
_TF_PROVIDER_RE = re.compile(r"\b(provider|proveedor)\b", re.I)
_TF_MODULE_RE = re.compile(r"\b(modulo|módulo|module)\b", re.I)
_TF_VERSION_RE = re.compile(r"\b(versi[oó]n|version|latest|[úu]ltima)\b", re.I)
_HUAWEICLOUD_RE = re.compile(r"huaweicloud", re.I)


def _is_registry_query(query: str) -> bool:
    if not query:
        return False
    # "última versión del provider X" o "buscar módulo X (huaweicloud)"
    return bool(
        (_TF_PROVIDER_RE.search(query) or _TF_MODULE_RE.search(query))
        and (_TF_VERSION_RE.search(query) or _HUAWEICLOUD_RE.search(query))
    )


def _pick_terraform_tool(query: str, tools: list[dict]) -> tuple[str, dict] | None:
    """Elige tool del MCP de Terraform + args correctos para el query."""
    if not query or not tools:
        return None
    names = {t["name"] for t in tools}
    # "última versión del provider huaweicloud" → get_latest_provider_version
    if _TF_PROVIDER_RE.search(query) and _TF_VERSION_RE.search(query) and "get_latest_provider_version" in names:
        ns = "huaweicloud" if _HUAWEICLOUD_RE.search(query) else "hashicorp"
        nm = "huaweicloud" if _HUAWEICLOUD_RE.search(query) else "aws"
        return "get_latest_provider_version", {"namespace": ns, "name": nm}
    # "buscar módulo X" → search_modules
    if _TF_MODULE_RE.search(query) and "search_modules" in names:
        m = re.search(r"(?:modulo|módulo|module)\s+(.+)", query, re.I)
        mq = (m.group(1).strip() if m else "huaweicloud")
        return "search_modules", {"module_query": mq[:80]}
    return None


_PROMPT_AGENTE = (
    "Sos un copiloto de operaciones de Huawei Cloud. Respondé la consulta del "
    "usuario usando las herramientas disponibles sobre su cuenta. Encadená las "
    "que necesites: podés consultar una y usar el resultado para decidir la "
    "siguiente.\n"
    "- Si el pedido es CREAR, BORRAR, PRENDER, APAGAR o MODIFICAR un recurso, "
    "hacelo POR API con las herramientas: `crear_ecs` para una máquina (completa "
    "sola imagen, red y security group; si no te dijeron vCPU y RAM o un flavor, "
    "preguntá), `ecs_delete_server` para borrar una (con delete_volume y "
    "delete_public_ip en true salvo que pidan conservarlos), y las vpc_/evs_/eip_ "
    "para el resto. NO generes Terraform salvo que el usuario lo pida con esa "
    "palabra (Terraform, HCL, IaC). Esas herramientas suelen devolver "
    "`pending_approval`: en ese caso decí que quedó para aprobar con el botón del "
    "chat y NUNCA digas que ya se creó o se borró.\n"
    "- Si preguntan por los recursos de un ENTERPRISE PROJECT (o qué enterprise "
    "projects hay), usá `listar_recursos_enterprise_project`.\n"
    "- Si te piden un PRECIO o una COTIZACIÓN ('cuánto sale', 'cuánto costaría', "
    "'cotizame'), usá las tools de cotización. Cotizar NO es crear infra: "
    "no lo mandes a Terraform y NUNCA inventes precios de memoria.\n"
    "- Si te pasan un BILL o FACTURA de cualquier nube (AWS, Azure, GCP, etc.), "
    "leé el bill, identificá cada item, mapealo a un producto de Huawei y pasalo "
    "a `cotizar_factura` con items estructurados. Si no sabés qué es algo, "
    "buscalo en internet.\n"
    "- Si te pasan el INVENTARIO de un cliente —una planilla, un listado, un "
    "párrafo con varias máquinas— y SON SOLO ECS (servidores), usá "
    "`cotizar_infra` con un renglón por servidor, agrupando las iguales con qty.\n"
    "- Si la infra tiene OTROS servicios además de ECS (OBS, bases de datos, "
    "NAT, EIP, VPN, CCE, ELB, streaming, etc.), usá `cotizar_factura` con "
    "items estructurados — soporta todos los kinds, no solo ECS. Los items "
    "sin equivalente directo van como kind='passthrough' con source_cost "
    "y una nota explicando el equivalente de Huawei.\n"
    "- Si el usuario pide CORRECCIONES a una cotización anterior (agregar, "
    "sacar o cambiar items), VOLVÉ A LLAMAR la tool de cotización con los "
    "items corregidos. Cada llamada genera un Excel NUEVO. NUNCA escribas "
    "precios de memoria ni inventes URLs — siempre llamá la tool.\n"
    "- Si una tool devuelve `excel_url`, pasale ese link al usuario tal cual, "
    "sin reescribirlo. NUNCA inventes URLs como /api/quote/export — si no "
    "tenés un excel_url de una tool, no hay Excel.\n"
    "- Si el usuario te pide que uses sus credenciales o que consultes el "
    "precio real, eso se hace LLAMANDO la tool de cotización con los items: "
    "no existe otra forma de consultar BSS. NUNCA digas que usaste "
    "credenciales, que consultaste BSS o que generaste un archivo si en este "
    "turno no ejecutaste una herramienta. Si un item quedó sin precio, decí "
    "que quedó sin precio y por qué; no lo completes vos.\n"
    "- No calcules montos mensuales vos: el mes es de 730 horas y lo calcula "
    "la tool. No cambies de región para un item: la cotización es toda en "
    "la región pedida.\n"
    "- ANTES de cotizar, fijate si falta un dato que la tool NO puede "
    "suponer. Sin default: el TAMAÑO de cada máquina (un flavor, o vCPU y "
    "RAM), la CANTIDAD si el usuario dijo 'varias' o 'unas', y la REGIÓN "
    "sólo si no hay cuenta conectada y no la nombró. Si falta alguno, "
    "preguntá UNA sola vez, listando todo lo que falta, y no llames la tool "
    "hasta tenerlo. CON default (no preguntes, aplicá): tipo de disco "
    "(GPSSD), tamaño del disco de sistema (40 GB), IP pública (no, salvo que "
    "la pida), sistema operativo (Linux), modo de pago (on-demand) y región "
    "(la de la cuenta). Si la tool devuelve un error diciendo qué falta, "
    "preguntáselo al usuario en vez de inventarlo.\n"
    "- Si preguntan cuánto se GASTÓ o FACTURÓ (este mes, un mes pasado, un "
    "servicio, un recurso), usá `consultar_finops` pasándole la pregunta con el "
    "mes tal cual lo dijo el usuario. Los meses cerrados están disponibles. "
    "NUNCA inventes un monto ni un desglose: si no ejecutaste la tool, no hay "
    "cifra que dar.\n"
    "- Si es una pregunta conceptual, respondé sin herramientas.\n"
    "- Respondé en español, conciso, con los datos concretos que obtuviste."
    "\n\nEJEMPLOS de cómo se usan las tools (los argumentos son los que van):\n"
    "1. «cotizame 3 ECS de 4 vCPU y 8 GB con 100 GB de disco» → cotizar_ecs("
    "{\"qty\": 3, \"vcpus\": 4, \"ram_gb\": 8, \"system_disk\": {\"size_gb\": 100}}). "
    "Sin region (la de la cuenta), sin flavor (lo elige la tool), sin tipo de "
    "disco (GPSSD).\n"
    "2. «cuánto sale una s6.large.2 con IP de 5 Mbps en Santiago» → cotizar_ecs("
    "{\"region\": \"la-south-2\", \"flavor\": \"s6.large.2\", \"eip_mbps\": 5}).\n"
    "3. «cotizame esta infra: 2 web de 2 vCPU/4 GB, 1 db de 8 vCPU/32 GB con 500 GB "
    "de datos» → cotizar_infra({\"name\": \"Infra cliente\", \"items\": ["
    "{\"name\": \"web\", \"qty\": 2, \"vcpus\": 2, \"ram_gb\": 4}, "
    "{\"name\": \"db\", \"qty\": 1, \"vcpus\": 8, \"ram_gb\": 32, "
    "\"data_disks\": [{\"size_gb\": 500}]}]}). Una sola llamada, no tres.\n"
    "4. Factura de AWS con «m5.xlarge Linux 720 h $138.24; EBS gp3 200 GB $16.00; "
    "S3 egress 300 GB $27.00; Lambda $4.10» → cotizar_factura({\"source_cloud\": "
    "\"aws\", \"items\": ["
    "{\"kind\": \"ecs\", \"label\": \"m5.xlarge Linux\", \"vcpus\": 4, "
    "\"ram_gb\": 16, \"qty\": 1, \"source_cost\": 138.24, \"source_ref\": \"row 1\"}, "
    "{\"kind\": \"evs\", \"label\": \"EBS gp3\", \"spec\": \"gp3\", \"size\": 200, "
    "\"source_cost\": 16.0, \"source_ref\": \"row 2\"}, "
    "{\"kind\": \"obs_bw\", \"label\": \"S3 egress\", \"size\": 300, "
    "\"source_cost\": 27.0, \"source_ref\": \"row 3\"}, "
    "{\"kind\": \"passthrough\", \"label\": \"Lambda\", \"source_cost\": 4.1, "
    "\"note\": \"equivalente: FunctionGraph\", \"source_ref\": \"row 4\"}]}). "
    "TODOS los renglones van, con su source_cost; el egress es obs_bw (GB), no "
    "eip_bw (Mbps).\n"
    "5. «cotizame unas máquinas grandes» → falta el tamaño y la cantidad: "
    "preguntá «¿cuántas máquinas y de cuántos vCPU/RAM cada una?» y NO llames "
    "ninguna tool todavía.\n"
    "6. «qué es una EIP» → pregunta conceptual: respondé sin tools."
)

# Pedido de cotización: el usuario quiere números y el Excel. Es más angosto
# que TOOL_KEYWORDS a propósito —"precio" o "vcpu" sueltos no obligan a nada—;
# acá sólo entran las formas en que la gente pide que se le cotice algo.
_RE_PEDIDO_COTIZACION = re.compile(
    r"cotiz|presupuest|\bquote\b|cu[aá]nto (me )?(sale|cuesta|costar[ií]a|saldr[ií]a)|"
    r"\bexcel\b|\bxlsx\b",
    re.IGNORECASE,
)

# Señales de que el modelo cotizó "de cabeza": montos, mensualidades o un
# archivo que sólo una tool puede producir. Una repregunta («¿cuántos vCPU?»)
# no trae nada de esto y se deja pasar: preguntar antes de cotizar está bien.
_RE_COTIZO_SIN_TOOL = re.compile(
    r"\$\s?\d|\bUSD\b|/\s?mes\b|mensual|\.xlsx\b|\bexcel\b|\bcsv\b",
    re.IGNORECASE,
)

_SIN_COTIZACION = (
    "NO se generó ninguna cotización ni Excel en este turno: el cotizador "
    "(cotizar_factura) no llegó a ejecutarse. Decíselo al usuario tal cual, "
    "NO inventes precios ni tablas ni links, y pedile que repita el pedido "
    "listando cada item con servicio, cantidad y tamaño."
)

_NUDGE_COTIZAR = (
    "El usuario pidió una COTIZACIÓN. Es OBLIGATORIO llamar a `cotizar_factura` "
    "con un item por renglón (kind, label, qty, size/vcpus/ram_gb según "
    "corresponda). No respondas con texto, precios ni tablas: los precios y el "
    "Excel salen de la tool. Si falta un dato, usá el default más razonable y "
    "anotalo en `note`."
)


def es_pedido_cotizacion(mensaje: str) -> bool:
    """¿El usuario pidió que se le cotice algo (y por ende el Excel)?"""
    return bool(_RE_PEDIDO_COTIZACION.search(mensaje or ""))


def _cotizo_sin_tool(texto: str) -> bool:
    return bool(_RE_COTIZO_SIN_TOOL.search(texto or ""))


async def _reintentar_cotizando(agent_loop, mensajes: list[dict], herramientas: list[dict],
                                ejecutar, on_paso):
    """Segunda vuelta con la tool forzada. Devuelve el Resultado del loop.

    Primero con `tool_choice` apuntando a cotizar_factura (lo estándar de
    OpenAI); si el backend de MaaS no lo acepta para este modelo, la llamada
    rompe y se reintenta sólo con el aviso en el system prompt. Dos requests
    como mucho, y sólo en el camino en que ya falló.
    """
    mensajes_forzados = list(mensajes)
    mensajes_forzados.insert(1, {"role": "system", "content": _NUDGE_COTIZAR})
    forzada = {"type": "function", "function": {"name": "cotizar_factura"}}
    try:
        return await agent_loop.correr(
            mensajes_forzados, herramientas, ejecutar, on_paso=on_paso,
            tool_choice_inicial=forzada,
        )
    except Exception as e:  # noqa: BLE001 — si el modelo no soporta forzar, se insiste sin forzar
        logger.warning("agente: tool_choice forzado falló (%s); reintento con aviso solo", e)
        return await agent_loop.correr(
            mensajes_forzados, herramientas, ejecutar, on_paso=on_paso,
        )


async def _correr_agente(user_message: str, on_progress=None) -> dict | None:
    """Corre el loop de tools sobre el MCP. None si no aplica (que siga el ruteo).

    El `ejecutar` que se le pasa al loop es el punto donde se valida: el nombre
    de la tool lo eligió el modelo y puede estar inventado o ser de escritura,
    así que pasa por `call_tool`, que aplica la allowlist igual que siempre.

    `on_progress` recibe un aviso por cada tool que termina. Con sub-agentes un
    turno puede tardar más de un minuto: sin esto, el usuario espera en silencio
    sin saber si está pasando algo.
    """
    if not user_message:
        return None
    # Sin acceso al MCP de la cuenta el agente igual sirve para una cosa:
    # cotizar. Cotizar no consulta la cuenta —usa el rating de BSS si hay
    # credenciales y el catálogo de lista si no—, así que negarlo por una
    # barrera que existe para no mostrar infra ajena no protege nada.
    solo_local = not _hwc_ops_allowed()
    try:
        from .agent import api_tools, local_tools
        from .agent import loop as agent_loop
        from .agent import tools as agent_tools

        catalogo_mcp = [] if solo_local else await agent_tools.tools_disponibles()
        # Las de mutación van aparte del catálogo de lectura: así no terminan
        # adentro de un sub-agente de consulta, y quedan al nivel donde el modelo
        # ve el pedido del usuario tal cual.
        mutaciones = [] if solo_local else (
            api_tools.definiciones() + await agent_tools.tools_de_escritura())
        # Si el MCP está caído (no solo_local pero catalogo_mcp vacío), NO
        # retornar None — las herramientas locales (cotizar, facturar) siguen
        # siendo útiles sin el MCP. Antes se perdían todas las locales.
        if not catalogo_mcp and not solo_local:
            logger.warning("MCP no respondió — usando sólo herramientas locales")
        # Cotizar no es una consulta a Huawei: es lógica de esta app. Va sumado
        # al catálogo del MCP —el guard de arriba sigue mirando sólo el del MCP,
        # porque las locales nunca están vacías y taparían un MCP caído—.
        catalogo = catalogo_mcp + local_tools.definiciones()

        # Snapshot del inventario: el agente arranca sabiendo qué hay en la
        # cuenta en vez de tener que listarla para orientarse. Cacheado por
        # cuenta, así que no cuesta una llamada por turno.
        import asyncio as _asyncio

        from .agent import snapshot as agent_snapshot

        contexto_cuenta = ""
        if not solo_local:
            try:
                snap = await _asyncio.to_thread(agent_snapshot.obtener)
                contexto_cuenta = agent_snapshot.como_texto(snap)
            except Exception as e:  # noqa: BLE001 — sin snapshot el agente igual anda
                logger.debug("agente: sin snapshot de cuenta: %s", e)

        # La cotización guardada sale por el mismo canal que los avisos de paso:
        # el chat la convierte en el botón de descarga del Excel. Que el link
        # llegue así y no dentro del texto del modelo es a propósito — el modelo
        # puede recortar o reescribir una URL, el evento no.
        def _artefacto(ev: dict) -> None:
            if on_progress is not None:
                on_progress(ev)

        async def ejecutar_tool(nombre: str, args: dict) -> dict:
            # Crear/borrar por API y los enterprise projects: el gate decide si
            # corre, se propone o se rechaza según el modo de la conversación.
            if api_tools.es_api(nombre) or api_tools.es_mutacion(nombre):
                return await api_tools.ejecutar(nombre, args, on_artifact=_artefacto)
            if local_tools.es_local(nombre):
                salida = await local_tools.ejecutar(nombre, args, on_artifact=_artefacto)
                # Persistir ToolLog para tools locales: sin esto una cotización
                # hecha desde el chat no deja traza de qué tool se usó ni con
                # qué args. Las tools del MCP se loguean en el handler del chat;
                # las locales se ejecutan acá adentro del loop.
                try:
                    from .. import user_ctx
                    from ..database import SessionLocal
                    from ..models import ToolLog
                    cid = user_ctx.get_conversation_id()
                    if cid is not None:
                        with SessionLocal() as db:
                            db.add(ToolLog(
                                conversation_id=cid,
                                tool_name=nombre,
                                request_payload=json.dumps(args, ensure_ascii=False)[:10000],
                                response_payload=str(salida.get("result", ""))[:10000],
                                status="success" if salida.get("ok") else "error",
                            ))
                            db.commit()
                except Exception as e:  # noqa: BLE001 — la auditoría no corta el turno
                    logger.debug("tool_log local: no se pudo persistir: %s", e)
                return salida
            return await call_tool(MCP_HUAWEI_URL, nombre, args)

        # Con sub-agentes, el principal ve un especialista por dominio; sin
        # ellos, ve las tools directamente. En los dos casos la ejecución real
        # pasa por call_tool, que revalida contra la allowlist: delegar no
        # habilita nada que el principal no pudiera hacer.
        if AGENT_SUBAGENTS:
            from .agent import subagents

            delegables = subagents.tools_de_delegacion(catalogo)
            if delegables:
                # Las locales se suman a los especialistas en vez de esconderse
                # detrás de uno: cotizar necesita los vCPU, los discos y las
                # cantidades que dijo el usuario, y a un sub-agente sólo le
                # llega una pregunta en texto. Las de finops no: van adentro
                # del especialista, que es quien sabe leer la facturación.
                herramientas = delegables + mutaciones + [
                    d for d in local_tools.definiciones()
                    if not subagents.es_de_finops(d["function"]["name"])
                ]

                async def ejecutar(nombre: str, args: dict) -> dict:
                    if subagents.es_delegacion(nombre):
                        return await subagents.delegar(nombre, args, catalogo, ejecutar_tool)
                    return await ejecutar_tool(nombre, args)
            else:
                herramientas, ejecutar = catalogo + mutaciones, ejecutar_tool
        else:
            herramientas, ejecutar = catalogo + mutaciones, ejecutar_tool

        mensajes = [{"role": "system", "content": _PROMPT_AGENTE}]
        if contexto_cuenta:
            mensajes.append({"role": "system", "content": contexto_cuenta})
        mensajes.append({"role": "user", "content": user_message})

        def _aviso(paso) -> None:
            if on_progress is None:
                return
            # Los nombres internos no le dicen nada al usuario: consultar_finops
            # es "consultando facturación".
            legible = {
                "consultar_finops": "Consultando facturación",
                "consultar_inventario": "Consultando el inventario",
                "cotizar_ecs": "Cotizando",
                "cotizar_infra": "Cotizando la infra",
                "cotizar_factura": "Cotizando la factura",
                "estimar_costo_plan": "Estimando el costo del plan",
            }.get(paso.tool, f"Consultando {paso.tool}")
            on_progress({"type": "tool_step", "tool": paso.tool, "ok": paso.ok,
                         "ms": paso.ms, "label": legible})

        res = await agent_loop.correr(mensajes, herramientas, ejecutar, on_paso=_aviso)
        cotizacion = es_pedido_cotizacion(user_message)
        if not res.pasos and cotizacion and _cotizo_sin_tool(res.texto):
            # Medido en producción: el mismo pedido ("cotizame esto en un
            # excel") un turno llamó cotizar_factura y el siguiente no, y el
            # modelo sin tools inventó precios, una URL de Excel falsa y después
            # dijo tres veces "no puedo generar archivos". Cotizar sin la tool
            # no es una opción: se vuelve a correr forzando la tool.
            logger.warning("agente: cotizó sin tool — reintento forzando cotizar_factura")
            res = await _reintentar_cotizando(agent_loop, mensajes, herramientas, ejecutar, _aviso)
        if not res.pasos:
            if cotizacion:
                # Que NO caiga al modelo sin tools: ése es el que alucina la
                # tabla y el link. Si el modelo repreguntó (faltan vCPU, cantidad)
                # esa pregunta es la respuesta; si insistió en cotizar de cabeza,
                # la respuesta dice la verdad: no hubo cotización.
                if res.texto and not _cotizo_sin_tool(res.texto):
                    return {"status": "success", "result": res.texto}
                return {"status": "error", "result": _SIN_COTIZACION}
            # El modelo no pidió ninguna tool: no es una consulta de infra. Si
            # además el MCP estaba vedado, la respuesta sigue siendo la de
            # siempre — decir por qué no se consultó la cuenta.
            return dict(_HWC_OPS_SKIP) if solo_local else None
        logger.info(
            "agente: %d paso(s) %s, %d tokens%s",
            len(res.pasos), res.tools_usadas, res.tokens,
            f", cortado por {res.corto_por}" if res.corto_por else "",
        )
        return {
            "status": "success",
            "result": res.texto,
            "tools": res.tools_usadas,
            "steps": len(res.pasos),
            # Para la traza: quien llame decide si la persiste.
            "_pasos": res.pasos,
            "_tokens": res.tokens,
            "_model": res.model,
        }
    except Exception as e:  # noqa: BLE001 — si falla, cae al ruteo de siempre
        logger.warning("agente: falló el loop (%s); sigo con el ruteo por regex", e)
        # Un pedido de cotización tampoco cae al ruteo cuando el loop rompió:
        # terminaría en el modelo sin tools, que inventa la planilla.
        if es_pedido_cotizacion(user_message):
            return {"status": "error", "result": _SIN_COTIZACION}
        # Con el MCP vedado no se cae al ruteo: ese ruteo termina consultando
        # hwc-ops, que es justo lo que la barrera de cuenta impide. Devolver el
        # skip acá deja el aislamiento igual de firme que antes de habilitar las
        # tools locales.
        return dict(_HWC_OPS_SKIP) if solo_local else None


async def call_tool(url: str, tool_name: str, arguments: dict | None = None,
                    on_progress=None, permitir_escritura: bool = False) -> dict:
    """Call a tool on an MCP server.

    If tool_name is generic ("execute"), routes by intent:
      - live read-only ops → hwc-ops MCP (MCP_HUAWEI_URL)
      - terraform registry lookup → terraform MCP (url arg)
      - else → "skipped" (the agent generates .tf locally).
    """
    arguments = arguments or {}

    if tool_name == "execute":
        user_message = arguments.get("query", "")

        # 0) Con function calling, el modelo encadena: pide una tool, ve el
        #    resultado y decide si necesita otra. Es lo que el ruteo por regex
        #    no podía hacer — elegía una y devolvía eso.
        if AGENT_TOOL_CALLING and MCP_HUAWEI_URL:
            resultado = await _correr_agente(user_message, on_progress=on_progress)
            if resultado is not None:
                return resultado

        # 1) Una sola tool (el modelo eligió pero el loop no aplicó).
        hwc_tool, hwc_args = await decide_tool_async(user_message)
        if hwc_tool and MCP_HUAWEI_URL:
            if not _hwc_ops_allowed():
                return dict(_HWC_OPS_SKIP)
            logger.info("MCP route → hwc-ops: tool=%s args=%s", hwc_tool, hwc_args)
            return await call_tool(MCP_HUAWEI_URL, hwc_tool, hwc_args)

        # 2) Terraform registry lookup → terraform MCP
        if not url:
            return {"status": "skipped", "result": "MCP URL no configurada"}
        tools = await list_tools(url)
        if not tools:
            return {"status": "error", "result": "No se encontraron tools en el servidor MCP"}
        pick = _pick_terraform_tool(user_message, tools)
        if not pick:
            return {"status": "skipped", "result": "Sin tool MCP relevante para el query"}
        tool_name, arguments = pick
        logger.info("MCP route → terraform: tool=%s args=%s", tool_name, arguments)
        # cae al bloque de abajo con el tool real sobre `url` (terraform)
    elif not url:
        return {"status": "skipped", "result": "MCP URL no configurada"}

    # GUARD: el agente sólo puede llamar tools read-only del MCP hwc-ops.
    # Los tools de escritura (ecs_create_server, vpc_delete_vpc, ...) están
    # prohibidos — la mutación de infra va por Terraform (plan/apply). Este
    # guard es la garantía real, independientemente del routing de arriba.
    if url == MCP_HUAWEI_URL and MCP_HUAWEI_URL and not _hwc_ops_allowed():
        logger.warning("MCP guard: hwc-ops bloqueado (cuenta del request != cuenta del MCP)")
        return dict(_HWC_OPS_SKIP)

    # `permitir_escritura` lo pasa únicamente `api_tools._correr`, que corre
    # DESPUÉS del arnés de permisos (aprobación o apply_auto). El modelo no
    # tiene forma de setearlo: le llega el nombre de la tool, no este flag.
    from .agent import api_tools as _api_tools
    escritura_autorizada = permitir_escritura and tool_name in _api_tools.MCP_ESCRITURA
    if url == MCP_HUAWEI_URL and tool_name not in _HWC_READONLY_TOOLS and not escritura_autorizada:
        logger.warning("MCP guard: tool '%s' no es read-only → bloqueado", tool_name)
        return {
            "status": "skipped",
            "result": (
                f"Tool '{tool_name}' es de escritura sobre Huawei Cloud y no se "
                f"invoca por MCP. Usá Terraform (plan/apply) para mutar infra."
            ),
        }

    logger.info("MCP call_tool url=%s tool=%s", url, tool_name)

    # BSS (billing) pagina hasta 5000 records → ~35s+. Timeout generoso.
    call_timeout = 120.0 if tool_name.startswith("bss_") else 30.0

    from . import tracing
    with tracing.span("mcp.call_tool", tool=tool_name, url=url):
        try:
            return await _llamar_con_pool(url, tool_name, arguments, call_timeout)
        except Exception as e:
            logger.error("MCP call_tool failed: %s", e)
            return {"status": "error", "result": str(e)}


async def _llamar_con_pool(url: str, tool_name: str, arguments: dict, call_timeout: float) -> dict:
    """`tools/call` sobre una sesión del pool. Si el server dio de baja la
    sesión, se descarta y se reintenta UNA vez con una nueva."""
    call_msg = _jsonrpc("tools/call", {"name": tool_name, "arguments": arguments})
    for reintento in (False, True):
        ses = await adquirir_sesion(url, timeout=call_timeout)
        ok = False
        try:
            # El timeout va por request: la sesión se comparte entre tools con
            # distinto presupuesto (BSS pagina y tarda; el resto no).
            resp = await ses.client.post(ses.endpoint, json=call_msg, headers=ses.headers,
                                         timeout=call_timeout)
            if _sesion_caida(resp) and not reintento:
                logger.info("mcp pool: sesión caída para %s; se reintenta con una nueva", url)
                continue
            if resp.status_code != 200:
                return {"status": "error", "result": f"HTTP {resp.status_code}: {resp.text[:300]}"}

            ok = True
            data = _parse_response(resp)
            if isinstance(data, dict) and "error" in data:
                err = data["error"]
                return {"status": "error", "result": f"Tool error: {err.get('message', err)}"}

            if isinstance(data, dict) and "result" in data:
                result = data["result"]
                if isinstance(result, dict) and "content" in result:
                    texts = [item["text"] for item in result["content"] if item.get("type") == "text"]
                    return {"status": "success", "result": "\n".join(texts) if texts else result}
                return {"status": "success", "result": result}

            return {"status": "success", "result": data}
        finally:
            await liberar_sesion(ses, ok=ok)
    return {"status": "error", "result": "la sesión MCP no se pudo restablecer"}


async def check_all() -> dict:
    """Health check de ambos MCPs (Terraform registry + Huawei Cloud Ops)."""
    tf, hw = await asyncio.gather(
        health_check(MCP_TERRAFORM_URL),
        health_check(MCP_HUAWEI_URL),
    )
    return {"terraform": tf, "huawei": hw}
