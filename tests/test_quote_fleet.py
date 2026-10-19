"""Cotizar la infra de un cliente: N servidores distintos, un total, un Excel.

El caso real es "te paso el inventario y decime cuánto sale en Huawei". Lo que
este archivo fija como contrato:

- cada línea sabe de qué servidor es, y el Excel muestra el costo por servidor;
- una fila que no se entiende NO cancela la cotización: sale aparte con el motivo
  y el resto se cotiza igual;
- desde el chat la cotización queda guardada y con link al Excel — que es lo que
  faltaba: hasta ahora del chat salía una tabla y nada más.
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
_TEST_DB = Path("/tmp/hwc_quote_fleet_test.db")
if _TEST_DB.exists():
    _TEST_DB.unlink()
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_TEST_DB}")

import pytest
from fastapi.testclient import TestClient

from app import quote_export, quote_fleet
from app.database import Base, engine
from app.main import app
from app.quote_pricing import PERIOD_YEAR


@pytest.fixture(autouse=True)
def fresh_db():
    from app import rate_limit
    rate_limit.reset()
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture
def auth(client):
    tok = client.post("/api/users/register",
                      json={"email": "fleet@example.com", "password": "password123"}
                      ).json()["access_token"]
    return {"Authorization": f"Bearer {tok}"}


INVENTARIO = [
    {"name": "web", "qty": 2, "flavor": "s6.large.2",
     "system_disk": {"size_gb": 40}},
    {"name": "db", "qty": 1, "flavor": "s6.xlarge.4",
     "system_disk": {"size_gb": 80},
     "data_disks": [{"type": "SAS", "size_gb": 500}]},
]


# --- El módulo -------------------------------------------------------------


def test_cada_linea_sabe_de_que_servidor_es():
    """Sin esto el Excel es una lista de renglones donde no se ve cuánto sale
    la base de datos, que es lo primero que se pregunta."""
    flota = quote_fleet.quote_fleet(INVENTARIO, region="la-south-2", allow_bss=False)
    grupos = {ln.group for ln in flota.result.lines}
    assert grupos == {"web", "db"}
    # 2 ECS + 2 discos de sistema; el de datos es sólo del db.
    datos = [ln for ln in flota.result.lines if "Data disk" in ln.label]
    assert len(datos) == 1 and datos[0].group == "db"


def test_los_tamanios_son_por_maquina_no_del_grupo():
    """"2 web con 40 GB" son dos discos de 40, no uno de 80."""
    flota = quote_fleet.quote_fleet(INVENTARIO, region="la-south-2", allow_bss=False)
    sistema = [ln for ln in flota.result.lines
               if ln.group == "web" and ln.kind == "evs"][0]
    assert sistema.size == 40
    assert sistema.qty == 2


def test_una_fila_rota_no_cancela_el_inventario():
    """Un inventario real trae siempre alguna fila rara. Abortar entero obliga a
    limpiar el archivo a mano antes de saber cuánto sale el resto."""
    items = INVENTARIO + [{"name": "misterio", "qty": 1}]  # sin flavor ni specs
    flota = quote_fleet.quote_fleet(items, region="la-south-2", allow_bss=False)
    assert [n for n, _ in flota.errores] == ["misterio"]
    assert {it.name for it in flota.items} == {"web", "db"}
    assert any("misterio" in w for w in flota.result.warnings)


def test_si_no_se_puede_cotizar_ninguna_es_error():
    with pytest.raises(Exception) as e:
        quote_fleet.quote_fleet([{"name": "x"}], region="la-south-2", allow_bss=False)
    assert "no row could be quoted" in str(e.value)


def test_el_inventario_vacio_lo_dice():
    with pytest.raises(Exception) as e:
        quote_fleet.quote_fleet([], region="la-south-2", allow_bss=False)
    assert "empty" in str(e.value)


def test_el_subtotal_por_servidor_suma_las_lineas_de_ese_servidor():
    flota = quote_fleet.quote_fleet(INVENTARIO, region="la-south-2", allow_bss=False)
    for it in flota.items:
        propias = [ln for ln in flota.result.lines
                   if ln.group == it.name and ln.amount is not None]
        esperado = round(sum(ln.amount for ln in propias), 2)
        assert round(sum(it.totals.values()), 2) == esperado


# --- Excel -----------------------------------------------------------------


def _hoja(result, nombre="Infra"):
    """La hoja "Price Calculator (Detailed)": cada servidor de la infra es un
    producto "ECS n" con su nombre en Description y su costo en la fila."""
    from openpyxl import load_workbook
    buf = io.BytesIO(quote_export.to_bytes(result, nombre, "la-south-2"))
    return load_workbook(buf)["Price Calculator (Detailed)"]


def _productos(ws):
    """(Service, Description, Discounted Price) de cada fila de producto: las
    que no son sub-línea (indentada), hasta la fila de total."""
    out = []
    for f in ws.iter_rows(min_row=3):
        if str(f[0].value or "").startswith(("Total", "No priced")):
            break
        if f[0].value and not str(f[0].value).startswith(" "):
            out.append((f[0].value, f[1].value, f[8].value))
    return out


def test_el_excel_de_una_infra_trae_un_producto_por_servidor_con_su_costo():
    flota = quote_fleet.quote_fleet(INVENTARIO, region="la-south-2", allow_bss=False)
    productos = _productos(_hoja(flota.result))
    assert [p[0] for p in productos] == ["ECS 1", "ECS 2"]
    assert [p[1] for p in productos] == ["web", "db"]
    assert all(p[2] for p in productos)


# --- Multi-región ----------------------------------------------------------


def test_inventario_en_varias_regiones_avisa_latencia_y_egress():
    """Si el inventario se reparte en dos regiones, el tráfico inter-región tiene
    latencia y costo de egress que la cotización no incluye. No es un error —pero
    el que cotiza tiene que saberlo.
    """
    items = [
        {"name": "web", "qty": 1, "flavor": "s6.large.2",
         "region": "la-south-2", "system_disk": {"size_gb": 40}},
        {"name": "db", "qty": 1, "flavor": "s6.large.2",
         "region": "cn-north-4", "system_disk": {"size_gb": 40}},
    ]
    flota = quote_fleet.quote_fleet(items, region="la-south-2", allow_bss=False)
    assert any("cross-region" in w for w in flota.result.warnings)
    assert any("la-south-2" in w and "cn-north-4" in w for w in flota.result.warnings)


def test_inventario_en_una_sola_region_no_avisa():
    flota = quote_fleet.quote_fleet(INVENTARIO, region="la-south-2", allow_bss=False)
    assert not any("cross-region" in w for w in flota.result.warnings)


# --- Prepago junto al on-demand --------------------------------------------


def test_inventario_mezcla_prepago_y_on_demand():
    """Un inventario real puede tener servidores prepago (reservados) y por
    demanda mezclados. Antes el modo era de la cotización entera; ahora puede
    venir por renglón.
    """
    items = [
        {"name": "web", "qty": 2, "flavor": "s6.large.2",
         "system_disk": {"size_gb": 40}, "billing_mode": "on_demand"},
        {"name": "db", "qty": 1, "flavor": "s6.xlarge.4",
         "system_disk": {"size_gb": 80}, "billing_mode": "prepaid",
         "period_type": 2, "period_num": 1},
    ]
    flota = quote_fleet.quote_fleet(items, region="la-south-2", allow_bss=False)
    assert flota.result.billing_mode == "mixed"
    # Ambos servidores se cotizaron (no se canceló ninguno por el modo distinto).
    assert {it.name for it in flota.items} == {"web", "db"}


def test_inventario_todo_on_demand_no_dice_mixed():
    flota = quote_fleet.quote_fleet(INVENTARIO, region="la-south-2", allow_bss=False)
    assert flota.result.billing_mode != "mixed"




def test_el_excel_de_un_paquete_suelto_es_un_solo_producto():
    """Una cotización de una sola máquina (ECS + disco) es un producto, no uno
    por línea: así lo agrupa la calculadora."""
    from app.quote_service import Disk, EcsQuoteRequest, quote_ecs
    req = EcsQuoteRequest(region="la-south-2", flavor="s6.large.2",
                          system_disk=Disk("GPSSD", 40))
    productos = _productos(_hoja(quote_ecs(req, allow_bss=False), "Suelta"))
    assert len(productos) == 1


# --- API -------------------------------------------------------------------


def test_la_api_cotiza_el_inventario_y_devuelve_el_costo_de_cada_servidor(client, auth):
    r = client.post("/api/quote/fleet", headers=auth, json={
        "region": "la-south-2", "items": INVENTARIO, "name": "ACME"})
    assert r.status_code == 200
    data = r.json()
    assert [s["name"] for s in data["servers"]] == ["web", "db"]
    assert data["not_quoted"] == []
    assert data["totals"]


def test_la_api_guarda_y_exporta_la_infra(client, auth):
    r = client.post("/api/quote/fleet?save=true", headers=auth, json={
        "region": "la-south-2", "items": INVENTARIO, "name": "ACME"})
    qid = r.json()["id"]
    x = client.get(f"/api/quote/{qid}/export.xlsx", headers=auth)
    assert x.status_code == 200
    assert x.headers["content-type"].startswith("application/vnd.openxml")
    # El snapshot guardado conserva a qué servidor pertenece cada línea.
    guardada = client.get(f"/api/quote/{qid}", headers=auth).json()
    assert {ln["group"] for ln in guardada["lines"]} == {"web", "db"}


def test_la_api_de_infra_exige_login(client):
    r = client.post("/api/quote/fleet", json={"region": "la-south-2", "items": INVENTARIO})
    assert r.status_code == 401


def test_en_un_inventario_mixto_cada_servidor_dice_su_modo_en_el_excel():
    """La cotización entera es "mixed", pero el lector necesita saber cuál
    servidor es prepago y cuál por demanda: el modo va por línea y el Excel
    lo escribe por producto — y a la sub-línea prepaga no le pone "730 hours"
    al lado de un importe que es del año."""
    items = [
        {"name": "web", "qty": 1, "flavor": "s6.large.2",
         "system_disk": {"size_gb": 40}, "billing_mode": "on_demand"},
        {"name": "db", "qty": 1, "flavor": "s6.xlarge.4",
         "system_disk": {"size_gb": 80}, "billing_mode": "prepaid",
         "period_type": PERIOD_YEAR, "period_num": 1},
    ]
    flota = quote_fleet.quote_fleet(items, region="la-south-2", allow_bss=False)
    ws = _hoja(flota.result)
    filas = list(ws.iter_rows(min_row=3))
    web = next(f for f in filas if f[1].value == "web")
    db = next(f for f in filas if f[1].value == "db")
    assert web[4].value == "Pay-per-use"
    assert db[4].value == "Yearly/Monthly (1 year)"
    sub_db = filas[filas.index(db) + 1]
    assert "1 year" in sub_db[1].value and "730 hours" not in sub_db[1].value


# --- Inventarios grandes: tandas ------------------------------------------
#
# El caso que motivó esto: 220 máquinas por el chat. Antes `quote_fleet`
# cortaba arriba de 60 pidiéndole al llamador que partiera el inventario, y
# por el chat eso significaba una vuelta del modelo por tanda con el
# inventario entero en contexto — justo lo que agota el TPM/RPM del MaaS.


def _muchos(n: int) -> list[dict]:
    """n servidores distintos (el nombre cambia), todos cotizables."""
    return [{"name": f"srv{i:03d}", "qty": 1, "flavor": "s6.large.2",
             "system_disk": {"size_gb": 40}} for i in range(n)]


def test_un_inventario_mas_grande_que_una_tanda_se_cotiza_igual():
    """Antes esto era un QuoteError que decía "the limit is 60. Split it"."""
    n = quote_fleet.MAX_ITEMS * 2 + 5
    flota = quote_fleet.quote_fleet(_muchos(n), region="la-south-2", allow_bss=False)
    assert len(flota.items) == n
    assert not flota.errores
    # Cada servidor sigue teniendo sus líneas identificadas.
    assert len({ln.group for ln in flota.result.lines}) == n


def test_partir_en_tandas_no_cambia_el_precio():
    """Es la razón por la que se puede partir: el rateo es por línea, así que
    una tanda de 70 tiene que dar lo mismo que 70 servidores de a uno."""
    n = quote_fleet.MAX_ITEMS + 10
    grande = quote_fleet.quote_fleet(_muchos(n), region="la-south-2", allow_bss=False)
    uno = quote_fleet.quote_fleet(_muchos(1), region="la-south-2", allow_bss=False)
    for moneda, total in grande.result.totals.items():
        assert total == pytest.approx(uno.result.totals[moneda] * n, rel=1e-6)


def test_el_total_de_un_inventario_grande_es_la_suma_de_sus_servidores():
    n = quote_fleet.MAX_ITEMS + 1
    flota = quote_fleet.quote_fleet(_muchos(n), region="la-south-2", allow_bss=False)
    suma = sum(it.totals.get("USD", 0.0) for it in flota.items)
    assert flota.result.totals["USD"] == pytest.approx(suma, rel=1e-6)


def test_los_avisos_globales_no_se_repiten_una_vez_por_tanda():
    """El aviso de que se coteó con el catálogo lo devuelve CADA tanda.
    Repetido 12 veces tapa los avisos que son de un servidor puntual.

    El filtro matchea el ARRANQUE del aviso global y no la frase "offline
    catalog" a secas: esa frase también aparece en el aviso por línea del disco
    sin precio, así que con 120 discos el test fallaba por el motivo equivocado
    —dos avisos distintos, no el mismo repetido—.
    """
    flota = quote_fleet.quote_fleet(_muchos(quote_fleet.MAX_ITEMS * 2),
                                    region="la-south-2", allow_bss=False)
    globales = [w for w in flota.result.warnings
                if w.startswith("Priced with the offline catalog")]
    assert len(globales) == 1, flota.result.warnings


def test_el_tope_duro_del_inventario_sigue_existiendo():
    """Partir en tandas no es permiso para mandar cualquier cosa: un pedido
    absurdo serían cientos de requests a BSS."""
    with pytest.raises(Exception) as e:
        quote_fleet.quote_fleet(_muchos(quote_fleet.MAX_INVENTARIO + 1),
                                region="la-south-2", allow_bss=False)
    assert "Group identical servers with qty" in str(e.value)


def test_un_inventario_grande_mixto_ratea_cada_modo_por_separado():
    """Las tandas se subdividen por modo: BSS cotiza contra un modo a la vez,
    y mezclar prepago con por demanda en un request daría precios de uno solo."""
    items = _muchos(quote_fleet.MAX_ITEMS + 4)
    for it in items[::2]:
        it["billing_mode"] = "prepaid"
        it["period_type"] = PERIOD_YEAR
    flota = quote_fleet.quote_fleet(items, region="la-south-2", allow_bss=False)
    assert flota.result.billing_mode == "mixed"
    modos = {ln.billing_mode for ln in flota.result.lines}
    assert modos == {"on_demand", "prepaid"}
