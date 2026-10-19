"""Cotizar DESDE EL CHAT: que la tool llegue al modelo y que el Excel se pueda bajar.

Dos cosas que se rompieron en silencio y que este archivo fija:

1. **La tool tiene que estar en el catálogo del turno de chat.** Existía y
   funcionaba, pero sólo la veía el agente de background: en el chat el catálogo
   eran las tools del MCP, y con sub-agentes el principal veía únicamente a los
   especialistas. Resultado: pedir "cotizame 3 ECS" en el chat no cotizaba nada
   y el modelo contestaba de memoria.
2. **Del chat tiene que salir el Excel.** Cotizar y mostrar una tabla deja al
   que cotiza copiando números a mano.
"""
import io
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")
_TEST_DB = Path("/tmp/hwc_quote_chat_test.db")
if _TEST_DB.exists():
    _TEST_DB.unlink()
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_TEST_DB}")

import pytest

from app import file_extractor, mcp_client, user_ctx
from app.agent import local_tools, subagents
from app.database import Base, SessionLocal, engine
from app.models import Quote, User


@pytest.fixture(autouse=True)
def fresh_db():
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)


@pytest.fixture
def usuario():
    """Un usuario en contexto: cotizar desde el chat guarda a nombre de alguien."""
    with SessionLocal() as db:
        u = User(email="chat@example.com", password_hash="x")
        db.add(u)
        db.commit()
        db.refresh(u)
        uid = u.id
    user_ctx.set_user_id(uid)
    yield uid
    user_ctx.set_user_id(None)


# --- El catálogo que ve el modelo -------------------------------------------


def test_las_tools_locales_existen():
    nombres = {d["function"]["name"] for d in local_tools.definiciones()}
    assert nombres == {"cotizar_ecs", "cotizar_infra", "cotizar_factura", "estimar_costo_plan",
                       "finops_historial", "finops_diario", "finops_comparar",
                       "finops_top_recursos"}
    for n in nombres:
        assert local_tools.es_local(n)


def test_cotizar_no_se_delega_a_un_subagente():
    """Un especialista recibe una pregunta en texto: perdería los vCPU, los
    discos y las cantidades que dijo el usuario."""
    catalogo = local_tools.definiciones() + [
        {"type": "function", "function": {"name": "ecs_list_servers",
                                          "description": "", "parameters": {}}},
    ]
    delegables = subagents.tools_de_delegacion(catalogo)
    nombres = {d["function"]["name"] for d in delegables}
    assert "cotizar_ecs" not in nombres
    assert "consultar_inventario" in nombres  # el resto sí se delega
    # La local de finops sí va adentro del especialista: con ella sola ya hay
    # un FinOps que ofrecer, aunque el MCP de billing no esté.
    assert "consultar_finops" in nombres


@pytest.mark.asyncio
async def test_finops_historial_compara_meses_en_una_llamada(monkeypatch):
    """"Compará los últimos 6 meses" eran 6 llamadas en serie a
    bss_cycle_breakdown con presupuesto de 8 pasos (una tardó 78 s en
    producción). Una llamada trae los ciclos, el desglose y el delta."""
    from app import obs_billing

    def falso_historial(months=6):
        assert months == 3
        return {"cycles": ["2026-07", "2026-08", "2026-09"], "series": [
            {"cycle": "2026-07", "total": None, "resource_count": None},
            {"cycle": "2026-08", "total": 12.5, "resource_count": 3,
             "by_service": [{"service_type": "hws.service.type.modelarts",
                             "label": "ModelArts", "amount": 10.0},
                            {"service_type": "hws.service.type.ebs", "label": "EVS", "amount": 2.5}]},
            {"cycle": "2026-09", "total": 63.0, "resource_count": 5,
             "by_service": [{"service_type": "hws.service.type.modelarts",
                             "label": "ModelArts", "amount": 60.56}]},
        ], "total": 75.5, "peak": {"cycle": "2026-09", "total": 63.0}, "fetched_at": 0}

    monkeypatch.setattr(obs_billing, "billing_history", falso_historial)
    r = await local_tools.ejecutar("finops_historial", {"months": 3})
    assert r["ok"], r
    ciclos = r["result"]["cycles"]
    assert [c["cycle"] for c in ciclos] == ["2026-07", "2026-08", "2026-09"]
    assert ciclos[0]["total"] is None and "sin datos" in ciclos[0]["note"]
    assert "delta_vs_previous" not in ciclos[1], "sin mes anterior con datos no hay delta"
    assert ciclos[2]["delta_vs_previous"] == 50.5
    assert ciclos[2]["by_service"] == [{"service": "ModelArts", "amount": 60.56}]
    assert r["result"]["peak"] == {"cycle": "2026-09", "total": 63.0}


