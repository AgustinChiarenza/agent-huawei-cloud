"""Sub-agentes: delegar a un especialista con tools acotadas.

Lo que importa verificar: que el especialista sólo vea SUS tools, que el ruido
se quede adentro (al principal vuelve el texto, no el JSON crudo), y que delegar
no habilite nada — los permisos no se relajan al bajar un nivel.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")

import pytest

from app.agent import loop as agent_loop
from app.agent import subagents


def _tool(nombre):
    return {"type": "function", "function": {"name": nombre, "description": "", "parameters": {}}}


CATALOGO = [
    _tool("bss_total_cost"), _tool("bss_cycle_breakdown"), _tool("finops_historial"),
    _tool("finops_diario"), _tool("finops_comparar"), _tool("finops_top_recursos"),
    _tool("ecs_list_servers"), _tool("vpc_list_vpcs"), _tool("evs_list_volumes"),
]


@pytest.fixture
def modelo(monkeypatch):
    estado = {"respuestas": [], "tools_vistas": []}

    async def fake(messages, model=None, temperature=0.7, tools=None, tool_choice=None):
        estado["tools_vistas"].append([t["function"]["name"] for t in (tools or [])])
        msg = estado["respuestas"].pop(0)
        if tools is None and msg.get("tool_calls"):
            msg = {"content": msg.get("content") or "cierre"}
        return msg, {"total_tokens": 5}

    monkeypatch.setattr(agent_loop.maas_client, "chat_completion_message", fake)
    return estado


def _pide(nombre, args='{}'):
    return {"content": "", "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": nombre, "arguments": args}}]}


def test_el_principal_ve_un_especialista_por_dominio():
    delegables = subagents.tools_de_delegacion(CATALOGO)
    nombres = {d["function"]["name"] for d in delegables}
    assert nombres == {"consultar_finops", "consultar_inventario"}
    # Y NO ve las tools crudas: ése es el punto de la delegación.
    assert "bss_total_cost" not in nombres


def test_no_ofrece_un_especialista_sin_tools():
    """Sin el MCP de billing arriba, consultar_finops sería una promesa vacía."""
    solo_inventario = [_tool("ecs_list_servers")]
    nombres = {d["function"]["name"] for d in subagents.tools_de_delegacion(solo_inventario)}
    assert nombres == {"consultar_inventario"}


async def test_el_especialista_solo_ve_sus_tools(modelo):
    modelo["respuestas"] = [_pide("bss_total_cost"), {"content": "Gastaste 412 USD."}]

    async def ejecutar(n, a):
        return {"status": "ok", "result": "300 fee records crudos..."}

    await subagents.delegar("consultar_finops", {"pregunta": "cuánto gasté?"}, CATALOGO, ejecutar)

    vistas = modelo["tools_vistas"][0]
    assert set(vistas) == {"bss_total_cost", "bss_cycle_breakdown", "finops_historial",
                           "finops_diario", "finops_comparar", "finops_top_recursos"}
    assert "ecs_list_servers" not in vistas, "el de finops no tiene por qué ver el inventario"


async def test_el_finops_sabe_que_dia_es_y_que_hay_meses_cerrados(modelo, monkeypatch):
    """"Cuánto gasté en diciembre" no dice el año, y un modelo sin fecha lo
    resuelve con el año de su entrenamiento. Y en producción contestó "sólo
    tengo visibilidad del mes actual" cuando las tools aceptan `cycle` y
    cachean los meses cerrados: eso tiene que estar dicho en su prompt."""
    visto = {}

    async def fake(messages, model=None, temperature=0.7, tools=None, tool_choice=None):
        visto["system"] = messages[0]["content"]
        return {"content": "Gastaste 412 USD."}, {"total_tokens": 5}

    monkeypatch.setattr(agent_loop.maas_client, "chat_completion_message", fake)

    async def ejecutar(n, a):
        raise AssertionError("no hace falta ejecutar nada")

    await subagents.delegar("consultar_finops", {"pregunta": "cuánto gasté en diciembre?"},
                            CATALOGO, ejecutar)
    import datetime as dt
    hoy = dt.datetime.now(dt.UTC)
    assert f"Hoy es {hoy:%Y-%m-%d}" in visto["system"]
    assert f"ciclo corriente es {hoy:%Y-%m}" in visto["system"]
    assert "`cycle`" in visto["system"] and "meses cerrados" in visto["system"]


async def test_al_principal_vuelve_el_texto_no_el_ruido(modelo):
    """El resultado crudo se queda adentro del sub-agente. Ése es el objetivo."""
    crudo = "x" * 5000
    modelo["respuestas"] = [_pide("bss_total_cost"), {"content": "Gastaste 412 USD, 60% en ECS."}]

    async def ejecutar(n, a):
        return {"status": "ok", "result": crudo}

    r = await subagents.delegar("consultar_finops", {"pregunta": "cuánto gasté?"}, CATALOGO, ejecutar)

    assert r["status"] == "success"
    assert r["result"] == "Gastaste 412 USD, 60% en ECS."
    assert crudo not in r["result"]
    assert r["subagente"] == "finops"
    assert r["tools"] == ["bss_total_cost"]


async def test_el_especialista_encadena_dentro_de_su_dominio(modelo):
    modelo["respuestas"] = [
        _pide("vpc_list_vpcs"), _pide("evs_list_volumes"), {"content": "2 VPCs y 5 discos."}]

    async def ejecutar(n, a):
        return {"status": "ok", "result": f"datos de {n}"}

    r = await subagents.delegar("consultar_inventario", {"pregunta": "qué tengo?"}, CATALOGO, ejecutar)
    assert r["tools"] == ["vpc_list_vpcs", "evs_list_volumes"]


async def test_el_sub_agente_ejecuta_por_el_mismo_camino(modelo):
    """Delegar no relaja permisos: la ejecución pasa por el mismo call_tool."""
    modelo["respuestas"] = [_pide("bss_total_cost"), {"content": "ok"}]
    pasaron_por_aca = []

    async def ejecutar(n, a):
        pasaron_por_aca.append(n)
        return {"status": "ok", "result": "x"}

    await subagents.delegar("consultar_finops", {"pregunta": "?"}, CATALOGO, ejecutar)
    assert pasaron_por_aca == ["bss_total_cost"]


async def test_tiene_su_propio_presupuesto(modelo):
    """Un especialista enroscado no puede quemar el turno del principal."""
    modelo["respuestas"] = [_pide("bss_total_cost") for _ in range(10)] + [{"content": "cierre"}]

    async def ejecutar(n, a):
        return {"status": "ok", "result": "x"}

    r = await subagents.delegar("consultar_finops", {"pregunta": "?"}, CATALOGO, ejecutar)
    assert len(r["tools"]) == subagents.ESPECIALISTAS["finops"]["max_pasos"]


async def test_especialista_desconocido_no_rompe():
    async def ejecutar(n, a):
        return {}

    r = await subagents.delegar("consultar_astrologia", {"pregunta": "?"}, CATALOGO, ejecutar)
    assert r["status"] == "error"


async def test_sin_pregunta_no_delega():
    async def ejecutar(n, a):
        return {}

    r = await subagents.delegar("consultar_finops", {}, CATALOGO, ejecutar)
    assert r["status"] == "error"


def test_reconoce_las_tools_de_delegacion():
    assert subagents.es_delegacion("consultar_finops") is True
    assert subagents.es_delegacion("consultar_inventario") is True
    assert subagents.es_delegacion("bss_total_cost") is False
    assert subagents.es_delegacion("consultar_lo_que_sea") is False
