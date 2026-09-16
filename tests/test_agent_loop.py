"""Loop de tools: presupuesto, validación y encadenamiento.

Sin LLM: se le pasa un cliente falso que devuelve las respuestas que queremos.
Lo que se prueba acá es la mecánica del loop, que es donde vive la diferencia
entre "el modelo llama tools" y "podés dejarlo suelto contra una cuenta".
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

TOOLS = [{"type": "function", "function": {"name": "ecs_list_servers", "parameters": {}}}]


def _pide(nombre, args='{"region": "la-south-2"}', id_="c1"):
    return {"content": "", "tool_calls": [
        {"id": id_, "type": "function", "function": {"name": nombre, "arguments": args}}]}


def _responde(texto):
    return {"content": texto}


@pytest.fixture
def modelo(monkeypatch):
    """Encola respuestas del modelo y registra lo que se le mandó."""
    estado = {"respuestas": [], "vistos": []}

    async def fake(messages, model=None, temperature=0.7, tools=None, tool_choice=None):
        estado["vistos"].append({"messages": list(messages), "tools": tools})
        msg = estado["respuestas"].pop(0)
        if tools is None and msg.get("tool_calls"):
            # Un modelo llamado SIN tools no puede pedir tools. El loop usa
            # justamente eso para forzar el cierre cuando se acaba el
            # presupuesto, así que el doble tiene que respetarlo.
            msg = {"content": msg.get("content") or "Con lo que llegué a ver: ..."}
        return msg, {"total_tokens": 10}

    monkeypatch.setattr(agent_loop.maas_client, "chat_completion_message", fake)
    return estado


async def _correr(ejecutar, **kw):
    return await agent_loop.correr(
        [{"role": "user", "content": "listame las ECS"}], TOOLS, ejecutar, **kw
    )


async def test_sin_tool_calls_devuelve_el_texto(modelo):
    modelo["respuestas"] = [_responde("Una VPC es una red virtual.")]
    llamadas = []

    async def ejecutar(n, a):
        llamadas.append(n)
        return {"status": "ok", "result": ""}

    res = await _correr(ejecutar)
    assert res.texto == "Una VPC es una red virtual."
    assert llamadas == [], "no debía ejecutar ninguna tool"


async def test_ejecuta_la_tool_y_le_devuelve_el_resultado_al_modelo(modelo):
    modelo["respuestas"] = [_pide("ecs_list_servers"), _responde("Tenés 3 ECS.")]

    async def ejecutar(n, a):
        return {"status": "ok", "result": "ecs-1, ecs-2, ecs-3"}

    res = await _correr(ejecutar)
    assert res.texto == "Tenés 3 ECS."
    assert res.tools_usadas == ["ecs_list_servers"]

    # El resultado tiene que haber vuelto al modelo como mensaje role=tool.
    ultimo = modelo["vistos"][-1]["messages"]
    assert any(m.get("role") == "tool" and "ecs-1" in m["content"] for m in ultimo)
    # Y el assistant con los tool_calls tiene que estar antes, o el modelo se pierde.
    assert any(m.get("role") == "assistant" and m.get("tool_calls") for m in ultimo)


async def test_encadena_varias_tools(modelo):
    """Lo que el ruteo por regex no podía: usar un resultado para pedir el siguiente."""
    modelo["respuestas"] = [
        _pide("vpc_list_vpcs", id_="c1"),
        _pide("ecs_list_servers", id_="c2"),
        _responde("La VPC vpc-1 tiene 2 ECS."),
    ]
    async def ejecutar(n, a):
        return {"status": "ok", "result": f"datos de {n}"}

    res = await _correr(ejecutar)
    assert res.tools_usadas == ["vpc_list_vpcs", "ecs_list_servers"]
    assert res.texto == "La VPC vpc-1 tiene 2 ECS."


async def test_corta_por_presupuesto_de_pasos(modelo):
    """Un modelo enroscado no puede quemar la sesión."""
    modelo["respuestas"] = [_pide("ecs_list_servers") for _ in range(10)] + [_responde("listo")]

    async def ejecutar(n, a):
        return {"status": "ok", "result": "x"}

    res = await _correr(ejecutar, max_pasos=3)
    assert len(res.pasos) == 3
    assert res.corto_por == "presupuesto"
    assert res.texto, "tiene que cerrar con una respuesta, no dejar el turno vacío"
    # El cierre se pide SIN tools: es lo que evita que siga encadenando.
    assert modelo["vistos"][-1]["tools"] is None


async def test_un_error_de_tool_no_corta_el_turno(modelo):
    modelo["respuestas"] = [_pide("ecs_list_servers"), _responde("No pude consultarlas.")]

    async def ejecutar(n, a):
        raise RuntimeError("el MCP no responde")

    res = await _correr(ejecutar)
    assert res.texto == "No pude consultarlas."
    assert res.pasos[0].ok is False
    assert "el MCP no responde" in res.pasos[0].resultado


async def test_argumentos_no_parseables_no_rompen(modelo):
    modelo["respuestas"] = [_pide("ecs_list_servers", args="{esto no es json"), _responde("ok")]
    vistos = []

    async def ejecutar(n, a):
        vistos.append(a)
        return {"status": "ok", "result": "x"}

    res = await _correr(ejecutar)
    assert vistos == [{}], "argumentos rotos → dict vacío, no una excepción"
    assert res.texto == "ok"


async def test_cuenta_los_tokens(modelo):
    modelo["respuestas"] = [_pide("ecs_list_servers"), _responde("ok")]

    async def ejecutar(n, a):
        return {"status": "ok", "result": "x"}

    res = await _correr(ejecutar)
    assert res.tokens == 20, "suma el uso de cada llamada al modelo"


async def test_le_pasa_las_tools_al_modelo(modelo):
    modelo["respuestas"] = [_responde("hola")]

    async def ejecutar(n, a):
        return {}

    await _correr(ejecutar)
    assert modelo["vistos"][0]["tools"] == TOOLS


async def test_avisa_de_cada_paso_apenas_ocurre(modelo):
    """Sin esto, una corrida en background se ve como '0 pasos' hasta terminar."""
    modelo["respuestas"] = [_pide("a"), _pide("b"), _responde("listo")]
    avisados = []

    async def ejecutar(n, a):
        # El callback del paso anterior ya tiene que haber corrido.
        avisados.append(("ejecutando", n, len(avisados)))
        return {"status": "ok", "result": "x"}

    res = await agent_loop.correr(
        [{"role": "user", "content": "x"}], TOOLS, ejecutar,
        on_paso=lambda p: avisados.append(("paso", p.tool, p.ok)),
    )
    tipos = [a[0] for a in avisados]
    assert tipos == ["ejecutando", "paso", "ejecutando", "paso"], avisados
    assert len(res.pasos) == 2


async def test_un_observador_roto_no_corta_el_turno(modelo):
    modelo["respuestas"] = [_pide("a"), _responde("igual respondo")]

    async def ejecutar(n, a):
        return {"status": "ok", "result": "x"}

    def observador_roto(paso):
        raise RuntimeError("la base se cayó")

    res = await agent_loop.correr(
        [{"role": "user", "content": "x"}], TOOLS, ejecutar, on_paso=observador_roto,
    )
    assert res.texto == "igual respondo"


def _pide_varias(*nombres):
    return {"content": "", "tool_calls": [
        {"id": f"c{i}", "type": "function",
         "function": {"name": n, "arguments": "{}"}} for i, n in enumerate(nombres)]}


async def test_ejecuta_las_tools_de_una_vuelta_en_paralelo(modelo):
    """En serie, "cuánto gasté y qué ECS tengo" tarda la suma de las dos."""
    import asyncio
    import time
    modelo["respuestas"] = [_pide_varias("bss_total_cost", "ecs_list_servers"), _responde("listo")]

    async def ejecutar(n, a):
        await asyncio.sleep(0.3)
        return {"status": "ok", "result": n}

    t0 = time.monotonic()
    res = await _correr(ejecutar)
    transcurrido = time.monotonic() - t0

    assert len(res.pasos) == 2
    assert transcurrido < 0.55, f"tardó {transcurrido:.2f}s: parece que corrieron en serie"


async def test_el_orden_de_las_respuestas_sigue_al_de_los_pedidos(modelo):
    """El modelo espera una respuesta por cada tool_call, en su orden — aunque
    la segunda termine antes que la primera."""
    import asyncio
    modelo["respuestas"] = [_pide_varias("lenta", "rapida"), _responde("ok")]

    async def ejecutar(n, a):
        await asyncio.sleep(0.3 if n == "lenta" else 0.01)
        return {"status": "ok", "result": f"datos de {n}"}

    res = await _correr(ejecutar)

    assert res.tools_usadas == ["lenta", "rapida"]
    ultimo = modelo["vistos"][-1]["messages"]
    tools = [m for m in ultimo if m.get("role") == "tool"]
    assert [t["name"] for t in tools] == ["lenta", "rapida"]
    assert tools[0]["tool_call_id"] == "c0" and tools[1]["tool_call_id"] == "c1"


async def test_si_una_falla_las_otras_igual_responden(modelo):
    modelo["respuestas"] = [_pide_varias("buena", "rota"), _responde("ok")]

    async def ejecutar(n, a):
        if n == "rota":
            raise RuntimeError("se cayó")
        return {"status": "ok", "result": "datos"}

    res = await _correr(ejecutar)
    estados = {p.tool: p.ok for p in res.pasos}
    assert estados == {"buena": True, "rota": False}


async def test_avisa_de_la_rapida_sin_esperar_a_la_lenta(modelo):
    """Con dos tools en paralelo (17s y 42s medidos en producción), esperar al
    gather hacía que los dos avisos aparecieran juntos al final."""
    import asyncio
    modelo["respuestas"] = [_pide_varias("lenta", "rapida"), _responde("ok")]
    avisos = []

    async def ejecutar(n, a):
        await asyncio.sleep(0.3 if n == "lenta" else 0.02)
        return {"status": "ok", "result": n}

    async def correr():
        return await agent_loop.correr(
            [{"role": "user", "content": "x"}], TOOLS, ejecutar,
            on_paso=lambda p: avisos.append(p.tool),
        )

    tarea = asyncio.create_task(correr())
    await asyncio.sleep(0.15)          # a mitad de camino
    assert avisos == ["rapida"], f"la rápida ya tenía que haber avisado: {avisos}"
    await tarea
    assert avisos == ["rapida", "lenta"]


async def test_si_afirma_haber_consultado_sin_tools_se_avisa(modelo):
    """Medido en producción: "acabo de usar tus credenciales para consultar
    BSS… 0,797 USD/h" sin ninguna tool en el turno. El texto se conserva (no
    se reescribe al modelo) pero queda marcado como no verificado."""
    modelo["respuestas"] = [_responde(
        "Acabo de usar tus credenciales para consultar en tiempo real la tarifa "
        "de BSS: rds.pg.c6.2xlarge.4.ha sale 0,797 USD/h."
    )]

    async def ejecutar(n, a):
        raise AssertionError("no debería ejecutar nada")

    res = await _correr(ejecutar)
    assert res.pasos == []
    assert "no se ejecutó ninguna herramienta" in res.texto
    assert res.texto.startswith("Acabo de usar")


async def test_un_gasto_con_numero_sin_tools_es_inventado(modelo):
    """Medido en producción: "Tu gasto total en diciembre de 2025 fue de
    2,847.23 USD" con desglose por servicio, sin ninguna tool en el turno.
    Sólo BSS sabe cuánto gastó la cuenta: sin pasos, el número es inventado."""
    modelo["respuestas"] = [_responde(
        "Tu gasto total en diciembre de 2025 fue de 2,847.23 USD. ECS: 850.00 USD."
    )]

    async def ejecutar(n, a):
        raise AssertionError("no debería ejecutar nada")

    res = await _correr(ejecutar)
    assert "no se ejecutó ninguna herramienta" in res.texto
    assert res.texto.startswith("Tu gasto total")


async def test_una_respuesta_normal_sin_tools_no_lleva_aviso(modelo):
    modelo["respuestas"] = [_responde("Una VPC es una red virtual aislada.")]

    async def ejecutar(n, a):
        raise AssertionError("no debería ejecutar nada")

    res = await _correr(ejecutar)
    assert "⚠️" not in res.texto


async def test_con_tool_ejecutada_la_afirmacion_es_legitima(modelo):
    modelo["respuestas"] = [_pide("bss_total_cost"),
                            _responde("Precio obtenido vía BSS: 12 USD.")]

    async def ejecutar(n, a):
        return {"status": "ok", "result": "12"}

    res = await _correr(ejecutar)
    assert "⚠️" not in res.texto


# --- Los resultados de las tools se normalizan y validan ---------------------


async def test_el_error_de_una_tool_local_le_llega_al_modelo(modelo):
    """Las tools locales devuelven `ok`/`error`; el loop leía sólo `status`/
    `result` y el modelo recibía "(sin resultado)": no sabía qué corregir."""
    modelo["respuestas"] = [_pide("cotizar_ecs"), _responde("Falta el flavor.")]

    async def ejecutar(n, a):
        return {"ok": False, "error": "falta el flavor", "regiones_sugeridas": ["la-south-2"]}

    res = await _correr(ejecutar)
    assert res.pasos[0].ok is False
    tool_msg = [m for m in modelo["vistos"][-1]["messages"] if m.get("role") == "tool"][0]
    assert "falta el flavor" in tool_msg["content"]
    assert "la-south-2" in tool_msg["content"], "las sugerencias viajan con el error"


async def test_un_resultado_local_exitoso_va_en_json_y_se_memoiza(modelo):
    modelo["respuestas"] = [_pide("cotizar_ecs"), _pide("cotizar_ecs", id_="c2"), _responde("ok")]
    llamadas = []

    async def ejecutar(n, a):
        llamadas.append(n)
        return {"ok": True, "result": {"lines": [], "totales_por_moneda": {"USD": 1.5}, "nota": None}}

    res = await _correr(ejecutar)
    assert res.pasos[0].ok is True
    assert len(llamadas) == 1, "la repetida sale del memo"
    tool_msg = [m for m in modelo["vistos"][1]["messages"] if m.get("role") == "tool"][0]
    # JSON, no repr de Python: `null` y comillas dobles.
    assert '"nota": null' in tool_msg["content"] and "'" not in tool_msg["content"]


def test_normalizar_salida_avisa_cuando_falta_la_forma_esperada(caplog):
    import logging
    with caplog.at_level(logging.WARNING, logger="app.agent.loop"):
        out = agent_loop._normalizar_salida("cotizar_ecs", {"ok": True, "result": {"otra_cosa": 1}})
    assert out["status"] == "success"
    assert any("sin los campos" in r.message and "totales_por_moneda" in r.message for r in caplog.records)


@pytest.mark.parametrize("salida", ["texto suelto", None, 42, {"nada": 1}, {"status": "raro", "result": "x"}])
def test_normalizar_salida_convierte_lo_malformado_en_error(salida):
    out = agent_loop._normalizar_salida("t", salida)
    assert out["status"] == "error" and out["result"]


def test_normalizar_salida_respeta_las_formas_conocidas():
    assert agent_loop._normalizar_salida("t", {"status": "ok", "result": "r"}) == {"status": "success", "result": "r"}
    assert agent_loop._normalizar_salida("t", {"status": "skipped", "result": "r"})["status"] == "skipped"
    assert agent_loop._normalizar_salida("t", {"ok": False, "error": "e"}) == {"status": "error", "result": "e"}


async def test_tool_choice_inicial_solo_en_la_primera_vuelta(modelo):
    """Forzada en todas las vueltas, el modelo nunca podría cerrar con texto."""
    modelo["respuestas"] = [_pide("ecs_list_servers"), _responde("listo")]
    forzada = {"type": "function", "function": {"name": "ecs_list_servers"}}
    vistos = []

    async def fake(messages, model=None, temperature=0.7, tools=None, tool_choice=None):
        vistos.append(tool_choice)
        return modelo["respuestas"].pop(0), {"total_tokens": 1}

    agent_loop.maas_client.chat_completion_message = fake

    async def ejecutar(nombre, args):
        return {"status": "success", "result": []}

    res = await _correr(ejecutar, tool_choice_inicial=forzada)
    assert res.tools_usadas == ["ecs_list_servers"]
    assert vistos == [forzada, "auto"]