@pytest.mark.asyncio
async def test_finops_historial_sin_bss_devuelve_el_error_no_una_excepcion(monkeypatch):
    from app import obs_billing
    from app.obs_client import ObsError

    def rompe(months=6):
        raise ObsError("No hay credenciales")

    monkeypatch.setattr(obs_billing, "billing_history", rompe)
    r = await local_tools.ejecutar("finops_historial", {})
    assert r == {"ok": False, "error": "No hay credenciales"}


@pytest.mark.asyncio
async def test_finops_diario_trae_el_dia_a_dia_con_pico_y_promedio(monkeypatch):
    """"¿Cuánto gasté ayer?" no tenía tool: el FinOps contestaba con el total
    del ciclo o con una cifra propia. Una llamada trae la serie diaria del
    rango, el día más caro y el promedio, ya calculados."""
    from app import obs_billing

    visto = {}

    def falso_diario(start_date=None, end_date=None):
        visto["rango"] = (start_date, end_date)
        return {"available": True, "start_date": start_date, "end_date": end_date,
                "currency": "USD", "total": 9.0, "resource_count": 2,
                "days": [
                    {"date": "2026-09-14", "total": 2.0, "by_service": {"ECS": 2.0}},
                    {"date": "2026-09-15", "total": 5.0, "by_service": {"ECS": 2.0, "EVS": 3.0}},
                    {"date": "2026-09-16", "total": 2.0, "by_service": {"ECS": 2.0}},
                ],
                "by_service": [{"service_type": "hws.service.type.ec2", "label": "ECS",
                                "amount": 6.0, "resource_count": 1, "resources": []},
                               {"service_type": "hws.service.type.ebs", "label": "EVS",
                                "amount": 3.0, "resource_count": 1, "resources": []}],
                "fetched_at": 0}

    monkeypatch.setattr(obs_billing, "bss_daily_breakdown", falso_diario)
    r = await local_tools.ejecutar("finops_diario",
                                   {"start_date": "2026-09-14", "end_date": "2026-09-16"})
    assert r["ok"], r
    assert visto["rango"] == ("2026-09-14", "2026-09-16")
    res = r["result"]
    assert [d["date"] for d in res["days"]] == ["2026-09-14", "2026-09-15", "2026-09-16"]
    assert res["total"] == 9.0 and res["days_with_spend"] == 3
    assert res["peak_day"] == {"date": "2026-09-15", "total": 5.0}
    assert res["avg_per_day"] == 3.0
    assert res["by_service"] == [{"service": "ECS", "amount": 6.0}, {"service": "EVS", "amount": 3.0}]
    # Los recursos por servicio del dashboard no viajan: el modelo no los necesita.
    assert "resources" not in str(res["by_service"])


@pytest.mark.asyncio
async def test_finops_diario_con_days_cuenta_desde_hoy(monkeypatch):
    """Sin fechas, `days` arma el rango terminando hoy e incluyéndolo: 7 días
    son 7 fechas, no 8."""
    import datetime as dt

    from app import obs_billing

    visto = {}

    def falso_diario(start_date=None, end_date=None):
        visto["rango"] = (start_date, end_date)
        return {"available": True, "days": [], "by_service": []}

    monkeypatch.setattr(obs_billing, "bss_daily_breakdown", falso_diario)
    r = await local_tools.ejecutar("finops_diario", {"days": 7})
    assert r["ok"], r
    hoy = dt.datetime.now(dt.UTC).date()
    assert visto["rango"] == ((hoy - dt.timedelta(days=6)).isoformat(), hoy.isoformat())
    assert r["result"]["peak_day"] is None and r["result"]["avg_per_day"] == 0.0
    assert "sin serie diaria" in r["result"]["note"]


@pytest.mark.asyncio
async def test_finops_diario_rechaza_rangos_malos_sin_llamar_a_bss(monkeypatch):
    from app import obs_billing

    def no_deberia(start_date=None, end_date=None):
        raise AssertionError("no tenía que llegar a BSS")

    monkeypatch.setattr(obs_billing, "bss_daily_breakdown", no_deberia)
    r = await local_tools.ejecutar("finops_diario", {"start_date": "ayer"})
    assert not r["ok"] and "YYYY-MM-DD" in r["error"]
    r = await local_tools.ejecutar("finops_diario",
                                   {"start_date": "2026-09-10", "end_date": "2026-09-01"})
    assert not r["ok"] and "posterior" in r["error"]
    r = await local_tools.ejecutar("finops_diario",
                                   {"start_date": "2026-01-01", "end_date": "2026-09-01"})
    assert not r["ok"] and "finops_historial" in r["error"]
    r = await local_tools.ejecutar("finops_diario", {"days": "muchos"})
    assert not r["ok"] and "entero" in r["error"]
    # `days: 0` se convertía en el default de 30 sin decir nada.
    r = await local_tools.ejecutar("finops_diario", {"days": 0})
    assert not r["ok"] and "al menos 1" in r["error"]


