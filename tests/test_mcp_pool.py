"""Pool de sesiones MCP (`mcp_client`).

Cada tool call abría una sesión nueva: initialize + notifications/initialized
antes del tools/call. Con el agente encadenando 3-5 tools por turno era la
mitad de los requests al MCP. Lo que se cuida acá: que la segunda llamada
reuse la sesión, que dos cuentas no compartan una (los headers llevan las
creds), que una sesión que el server dio de baja se descarte y se reintente,
que el TTL venza y que el pool no crezca sin tope.
"""
import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")

import pytest

from app import credentials, mcp_client

URL = "http://hwc-ops:8080"


class _Resp:
    def __init__(self, status=200, body=None, text=""):
        self.status_code = status
        self.headers = {"mcp-session-id": "s-1", "content-type": "application/json"}
        self._body = body if body is not None else {"result": {"content": [{"type": "text", "text": "ok"}]}}
        self.text = text

    def json(self):
        return self._body


class _Server:
    """Cuenta initializes y calls; puede dar de baja la sesión una vez."""
    def __init__(self):
        self.inits = 0
        self.calls = 0
        self.cerrados = 0
        self.caer_una_vez = False

    def cliente(self):
        server = self

        class _Client:
            def __init__(self, *a, **kw):
                self.cerrado = False

            async def post(self, endpoint, json=None, headers=None, timeout=None):
                metodo = (json or {}).get("method")
                if metodo == "initialize":
                    server.inits += 1
                    return _Resp()
                if metodo == "notifications/initialized":
                    return _Resp(status=202)
                if metodo == "tools/call":
                    # Un request real tarda: sin ceder el loop, `gather` los
                    # correría uno atrás del otro y el test de paralelismo
                    # no probaría nada.
                    await asyncio.sleep(0.01)
                    if server.caer_una_vez:
                        server.caer_una_vez = False
                        return _Resp(status=404, text="Session not found")
                    server.calls += 1
                    return _Resp()
                if metodo == "tools/list":
                    return _Resp(body={"result": {"tools": [{"name": "t"}]}})
                return _Resp()

            async def aclose(self):
                self.cerrado = True
                server.cerrados += 1

        return _Client


@pytest.fixture
def server(monkeypatch):
    s = _Server()
    monkeypatch.setattr(mcp_client.httpx, "AsyncClient", s.cliente())
    monkeypatch.setattr(mcp_client, "MCP_HUAWEI_URL", URL)
    monkeypatch.setattr(mcp_client, "MCP_HUAWEI_PER_REQUEST_CREDS", True)
    monkeypatch.setattr(mcp_client, "_hwc_ops_allowed", lambda: True)
    monkeypatch.setattr(mcp_client, "_HWC_READONLY_TOOLS", {"ecs_list_servers"})
    return s


async def test_la_segunda_llamada_reusa_la_sesion(server):
    r1 = await mcp_client.call_tool(URL, "ecs_list_servers", {})
    r2 = await mcp_client.call_tool(URL, "ecs_list_servers", {})
    assert r1["status"] == "success" and r2["status"] == "success"
    assert server.inits == 1 and server.calls == 2


async def test_list_tools_tambien_pasa_por_el_pool(server):
    await mcp_client.list_tools(URL)
    await mcp_client.call_tool(URL, "ecs_list_servers", {})
    assert server.inits == 1


async def test_dos_cuentas_no_comparten_sesion(server):
    """Los headers de la sesión llevan las creds del request: una sesión de A
    no puede atender a B."""
    await mcp_client.call_tool(URL, "ecs_list_servers", {})
    credentials.set_credentials("HPUAOTRACUENTA9", "otra-secret", "la-south-2")
    await mcp_client.call_tool(URL, "ecs_list_servers", {})
    assert server.inits == 2


async def test_una_sesion_dada_de_baja_se_descarta_y_se_reintenta(server):
    await mcp_client.call_tool(URL, "ecs_list_servers", {})
    server.caer_una_vez = True
    r = await mcp_client.call_tool(URL, "ecs_list_servers", {})
    assert r["status"] == "success"
    assert server.inits == 2, "la vieja se tiró y se abrió una nueva"
    assert server.cerrados == 1


async def test_un_error_http_no_devuelve_la_sesion_al_pool(server, monkeypatch):
    await mcp_client.call_tool(URL, "ecs_list_servers", {})
    assert sum(len(v) for v in mcp_client._pool.values()) == 1
    ses = await mcp_client.adquirir_sesion(URL)
    await mcp_client.liberar_sesion(ses, ok=False)
    assert sum(len(v) for v in mcp_client._pool.values()) == 0
    assert server.cerrados == 1


async def test_el_ttl_vence(server, monkeypatch):
    await mcp_client.call_tool(URL, "ecs_list_servers", {})
    monkeypatch.setattr(mcp_client, "MCP_SESSION_TTL_SEC", 0.0)
    await mcp_client.call_tool(URL, "ecs_list_servers", {})
    assert server.inits == 2 and server.cerrados == 1


async def test_el_pool_no_crece_sin_tope(server, monkeypatch):
    monkeypatch.setattr(mcp_client, "MCP_POOL_MAX_IDLE", 2)
    sesiones = [await mcp_client.adquirir_sesion(URL) for _ in range(4)]
    assert server.inits == 4
    for s in sesiones:
        await mcp_client.liberar_sesion(s)
    assert sum(len(v) for v in mcp_client._pool.values()) == 2
    assert server.cerrados == 2


async def test_llamadas_en_paralelo_no_comparten_una_sesion_a_la_vez(server):
    """El loop ejecuta tools en paralelo: cada una tiene que tener SU sesión
    mientras corre (una sesión atiende un request por vez)."""
    await asyncio.gather(*(mcp_client.call_tool(URL, "ecs_list_servers", {}) for _ in range(3)))
    assert server.inits == 3
    # Y después quedan las tres libres para reusar.
    await mcp_client.call_tool(URL, "ecs_list_servers", {})
    assert server.inits == 3


async def test_cerrar_pool_cierra_todo(server):
    await mcp_client.call_tool(URL, "ecs_list_servers", {})
    await mcp_client.cerrar_pool()
    assert server.cerrados == 1 and mcp_client._pool == {}
