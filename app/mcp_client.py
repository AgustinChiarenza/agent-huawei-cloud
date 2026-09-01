"""
Client for the remote Terraform MCP (Model Context Protocol) server.

Esta app tiene un único agente (Terraform Assistant) que usa el MCP de Terraform
(registro de módulos / lookups de versiones). Se eliminó todo el routing de
herramientas de Huawei Cloud (ECS/VPC/EIP/...) y de Gmail que pertenecían a los
agentes legacy.

Transporte: Streamable HTTP (JSON-RPC 2.0 sobre POST a /mcp), con fallback a
HTTP JSON simple. Para soporte MCP completo (sesiones, SSE, notificaciones),
usar el SDK `mcp`.
"""

import os
import re
import json
import asyncio
import logging
import uuid
import httpx

logger = logging.getLogger(__name__)

MCP_TERRAFORM_URL = os.getenv("MCP_TERRAFORM_URL", "").rstrip("/")

# Keywords que activan el lookup en el MCP de Terraform. Mantenemos la lista
# corta: solo cosas que el MCP de Terraform sabe resolver (versiones/source de
# módulos y providers). El resto se resuelve con el pipeline local.
TOOL_KEYWORDS = [
    "terraform", "infraestructura", "modulo", "módulo", "module",
    "provider", "huaweicloud", "ecs", "vpc", "obs", "rds", "elb",
    "deploy", "desplegar", "levantar", "crear", "necesito", "quiero",
]


def needs_tool(message: str) -> bool:
    lower = message.lower()
    return any(kw in lower for kw in TOOL_KEYWORDS)


def get_mcp_url_for_agent(agent_name: str) -> str:
    """Solo el agente Terraform tiene MCP asociado."""
    if "terraform" in agent_name.lower():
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


# Keywords que mapean a tools del MCP de Terraform (registro de módulos).
_TF_TOOL_HINTS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"module|modulo|módulo|provider|huaweicloud", re.IGNORECASE), "get_latest_module_version"),
]


def _pick_terraform_tool(query: str, tools: list[dict]) -> dict | None:
    """Elige una tool del MCP de Terraform relevante al query, por nombre.

    A diferencia de la versión multi-agente, no cae back a tools[0] (eso llamaba
    una tool arbitraria y generaba ruido). Si no hay match claro, devuelve None
    y el agente genera el .tf sin MCP.
    """
    if not query or not tools:
        return None
    names = {t["name"]: t for t in tools}
    for pattern, target in _TF_TOOL_HINTS:
        if pattern.search(query) and target in names:
            return names[target]
    return None


async def call_tool(url: str, tool_name: str, arguments: dict | None = None) -> dict:
    """Call a tool on the remote Terraform MCP server.

    If tool_name is generic ("execute"), it lists available tools and picks one
    relevant to the query (terraform registry lookup). If none matches, returns
    "skipped" so the agent proceeds without MCP instead of calling a random tool.
    """
    if not url:
        return {"status": "skipped", "result": "MCP URL no configurada"}

    arguments = arguments or {}
    logger.info("MCP call_tool url=%s tool=%s", url, tool_name)

    if tool_name == "execute":
        user_message = arguments.get("query", "")
        tools = await list_tools(url)
        if not tools:
            return {"status": "error", "result": "No se encontraron tools en el servidor MCP"}

        real_tool = _pick_terraform_tool(user_message, tools)
        if not real_tool:
            # Sin match claro → no llamamos una tool arbitraria. El agente
            # genera el .tf con el pipeline local.
            return {"status": "skipped", "result": "Sin tool MCP relevante para el query"}
        tool_name = real_tool["name"]
        arguments = {}

    try:
        client, endpoint, headers = await _mcp_session(url)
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
    """Health check del único MCP relevante (Terraform)."""
    tf = await health_check(MCP_TERRAFORM_URL)
    return {"terraform": tf}