@pytest.mark.asyncio
async def test_finops_diario_sin_bss_devuelve_el_error_no_una_excepcion(monkeypatch):
    from app import obs_billing

    def sin_bss(start_date=None, end_date=None):
        return {"available": False, "error": "BSS no disponible o SDK no instalado"}

    monkeypatch.setattr(obs_billing, "bss_daily_breakdown", sin_bss)
    r = await local_tools.ejecutar("finops_diario", {})
    assert r == {"ok": False, "error": "BSS no disponible o SDK no instalado"}


def _breakdown(cycle, servicios):
    """Un `bss_cycle_breakdown` de juguete: {label: [(id, name, amount), ...]}."""
    by_service = []
    for label, recursos in servicios.items():
        by_service.append({
            "service_type": f"hws.service.type.{label.lower()}", "label": label,
            "amount": round(sum(a for _, _, a in recursos), 2),
            "resource_count": len(recursos),
            "resources": [{"id": i, "name": n, "amount": a, "hours": 720.0,
                           "unit_price": round(a / 720, 6), "unit": "USD/h",
                           "region": "LA-Santiago", "resource_type": label,
                           "deleted": None} for i, n, a in recursos],
        })
    return {"cycle": cycle, "available": True,
            "total": round(sum(s["amount"] for s in by_service), 2),
            "resource_count": sum(s["resource_count"] for s in by_service),
            "by_service": by_service, "fetched_at": 0}


@pytest.mark.asyncio
async def test_finops_comparar_explica_el_delta_por_servicio_y_por_recurso(monkeypatch):
    """"Por qué agosto salió más caro que julio" eran dos breakdowns y una
    resta recurso por recurso que el modelo hacía mal. La resta la hace el
    código: servicio que explica el delta, recurso nuevo, recurso que
    desapareció, recurso que cambió de monto — ordenado por impacto."""
    from app import obs_billing

    ciclos = {
        "2026-07": _breakdown("2026-07", {
            "ECS": [("vm-1", "web", 50.0), ("vm-2", "batch", 30.0)],
            "EVS": [("vol-1", "web-disk", 5.0)],
        }),
        "2026-08": _breakdown("2026-08", {
            "ECS": [("vm-1", "web", 50.0), ("vm-3", "gpu-train", 200.0)],
            "EVS": [("vol-1", "web-disk", 8.0)],
            "NAT": [("nat-1", "nat-prod", 12.0)],
        }),
    }
    pedidos = []

    def falso_breakdown(cycle=None):
        pedidos.append(cycle)
        return ciclos[cycle]

    monkeypatch.setattr(obs_billing, "bss_cycle_breakdown", falso_breakdown)
    r = await local_tools.ejecutar("finops_comparar", {"cycle": "2026-08"})
    assert r["ok"], r
    assert sorted(pedidos) == ["2026-07", "2026-08"], "el anterior se infiere solo"
    res = r["result"]
    assert (res["cycle"], res["previous_cycle"]) == ("2026-08", "2026-07")
    assert (res["total"], res["previous_total"], res["delta"]) == (270.0, 85.0, 185.0)
    assert res["delta_pct"] == 217.6
    # Por servicio, el que más explica primero.
    assert [(s["service"], s["delta"]) for s in res["by_service"]] == [
        ("ECS", 170.0), ("NAT", 12.0), ("EVS", 3.0)]
    # Por recurso: la GPU es nueva, batch desapareció, el disco subió.
    rec = res["resources"]
    assert [(x["name"], x["amount"]) for x in rec["new"]] == [("gpu-train", 200.0), ("nat-prod", 12.0)]
    assert [(x["name"], x["amount"]) for x in rec["gone"]] == [("batch", 30.0)]
    assert rec["changed"] == [{"name": "web-disk", "service": "EVS", "region": "LA-Santiago",
                               "amount": 8.0, "previous_amount": 5.0, "delta": 3.0}]
    assert (rec["new_count"], rec["gone_count"], rec["changed_count"]) == (2, 1, 1)


@pytest.mark.asyncio
async def test_finops_comparar_valida_los_ciclos_sin_llamar_a_bss(monkeypatch):
    from app import obs_billing

    def no_deberia(cycle=None):
        raise AssertionError("no tenía que llegar a BSS")

    monkeypatch.setattr(obs_billing, "bss_cycle_breakdown", no_deberia)
    r = await local_tools.ejecutar("finops_comparar", {"cycle": "agosto"})
    assert not r["ok"] and "YYYY-MM" in r["error"]
    r = await local_tools.ejecutar("finops_comparar", {"cycle": "2026-08", "previous_cycle": "2026-08"})
    assert not r["ok"] and "distinto" in r["error"]
    # Enero compara contra diciembre del año anterior, no contra "2026-00".
    assert local_tools._ciclo_anterior("2026-01") == "2025-12"


