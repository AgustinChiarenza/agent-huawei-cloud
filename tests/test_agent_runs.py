"""Corridas en background: el loop que sobrevive al turno.

Lo que importa: que el run devuelva un id al toque (no que cuelgue el request),
que persista su traza a medida que avanza, que se pueda cancelar, y que corra
con las credenciales del usuario que lo pidió — los ContextVars no cruzan a la
task, y ése es el bug que ya apareció tres veces en este proyecto.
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
_TEST_DB = Path("/tmp/hwc_iac_test_runs.db")
if _TEST_DB.exists():
    _TEST_DB.unlink()
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_TEST_DB}")

import pytest

from app import credentials, mcp_client
from app.agent import runs
from app.agent import tools as agent_tools
from app.database import Base, SessionLocal, engine
from app.models import AgentRun


@pytest.fixture(autouse=True)
async def fresh_db():
    Base.metadata.create_all(bind=engine)
    yield
    # `runs._tasks` es de módulo y sobrevive al test. Un run que quedó vivo
    # sigue escribiendo mientras el test siguiente ya dropeó y recreó las
    # tablas: de ahí salían los dos flakes de este archivo, que fallaban uno
    # de cada tres y nunca el mismo. Se cancelan y se esperan ANTES del drop.
    pendientes = [t for t in runs._tasks.values() if not t.done()]
    for t in pendientes:
        t.cancel()
    if pendientes:
        await asyncio.gather(*pendientes, return_exceptions=True)
    runs._tasks.clear()

    Base.metadata.drop_all(bind=engine)
    credentials.clear()
    agent_tools.limpiar_cache()


@pytest.fixture
def agente(monkeypatch):
    """MCP con dos tools y un modelo que pide una y responde."""
    estado = {"creds_vistas": None, "respuestas": None}

    async def fake_tools(url=None, refrescar=False):
        return [{"type": "function", "function": {"name": "ecs_list_servers",
                                                  "description": "", "parameters": {}}}]

    monkeypatch.setattr(agent_tools, "tools_disponibles", fake_tools)
    monkeypatch.setattr(mcp_client, "MCP_HUAWEI_URL", "http://mcp")
    monkeypatch.setattr(mcp_client, "AGENT_SUBAGENTS", False)

    async def fake_call_tool(url, nombre, args=None):
        # Las credenciales del usuario tienen que estar acá adentro.
        c = credentials.resolve_creds()
        estado["creds_vistas"] = c.access_key if c else None
        return {"status": "ok", "result": "ecs-1, ecs-2"}

    monkeypatch.setattr(mcp_client, "call_tool", fake_call_tool)

    from app.agent import loop as agent_loop

    async def fake_modelo(messages, model=None, temperature=0.7, tools=None, tool_choice=None):
        if estado["respuestas"]:
            return estado["respuestas"].pop(0), {"total_tokens": 7}
        return {"content": "Tenés 2 ECS."}, {"total_tokens": 7}

    monkeypatch.setattr(agent_loop.maas_client, "chat_completion_message", fake_modelo)
    return estado


def _pide(nombre):
    return {"content": "", "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": nombre, "arguments": "{}"}}]}


# 5s alcanzaba corriendo este archivo solo, pero no con la suite entera
# compitiendo por el event loop: el run terminaba bien y el helper se rendía
# antes. Un timeout de test mide "no cuelga", no "es rápido".
async def _esperar(run_id, timeout=20.0):
    for _ in range(int(timeout * 20)):
        await asyncio.sleep(0.05)
        with SessionLocal() as db:
            r = db.query(AgentRun).filter(AgentRun.id == run_id).first()
            if r and r.status != "running":
                return r
    raise AssertionError("el run no terminó a tiempo")


async def test_devuelve_el_id_sin_esperar_a_que_termine(agente):
    agente["respuestas"] = [_pide("ecs_list_servers")]
    credentials.set_credentials("AK-USUARIO", "SK", "la-south-2")

    run_id = runs.lanzar(1, None, "listame las ECS")
    assert isinstance(run_id, int)

    with SessionLocal() as db:
        r = db.query(AgentRun).filter(AgentRun.id == run_id).first()
        assert r.status == "running", "el request no puede esperar al agente"

    r = await _esperar(run_id)
    assert r.status == "done"
    assert r.result == "Tenés 2 ECS."


async def test_persiste_la_traza(agente):
    agente["respuestas"] = [_pide("ecs_list_servers")]
    credentials.set_credentials("AK-USUARIO", "SK", "la-south-2")

    r = await _esperar(runs.lanzar(1, None, "listame las ECS"))
    pasos = runs.como_dict(r)["steps"]
    assert len(pasos) == 1
    assert pasos[0]["tool"] == "ecs_list_servers"
    assert pasos[0]["ok"] is True
    assert "ms" in pasos[0]
    assert r.tokens > 0


async def test_corre_con_las_credenciales_del_usuario(agente):
    """Los ContextVars no cruzan a la task: sin republicarlas, el run va sin cuenta."""
    agente["respuestas"] = [_pide("ecs_list_servers")]
    credentials.set_credentials("AK-DEL-USUARIO", "SK", "la-south-2")

    run_id = runs.lanzar(1, None, "listame las ECS")
    credentials.clear()          # el request terminó y limpió su contexto
    await _esperar(run_id)

    assert agente["creds_vistas"] == "AK-DEL-USUARIO"


async def test_sin_herramientas_falla_con_un_motivo(agente, monkeypatch):
    async def sin_tools(url=None, refrescar=False):
        return []

    monkeypatch.setattr(agent_tools, "tools_disponibles", sin_tools)
    credentials.set_credentials("AK", "SK", "la-south-2")

    r = await _esperar(runs.lanzar(1, None, "algo"))
    assert r.status == "failed"
    assert "MCP" in r.error


async def test_se_puede_cancelar(agente, monkeypatch):
    from app.agent import loop as agent_loop

    async def lento(*a, **kw):
        await asyncio.sleep(30)
        return {"content": "tarde"}, {}

    monkeypatch.setattr(agent_loop.maas_client, "chat_completion_message", lento)
    credentials.set_credentials("AK", "SK", "la-south-2")

    run_id = runs.lanzar(1, None, "algo largo")
    await asyncio.sleep(0.1)
    assert runs.cancelar(run_id) is True

    r = await _esperar(run_id)
    assert r.status == "cancelled"


async def test_cancelar_uno_que_ya_terminó_devuelve_false(agente):
    agente["respuestas"] = [_pide("ecs_list_servers")]
    credentials.set_credentials("AK", "SK", "la-south-2")
    run_id = runs.lanzar(1, None, "x")
    await _esperar(run_id)
    assert runs.cancelar(run_id) is False


async def test_un_error_del_agente_queda_registrado(agente, monkeypatch):
    from app.agent import loop as agent_loop

    async def rota(*a, **kw):
        raise RuntimeError("MaaS caído")

    monkeypatch.setattr(agent_loop.maas_client, "chat_completion_message", rota)
    credentials.set_credentials("AK", "SK", "la-south-2")

    r = await _esperar(runs.lanzar(1, None, "algo"))
    assert r.status == "failed"
    assert "MaaS caído" in r.error
