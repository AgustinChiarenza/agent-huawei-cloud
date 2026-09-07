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

Routing por intención (ver `_is_live_ops_query` / `_is_registry_query`):
  - query de **lectura** sobre recursos reales (listar ECS, qué VPC tengo…) →
    hwc-ops MCP (sólo tools read-only, nunca create/delete/update — eso va al
    pipeline terraform local).
  - query de **versión/source** de provider/módulo → terraform MCP.
  - resto → skipped (el agente genera el .tf con el pipeline local).

Transporte: Streamable HTTP (JSON-RPC 2.0 sobre POST a /mcp).
"""

import asyncio
import json
import logging
import os
import re
import uuid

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

# Con la imagen de MCP/mcp-huawei-cloud-master/hwc-ops-bss (que parchea `_get_credentials`), el MCP toma las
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
    return creds is not None and creds.access_key == MCP_HUAWEI_ACCOUNT_AK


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
    # costos / billing (→ BSS tools)
    "costo", "cost", "gasté", "gaste", "gasto", "billing", "facturación",
    "facturacion", "factura", "presupuesto", "budget",
    # acciones (van al pipeline terraform local, no a hwc-ops)
    "deploy", "desplegar", "levantar", "crear", "necesito", "quiero",
]


def needs_tool(message: str) -> bool:
    lower = message.lower()
    return any(kw in lower for kw in TOOL_KEYWORDS)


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

    notif = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    await client.post(mcp_endpoint, json=notif, headers=headers)

    return client, mcp_endpoint, headers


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
        client, endpoint, headers = await _mcp_session(url)
        try:
            msg = _jsonrpc("tools/list")
            resp = await client.post(endpoint, json=msg, headers=headers)
            if resp.status_code != 200:
                logger.warning("tools/list failed: HTTP %d", resp.status_code)
                return []
            data = _parse_response(resp)
            if isinstance(data, dict) and "result" in data:
                return data["result"].get("tools", [])
            return []
        finally:
            await client.aclose()
    except Exception as e:
        logger.error("list_tools failed for %s: %s", url, e)
        return []


# --- Routing por intención para el tool genérico "execute" ---

# Recursos de Huawei Cloud → tool read-only del MCP hwc-ops. Sólo tools de
# lectura (list/show); las acciones (create/delete/update) NO se rutean
# automáticamente — esas van al pipeline terraform local para generar .tf.
_HWC_RESOURCE_TOOLS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"\b(ecs|servidor(?:es)?|server|instancia)\b", re.I), "ecs_list_servers"),
    (re.compile(r"\bvpc\b", re.I), "vpc_list_vpcs"),
    (re.compile(r"\b(subnet|subred)\b", re.I), "vpc_list_subnets"),
    (re.compile(r"\b(eip|ip\s+p[úu]blica|public\s*ip)\b", re.I), "eip_list_public_ips"),
    (re.compile(r"\b(obs|bucket|balde)\b", re.I), "obs_list_buckets"),
    (re.compile(r"\b(evs|volume|disco)\b", re.I), "evs_list_volumes"),
    (re.compile(r"\b(flavor|tipo\s+de\s+instancia)\b", re.I), "ecs_list_flavors"),
    (re.compile(r"\b(imagen|image|ims)\b", re.I), "ims_list_images"),
    (re.compile(r"\b(elb|load\s*balancer|balanceador)\b", re.I), "elb_list_loadbalancers"),
    (re.compile(r"\b(dns|zona|zone)\b", re.I), "dns_list_zones"),
    (re.compile(r"\b(cbr|backup|resguardo)\b", re.I), "cbr_list_vaults"),
    (re.compile(r"\b(ces|alarma|alarm)\b", re.I), "ces_list_alarms"),
    (re.compile(r"\b(cts|trace|auditor[íi]a)\b", re.I), "cts_list_traces"),
    (re.compile(r"\b(lts|log|grupo\s+de\s+log)\b", re.I), "lts_list_log_groups"),
    (re.compile(r"\b(iam|proyecto|project|usuario)\b", re.I), "iam_get_current_user_or_projects"),
]

# Verbos de lectura. Sin un verbo de lectura no ruteamos a hwc-ops (evita
# disparar lookups ruidosos ante "ecs" a secas en medio de un prompt de IaC).
_READ_VERBS = re.compile(
    r"\b(list|listar|mostrar|ver|show|tengo|tienes|cuantos?|cuántos?|qu[ée]|status|estado|existen|hay)\b",
    re.I,
)
# Verbos de generación/acción → NO ruteamos a hwc-ops (van al pipeline terraform).
_GEN_VERBS = re.compile(
    r"\b(crear|generar|levantar|deploy|desplegar|borrar|eliminar|delete|update|actualizar|aplicar|apply|plan)\b",
    re.I,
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


def _is_live_ops_query(query: str) -> bool:
    """True si el query pide listar/ver recursos reales de Huawei Cloud."""
    if not query or _GEN_VERBS.search(query):
        return False
    has_resource = any(p.search(query) for p, _ in _HWC_RESOURCE_TOOLS)
    return has_resource and bool(_READ_VERBS.search(query))


def _pick_hwc_tool(query: str) -> tuple[str, dict] | None:
    """Elige un tool read-only de hwc-ops + args (región) para el query."""
    for pattern, tool in _HWC_RESOURCE_TOOLS:
        if pattern.search(query):
            return tool, {"region": _hwc_region()}
    return None


# --- Cost / billing routing → BSS tools (hwc-ops MCP extendido) ---
_COST_RE = re.compile(
    r"\b(costo|cost|gast[ée]|gasto|billing|facturaci[oó]n|factura|cu[aá]nto gast|presupuesto|budget)\b",
    re.I,
)
# "por servicio" / "desglose" → breakdown; si no, total.
_BREAKDOWN_RE = re.compile(r"\b(por\s+servicio|desglose|breakdown|detalle|por\s+recurso)\b", re.I)
_CYCLE_RE = re.compile(r"\b(20\d{2})[-/](\d{1,2})\b")


def _is_cost_query(query: str) -> bool:
    return bool(query) and bool(_COST_RE.search(query))


def _pick_bss_tool(query: str) -> tuple[str, dict]:
    """Elige un tool BSS + args (cycle) para el query de costos."""
    m = _CYCLE_RE.search(query or "")
    cycle = f"{m.group(1)}-{int(m.group(2)):02d}" if m else None
    if _BREAKDOWN_RE.search(query or ""):
        return "bss_cycle_breakdown", ({"cycle": cycle} if cycle else {})
    return "bss_total_cost", ({"cycle": cycle} if cycle else {})


# --- Seam de decisión -------------------------------------------------------

# Con AGENT_TOOL_CALLING=1 la decisión la toma el modelo, viendo el catálogo
# real de tools del MCP. En 0 sigue el ruteo por regex, que es lo que había.
# Están las dos para poder compararlas con los mismos evals antes de cortar.
AGENT_TOOL_CALLING = os.getenv("AGENT_TOOL_CALLING", "0") == "1"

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

    Punto único de decisión, separado de la ejecución a propósito. Con
    AGENT_TOOL_CALLING=1 la toma el modelo con el catálogo real del MCP; si no,
    la regex de siempre. `(None, {})` = no va al MCP (generación de infra,
    charla suelta).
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
        except Exception as e:  # noqa: BLE001 — si el modelo falla, cae a la regex
            logger.warning("decide_tool: function calling falló (%s); uso el ruteo por regex", e)

    return _decide_tool_regex(query)


def _decide_tool_regex(query: str) -> tuple[str | None, dict]:
    """El ruteo de siempre. Queda como fallback y como punto de comparación."""
    if not query:
        return None, {}
    if _is_cost_query(query):
        return _pick_bss_tool(query)
    if _is_live_ops_query(query):
        pick = _pick_hwc_tool(query)
        if pick:
            return pick[0], pick[1]
    return None, {}


def decide_tool(query: str) -> tuple[str | None, dict]:
    """Versión sync — sólo la regex. Para llamadores que no son async."""
    return _decide_tool_regex(query)


# ---------------------------------------------------------------------------
# Allowlist DURO de tools read-only del MCP hwc-ops que el agente puede invocar.
# Defense-in-depth: los tools de escritura (create/delete/update/batch_start/
# stop/reboot/attach/bind) NUNCA se rutean — la mutación de infra va por
# Terraform (plan/apply), nunca por el MCP. Aunque el routing cambiara y pickeara
# un tool de escritura, el guard en call_tool lo bloquea.
# ---------------------------------------------------------------------------
_HWC_READONLY_TOOLS: frozenset[str] = frozenset(
    [tool for _, tool in _HWC_RESOURCE_TOOLS]
    + [
        # tools read-only extra que no están en _HWC_RESOURCE_TOOLS pero son
        # seguros por si se agregan al routing futuro:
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
    "usuario usando las herramientas disponibles, que son de SÓLO LECTURA sobre "
    "su cuenta. Encadená las que necesites: podés consultar una y usar el "
    "resultado para decidir la siguiente.\n"
    "- Si el pedido es CREAR, MODIFICAR o BORRAR infraestructura, no uses "
    "herramientas: eso va por Terraform. Decilo y no inventes que lo hiciste.\n"
    "- Si es una pregunta conceptual, respondé sin herramientas.\n"
    "- Respondé en español, conciso, con los datos concretos que obtuviste."
)


async def _correr_agente(user_message: str) -> dict | None:
    """Corre el loop de tools sobre el MCP. None si no aplica (que siga el ruteo).

    El `ejecutar` que se le pasa al loop es el punto donde se valida: el nombre
    de la tool lo eligió el modelo y puede estar inventado o ser de escritura,
    así que pasa por `call_tool`, que aplica la allowlist igual que siempre.
    """
    if not user_message:
        return None
    if not _hwc_ops_allowed():
        return dict(_HWC_OPS_SKIP)
    try:
        from .agent import loop as agent_loop
        from .agent import tools as agent_tools

        catalogo = await agent_tools.tools_disponibles()
        if not catalogo:
            return None

        async def ejecutar(nombre: str, args: dict) -> dict:
            return await call_tool(MCP_HUAWEI_URL, nombre, args)

        res = await agent_loop.correr(
            [{"role": "system", "content": _PROMPT_AGENTE},
             {"role": "user", "content": user_message}],
            catalogo, ejecutar,
        )
        if not res.pasos:
            # El modelo no pidió ninguna tool: no es una consulta de infra.
            return None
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
        }
    except Exception as e:  # noqa: BLE001 — si falla, cae al ruteo de siempre
        logger.warning("agente: falló el loop (%s); sigo con el ruteo por regex", e)
        return None


async def call_tool(url: str, tool_name: str, arguments: dict | None = None) -> dict:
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
            resultado = await _correr_agente(user_message)
            if resultado is not None:
                return resultado

        # 1) Ops live y costos → hwc-ops MCP. La decisión vive en decide_tool.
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

    if url == MCP_HUAWEI_URL and tool_name not in _HWC_READONLY_TOOLS:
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
            client, endpoint, headers = await _mcp_session(url, timeout=call_timeout)
            try:
                call_msg = _jsonrpc("tools/call", {"name": tool_name, "arguments": arguments})
                resp = await client.post(endpoint, json=call_msg, headers=headers)

                if resp.status_code != 200:
                    return {"status": "error", "result": f"HTTP {resp.status_code}: {resp.text[:300]}"}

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
                await client.aclose()
        except Exception as e:
            logger.error("MCP call_tool failed: %s", e)
            return {"status": "error", "result": str(e)}


async def check_all() -> dict:
    """Health check de ambos MCPs (Terraform registry + Huawei Cloud Ops)."""
    tf, hw = await asyncio.gather(
        health_check(MCP_TERRAFORM_URL),
        health_check(MCP_HUAWEI_URL),
    )
    return {"terraform": tf, "huawei": hw}