@pytest.mark.asyncio
async def test_finops_comparar_sin_datos_en_un_ciclo_lo_dice(monkeypatch):
    from app import obs_billing

    def falso_breakdown(cycle=None):
        if cycle == "2026-08":
            return _breakdown(cycle, {"ECS": [("vm-1", "web", 50.0)]})
        return {"cycle": cycle, "available": False, "total": None, "by_service": [], "fetched_at": 0}

    monkeypatch.setattr(obs_billing, "bss_cycle_breakdown", falso_breakdown)
    r = await local_tools.ejecutar("finops_comparar", {"cycle": "2026-08"})
    assert r == {"ok": False, "error": "BSS no tiene datos para 2026-07"}


@pytest.mark.asyncio
async def test_finops_top_recursos_rankea_chato_con_porcentaje(monkeypatch):
    """"Cuál es el ECS más caro" recibía 200 recursos en 12 grupos para que
    el modelo los ordenara. Acá vienen chatos, ordenados, recortados y con su
    parte del total."""
    from app import obs_billing

    bd = _breakdown("2026-09", {
        "ECS": [("vm-1", "web", 50.0), ("vm-2", "batch", 30.0)],
        "EVS": [("vol-1", "web-disk", 20.0)],
    })
    monkeypatch.setattr(obs_billing, "bss_cycle_breakdown", lambda cycle=None: bd)

    r = await local_tools.ejecutar("finops_top_recursos", {"cycle": "2026-09", "limit": 2})
    assert r["ok"], r
    res = r["result"]
    assert [(x["name"], x["service"], x["share_pct"]) for x in res["top"]] == [
        ("web", "ECS", 50.0), ("batch", "ECS", 30.0)]
    assert res["total"] == 100.0 and res["resource_count"] == 3
    assert (res["top_total"], res["top_share_pct"]) == (80.0, 80.0)
    assert res["top"][0]["hours"] == 720.0 and res["top"][0]["region"] == "LA-Santiago"

    # Filtrar por servicio acepta la etiqueta o el service_type de BSS.
    r = await local_tools.ejecutar("finops_top_recursos", {"cycle": "2026-09", "service": "evs"})
    assert [x["name"] for x in r["result"]["top"]] == ["web-disk"]
    r = await local_tools.ejecutar("finops_top_recursos",
                                   {"cycle": "2026-09", "service": "hws.service.type.evs"})
    assert [x["name"] for x in r["result"]["top"]] == ["web-disk"]
    # Un servicio sin gasto lo dice y lista los que sí tienen.
    r = await local_tools.ejecutar("finops_top_recursos", {"cycle": "2026-09", "service": "RDS"})
    assert not r["ok"] and "ecs, evs" in r["error"]


@pytest.mark.asyncio
async def test_finops_top_recursos_valida_sin_llamar_a_bss(monkeypatch):
    from app import obs_billing

    def no_deberia(cycle=None):
        raise AssertionError("no tenía que llegar a BSS")

    monkeypatch.setattr(obs_billing, "bss_cycle_breakdown", no_deberia)
    r = await local_tools.ejecutar("finops_top_recursos", {"cycle": "09/2026"})
    assert not r["ok"] and "YYYY-MM" in r["error"]
    r = await local_tools.ejecutar("finops_top_recursos", {"limit": "todos"})
    assert not r["ok"] and "entero" in r["error"]
    r = await local_tools.ejecutar("finops_top_recursos", {"limit": 0})
    assert not r["ok"] and "al menos 1" in r["error"]


@pytest.mark.asyncio
async def test_el_chat_le_ofrece_cotizar_al_modelo(monkeypatch):
    """Regresión de la falla real: con sub-agentes prendidos el principal veía
    sólo `consultar_*` y cotizar era inalcanzable desde el chat."""
    from app.agent import loop as agent_loop
    from app.agent import tools as agent_tools

    visto = {}

    async def falso_catalogo(*a, **kw):
        return [{"type": "function", "function": {"name": "ecs_list_servers",
                                                  "description": "", "parameters": {}}}]

    async def falso_loop(mensajes, herramientas, ejecutar, **kw):
        visto["nombres"] = {h["function"]["name"] for h in herramientas}
        return agent_loop.Resultado(texto="listo", pasos=[])

    monkeypatch.setattr(mcp_client, "_hwc_ops_allowed", lambda: True)
    monkeypatch.setattr(mcp_client, "AGENT_SUBAGENTS", True)
    monkeypatch.setattr(agent_tools, "tools_disponibles", falso_catalogo)
    monkeypatch.setattr(agent_loop, "correr", falso_loop)

    await mcp_client._correr_agente("che cotizame 3 ECS de 4 vCPU")
    assert "cotizar_ecs" in visto["nombres"]
    assert "cotizar_infra" in visto["nombres"]
    # La local de finops NO: va adentro de consultar_finops, como las bss_*.
    assert "finops_historial" not in visto["nombres"]
    assert "finops_diario" not in visto["nombres"]
    assert "finops_comparar" not in visto["nombres"]
    assert "finops_top_recursos" not in visto["nombres"]
    assert "consultar_finops" in visto["nombres"]


