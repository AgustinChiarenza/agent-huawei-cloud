"""Puente MCP → function calling.

Lo que importa acá: que el modelo NUNCA vea una tool de escritura. Que no la vea
no alcanza como barrera —podría inventar el nombre y `call_tool` la rechaza
igual— pero es la primera línea y tiene que sostenerse.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")

import pytest

from app import mcp_client
from app.agent import tools as agent_tools

CRUDAS = [
    {"name": "ecs_list_servers", "description": "Lista ECS",
     "inputSchema": {"type": "object", "properties": {"region": {"type": "string"}}}},
    {"name": "ecs_delete_server", "description": "Borra una ECS",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "vpc_delete_vpc", "description": "Borra una VPC", "inputSchema": {}},
    {"name": "bss_total_cost", "description": "Costo total", "inputSchema": {}},
]


@pytest.fixture(autouse=True)
def limpio():
    agent_tools.limpiar_cache()
    yield
    agent_tools.limpiar_cache()


@pytest.fixture
def mcp(monkeypatch):
    estado = {"llamadas": 0, "tools": CRUDAS}

    async def fake(url):
        estado["llamadas"] += 1
        return estado["tools"]

    monkeypatch.setattr(mcp_client, "list_tools", fake)
    return estado


async def test_filtra_las_tools_de_escritura(mcp):
    defs = await agent_tools.tools_disponibles("http://mcp")
    nombres = {d["function"]["name"] for d in defs}
    assert "ecs_list_servers" in nombres
    assert "bss_total_cost" in nombres
    assert "ecs_delete_server" not in nombres, "el modelo no puede ver tools de escritura"
    assert "vpc_delete_vpc" not in nombres


async def test_traduce_al_formato_de_function_calling(mcp):
    defs = await agent_tools.tools_disponibles("http://mcp")
    d = next(d for d in defs if d["function"]["name"] == "ecs_list_servers")
    assert d["type"] == "function"
    assert d["function"]["description"] == "Lista ECS"
    # El inputSchema del MCP ya es JSON Schema: va tal cual a `parameters`.
    assert d["function"]["parameters"]["properties"]["region"]["type"] == "string"


async def test_una_tool_sin_schema_no_rompe(mcp):
    mcp["tools"] = [{"name": "bss_total_cost", "description": "x"}]
    defs = await agent_tools.tools_disponibles("http://mcp")
    assert defs[0]["function"]["parameters"] == {"type": "object", "properties": {}}


async def test_cachea_el_catalogo(mcp):
    await agent_tools.tools_disponibles("http://mcp")
    await agent_tools.tools_disponibles("http://mcp")
    assert mcp["llamadas"] == 1, "el catálogo no cambia entre requests"


async def test_refrescar_ignora_el_cache(mcp):
    await agent_tools.tools_disponibles("http://mcp")
    await agent_tools.tools_disponibles("http://mcp", refrescar=True)
    assert mcp["llamadas"] == 2


async def test_si_el_mcp_no_responde_devuelve_vacio(monkeypatch):
    async def rota(url):
        raise RuntimeError("caído")

    monkeypatch.setattr(mcp_client, "list_tools", rota)
    assert await agent_tools.tools_disponibles("http://mcp") == []


async def test_sin_url_no_intenta_nada(monkeypatch):
    monkeypatch.setattr(mcp_client, "MCP_HUAWEI_URL", "")
    assert await agent_tools.tools_disponibles() == []