def test_pedir_una_cotizacion_dispara_las_tools():
    """`needs_tool` es el portón: si no matchea, el turno ni llega al agente."""
    assert mcp_client.needs_tool("che cotizame 3 ECS 2gb 4vCPU")
    assert mcp_client.needs_tool("cuánto sale una máquina de 8 vCPU?")
    assert not mcp_client.needs_tool("hola, todo bien?")


def test_preguntar_por_plata_en_ingles_o_con_un_ciclo_llega_al_agente():
    """Medido en producción: "How much did I spend in 2025-12?" no matcheaba
    ninguna keyword (había "gasté" y "cost", no "spend"), el turno fue al
    modelo pelado y contestó un desglose de 2.847 USD que no salió de ningún
    lado. Un ciclo escrito alcanza solo, sin palabra clave."""
    assert mcp_client.needs_tool("How much did I spend in 2025-12?")
    assert mcp_client.needs_tool("what was my bill last month? spending by service")
    assert mcp_client.needs_tool("cuánto pagué en agosto?")
    assert mcp_client.needs_tool("y en 2026-03?")
    assert not mcp_client.needs_tool("y en 2026-13?"), "13 no es un mes"
    # Lo diario también es plata: sin "gasto" en la frase igual tiene que entrar.
    assert mcp_client.needs_tool("mostrame la evolución por día de septiembre")
    assert mcp_client.needs_tool("daily breakdown of this week")
    # "Por qué subió" y "cuál es el más caro" tampoco decían "gasto".
    assert mcp_client.needs_tool("por qué subió la factura este mes?")
    assert mcp_client.needs_tool("cuál es el recurso más caro que tengo?")
    assert mcp_client.needs_tool("top 10 most expensive resources")


# --- Cotizar desde el chat deja el Excel ------------------------------------


@pytest.mark.asyncio
async def test_cotizar_desde_el_chat_guarda_y_deja_el_link_del_excel(usuario):
    artefactos = []
    r = await local_tools.ejecutar(
        "cotizar_ecs",
        {"region": "la-south-2", "flavor": "s6.large.2", "qty": 2, "name": "Prueba"},
        on_artifact=artefactos.append,
    )
    assert r["ok"]
    qid = r["result"]["quote_id"]
    assert r["result"]["excel_url"] == f"/api/quote/{qid}/export.xlsx"
    # El link también sale por el canal de eventos: el modelo puede reescribir
    # una URL en su texto, el evento no.
    assert artefactos and artefactos[0]["type"] == "quote_ready"
    assert artefactos[0]["url"] == r["result"]["excel_url"]

    with SessionLocal() as db:
        q = db.query(Quote).filter(Quote.id == qid).first()
        assert q.user_id == usuario and q.name == "Prueba"


@pytest.mark.asyncio
async def test_sin_usuario_en_contexto_cotiza_igual_pero_no_promete_un_excel():
    """El número es lo que se pidió; el Excel es un extra. Lo que no se hace es
    devolver una URL que no existe."""
    user_ctx.set_user_id(None)
    r = await local_tools.ejecutar(
        "cotizar_ecs", {"region": "la-south-2", "flavor": "s6.large.2"})
    assert r["ok"]
    assert "excel_url" not in r["result"]
    assert r["result"]["totales_por_moneda"]


@pytest.mark.asyncio
async def test_cotizar_una_infra_entera_desde_el_chat(usuario):
    r = await local_tools.ejecutar("cotizar_infra", {
        "region": "la-south-2",
        "name": "Migración ACME",
        "items": [
            {"name": "web", "qty": 2, "flavor": "s6.large.2"},
            {"name": "db", "qty": 1, "flavor": "s6.xlarge.4",
             "data_disks": [{"size_gb": 500}]},
            {"name": "ilegible", "qty": 1},
        ],
    })
    assert r["ok"]
    res = r["result"]
    assert [s["nombre"] for s in res["servidores"]] == ["web", "db"]
    # La fila que no se entendió sale aparte y con motivo: si quedara sólo en los
    # avisos, el usuario creería que el total cubre su inventario entero.
    assert [e["nombre"] for e in res["no_cotizados"]] == ["ilegible"]
    assert res["excel_url"].endswith("/export.xlsx")


@pytest.mark.asyncio
async def test_una_tool_local_desconocida_no_explota():
    r = await local_tools.ejecutar("cotizar_lo_que_sea", {})
    assert r["ok"] is False and "desconocida" in r["error"]


# --- El archivo del cliente -------------------------------------------------


def test_lee_un_inventario_en_csv():
    csv = b"nombre;vcpu;ram_gb\nweb-01;4;8\ndb-01;8;32\n"
    texto = file_extractor.extract_text(csv, "text/csv", "infra.csv")
    assert "web-01 | 4 | 8" in texto
    assert "db-01 | 8 | 32" in texto


def test_lee_un_inventario_en_excel():
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "Infra"
    for fila in [("nombre", "vcpu", "ram_gb"), ("web-01", 4, 8), ("db-01", 8, 32)]:
        ws.append(fila)
    buf = io.BytesIO()
    wb.save(buf)

    texto = file_extractor.extract_text(
        buf.getvalue(),
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "infra.xlsx")
    assert "# Hoja: Infra" in texto
    assert "web-01 | 4 | 8" in texto


def test_el_mimetype_que_miente_no_rompe_la_lectura():
    """El browser manda octet-stream para un .csv más seguido de lo que uno
    espera. Antes eso devolvía texto vacío y el usuario veía "no se pudo
    extraer texto" con un archivo perfectamente legible."""
    texto = file_extractor.extract_text(b"a;b\n1;2\n", "application/octet-stream",
                                        "infra.csv")
    assert "1 | 2" in texto


def test_un_formato_que_no_se_soporta_lo_dice_con_las_opciones():
    with pytest.raises(ValueError) as e:
        file_extractor.extract_text(b"\x00\x01", "image/png", "diagrama.png")
    assert "csv" in str(e.value)


# --- Los ejemplos del prompt son válidos contra los schemas -------------------


def test_los_ejemplos_del_prompt_usan_campos_que_existen():
    """Un ejemplo con un campo que no está en el schema le enseña al modelo a
    llamar mal la tool. Se parsea cada ejemplo y se chequea contra el schema."""
    import json
    import re
    defs = {d["function"]["name"]: d["function"]["parameters"] for d in local_tools.definiciones()}
    ejemplos = re.findall(r"(cotizar_\w+)\((\{.*?\})\)\.", mcp_client._PROMPT_AGENTE, re.S)
    assert len(ejemplos) >= 4
    for nombre, js in ejemplos:
        args = json.loads(js)
        props = defs[nombre]["properties"]
        assert not [k for k in args if k not in props], (nombre, args)
        for it in args.get("items", []):
            ip = props["items"]["items"]["properties"]
            assert not [k for k in it if k not in ip], (nombre, it)
    # El ejemplo de la factura lleva source_cost en TODOS los items: es lo que
    # hace posible la reconciliación.
    factura = next(json.loads(js) for n, js in ejemplos if n == "cotizar_factura")
    assert all("source_cost" in it for it in factura["items"])


# --- estimar_costo_plan usa la conversación del contexto -----------------------


@pytest.mark.asyncio
async def test_estimar_costo_plan_no_acepta_conversacion_ajena(monkeypatch):
    """Sin conversación en contexto no estima; y aunque el modelo pase un id,
    se ignora: planificar sobre el work dir de otro usuario no es opción."""
    user_ctx.set_conversation_id(None)
    r = await local_tools.ejecutar("estimar_costo_plan", {"conversation_id": 1})
    assert r["ok"] is False and "conversación" in r["error"]


@pytest.mark.asyncio
async def test_estimar_costo_plan_delega_en_cost_estimate(monkeypatch):
    from app import cost_estimate
    vistos = []

    async def fake(cid):
        vistos.append(cid)
        return {"ok": True, "result": {"items": [], "monthly_delta_usd": 0.0, "resumen": "nada"}}

    monkeypatch.setattr(cost_estimate, "estimar_conversacion", fake)
    user_ctx.set_conversation_id(41)
    r = await local_tools.ejecutar("estimar_costo_plan", {"conversation_id": 999})
    assert r["ok"] and vistos == [41]


# --- Pedir una cotización tiene que terminar en la tool ----------------------
# Regresión de la falla real (conversación 10, 2026-09-15): el mismo pedido
# "cotizame esto en un excel" un turno llamó cotizar_factura y el siguiente no.
# El loop devolvió None, el turno cayó al modelo sin tools, y ése inventó una
# tabla de precios, un link https://cloud-copilot/...xlsx y después dijo tres
# veces "no puedo generar archivos".


def test_es_pedido_cotizacion():
    assert mcp_client.es_pedido_cotizacion("Me cotizas esto en un excel porfa")
    assert mcp_client.es_pedido_cotizacion("cuánto me saldría una s6.large.2?")
    assert mcp_client.es_pedido_cotizacion("pasame el presupuesto")
    # "precio" o "vcpu" sueltos abren el agente (needs_tool) pero no obligan a cotizar.
    assert not mcp_client.es_pedido_cotizacion("qué precio tiene el dólar hoy")
    assert not mcp_client.es_pedido_cotizacion("listame las ECS")


def _agente_sin_mcp(monkeypatch):
    from app.agent import tools as agent_tools

    async def sin_catalogo(*a, **kw):
        return []

    monkeypatch.setattr(mcp_client, "_hwc_ops_allowed", lambda: True)
    monkeypatch.setattr(mcp_client, "AGENT_SUBAGENTS", False)
    monkeypatch.setattr(agent_tools, "tools_disponibles", sin_catalogo)


@pytest.mark.asyncio
async def test_si_cotizo_de_cabeza_se_reintenta_forzando_la_tool(monkeypatch):
    from app.agent import loop as agent_loop

    llamadas = []

    async def falso_loop(mensajes, herramientas, ejecutar, **kw):
        llamadas.append(kw.get("tool_choice_inicial"))
        if len(llamadas) == 1:
            # Primera vuelta: el modelo no llamó nada y escribió precios.
            return agent_loop.Resultado(texto="WAF 182.50 USD/mes, total 231.99 USD", pasos=[])
        return agent_loop.Resultado(
            texto="Listo: /api/quote/7/export.xlsx",
            pasos=[agent_loop.Paso("cotizar_factura", {}, True, "{}", 10)],
        )

    _agente_sin_mcp(monkeypatch)
    monkeypatch.setattr(agent_loop, "correr", falso_loop)

    r = await mcp_client._correr_agente("Me cotizas esto en un excel porfa")
    assert r["status"] == "success"
    assert r["tools"] == ["cotizar_factura"]
    # La segunda vuelta va con la tool forzada, la primera no.
    assert llamadas[0] is None
    assert llamadas[1] == {"type": "function", "function": {"name": "cotizar_factura"}}


@pytest.mark.asyncio
async def test_si_ni_forzada_cotiza_no_cae_al_modelo_sin_tools(monkeypatch):
    """Devolver None acá es lo que dejaba responder al modelo sin tools."""
    from app.agent import loop as agent_loop

    async def falso_loop(mensajes, herramientas, ejecutar, **kw):
        return agent_loop.Resultado(texto="Total mensual: 231.99 USD", pasos=[])

    _agente_sin_mcp(monkeypatch)
    monkeypatch.setattr(agent_loop, "correr", falso_loop)

    r = await mcp_client._correr_agente("cotizame un WAF y una ECS en un excel")
    assert r is not None
    assert r["status"] == "error"
    assert "NO se generó ninguna cotización" in r["result"]


@pytest.mark.asyncio
async def test_una_repregunta_no_se_fuerza(monkeypatch):
    """«cotizame unas máquinas grandes» → preguntar cuántas y de qué tamaño
    está bien; forzar la tool ahí cotizaría con datos inventados."""
    from app.agent import loop as agent_loop

    vueltas = []

    async def falso_loop(mensajes, herramientas, ejecutar, **kw):
        vueltas.append(1)
        return agent_loop.Resultado(texto="¿Cuántas máquinas y de cuántos vCPU/RAM cada una?", pasos=[])

    _agente_sin_mcp(monkeypatch)
    monkeypatch.setattr(agent_loop, "correr", falso_loop)

    r = await mcp_client._correr_agente("cotizame unas máquinas grandes")
    assert len(vueltas) == 1
    assert r["status"] == "success"
    assert "vCPU" in r["result"]


@pytest.mark.asyncio
async def test_si_el_tool_choice_forzado_rompe_se_insiste_sin_forzar(monkeypatch):
    """No todos los modelos de MaaS aceptan tool_choice con función fija."""
    from app.agent import loop as agent_loop

    llamadas = []

    async def falso_loop(mensajes, herramientas, ejecutar, **kw):
        llamadas.append(kw.get("tool_choice_inicial"))
        if len(llamadas) == 1:
            return agent_loop.Resultado(texto="Total: 231.99 USD", pasos=[])
        if kw.get("tool_choice_inicial") is not None:
            raise ValueError("400: tool_choice not supported")
        return agent_loop.Resultado(
            texto="ok", pasos=[agent_loop.Paso("cotizar_factura", {}, True, "{}", 10)],
        )

    _agente_sin_mcp(monkeypatch)
    monkeypatch.setattr(agent_loop, "correr", falso_loop)

    r = await mcp_client._correr_agente("cotizame esto en excel")
    assert r["status"] == "success"
    assert llamadas == [None, {"type": "function", "function": {"name": "cotizar_factura"}}, None]


def test_un_link_de_excel_inventado_se_reemplaza_por_el_aviso():
    from app.agent import loop as agent_loop

    texto = ("Archivo generado: [cotizacion.xlsx](https://cloud-copilot/cotizacion/waf.xlsx)\n"
             "y también /api/quote/abc/export.xlsx")
    limpio = agent_loop.limpiar_urls_inventadas(texto)
    assert "cloud-copilot" not in limpio
    assert "/api/quote/abc" not in limpio
    assert limpio.count("⚠️ Excel no generado") == 2
    # El link real —relativo o absoluto— se deja tal cual.
    real = "Listo: /api/quote/7/export.xlsx y https://localhost/api/quote/7/export.xlsx"
    assert agent_loop.limpiar_urls_inventadas(real) == real


def test_el_chat_puede_cotizar_en_spot():
    """El modo spot existía en el pricer pero no en el schema de los tools, así
    que desde el chat no se podía pedir: el agente no tenía con qué nombrarlo."""
    from app.agent import local_tools

    # _SCHEMA = cotizar_ecs, _INFRA_SCHEMA = cotizar_infra, _ITEM_SCHEMA = el
    # modo por renglón (un inventario puede mezclar spot con reservados).
    for schema in (local_tools._SCHEMA, local_tools._INFRA_SCHEMA,
                   local_tools._ITEM_SCHEMA):
        modos = schema["properties"]["billing_mode"]["enum"]
        assert "spot" in modos, schema["properties"]["billing_mode"]


# --- Lo que vuelve al modelo ----------------------------------------------
#
# El cuello de botella de un inventario grande por el chat no es cotizarlo:
# es que la respuesta entra al contexto en CADA vuelta. 220 servidores eran
# 220 objetos JSON más ~370 avisos que resultaban ser 4 textos repetidos.


def _srv(nombre, usd):
    return {"nombre": nombre, "flavor": "s6.large.2", "cantidad": 1,
            "subtotales_por_moneda": {"USD": usd}}


def test_un_inventario_chico_vuelve_entero():
    """El recorte es para los grandes: una infra de 3 máquinas tiene que
    seguir volviendo completa o el chat pierde detalle que ya daba."""
    from app.agent import local_tools

    srvs = [_srv(f"s{i}", 10.0) for i in range(3)]
    detalle, resto = local_tools._compactar_servidores(srvs)
    assert detalle == srvs
    assert resto is None


def test_un_inventario_grande_vuelve_recortado_a_los_mas_caros():
    from app.agent import local_tools

    n = local_tools._MAX_SERVIDORES_DETALLE + 15
    srvs = [_srv(f"s{i:03d}", float(i)) for i in range(n)]
    detalle, resto = local_tools._compactar_servidores(srvs)
    assert len(detalle) == local_tools._MAX_SERVIDORES_DETALLE
    # Los más caros primero: el más barato no puede estar en el detalle.
    assert detalle[0]["nombre"] == f"s{n - 1:03d}"
    assert "s000" not in [d["nombre"] for d in detalle]
    assert resto["servidores"] == 15


def test_el_resto_recortado_sigue_sumando_en_el_total():
    """Si el resto no viene con su subtotal, el modelo lee 25 servidores y un
    total que no cierra con ellos, y sale a explicar la diferencia inventando."""
    from app.agent import local_tools

    n = local_tools._MAX_SERVIDORES_DETALLE + 10
    srvs = [_srv(f"s{i:03d}", 2.0) for i in range(n)]
    detalle, resto = local_tools._compactar_servidores(srvs)
    suma = sum(d["subtotales_por_moneda"]["USD"] for d in detalle)
    assert suma + resto["subtotales_por_moneda"]["USD"] == pytest.approx(2.0 * n)


def test_los_avisos_repetidos_vuelven_con_su_conteo():
    from app.agent import local_tools

    avisos = ["se coteó con el catálogo"] * 12 + ["srv007: flavor más grande"]
    salida = local_tools._compactar_avisos(avisos)
    assert {"aviso": "se coteó con el catálogo", "veces": 12} in salida
    # El que aparece una sola vez va como texto pelado, sin el ruido del conteo.
    assert "srv007: flavor más grande" in salida


def test_los_avisos_se_cortan_y_se_dice_cuantos_quedaron_afuera():
    from app.agent import local_tools

    n = local_tools._MAX_AVISOS + 7
    salida = local_tools._compactar_avisos([f"aviso {i}" for i in range(n)])
    assert len(salida) == local_tools._MAX_AVISOS + 1
    assert "7 avisos más" in salida[-1]
