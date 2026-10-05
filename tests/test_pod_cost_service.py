"""El pegamento entre métricas y precios tiene una decisión fácil de romper.

Las tarifas se normalizan contra el precio del FLAVOR, así que el reparto tiene
que usar los vCPU/GB del flavor y no la `capacity` de Kubernetes. Si usara la
capacity, el nodo nunca cerraría: el kubelet se reserva una parte (un nodo de 4
vCPU reporta ~3.92), y esa diferencia tiene que aparecer como idle, que es la
verdad — se paga y no se puede usar.

También blinda que un flavor sin precio deje al nodo sin costo en vez de
inventarle uno, y que el ajuste de familia se calcule con TODOS los flavors de
la región y no sólo con los que hay en el cluster (con un solo flavor el
sistema queda indeterminado y el ajuste se rechaza).

Y la reconciliación contra BSS, que es lo que hace que el número sea plata real
y no precio de lista. Lo que se corrige es la TARIFA ($/h efectivo = amount /
horas facturadas del ciclo), nunca el total: la ventana del costo por pod son
horas y BSS factura por mes, así que escalar el total compararía 6 h de métricas
contra un mes de factura. Si BSS no contesta el nodo tiene que quedarse en lista
y decirlo, no quedarse en 0 ni mentir el `cost_basis`.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")

import pytest

from app import pod_cost_service, pod_costing
from app.pod_costing import MuestraPod

# Catálogo real de x0 en la-south-2 (recortado): $0.020/vCPU-h + $0.0015/GB-h.
X0 = [("x0.1u.1g", 1, 1.0, 0.02150), ("x0.1u.2g", 1, 2.0, 0.02300),
      ("x0.2u.2g", 2, 2.0, 0.04300), ("x0.4u.8g", 4, 8.0, 0.09200),
      ("x0.4u.32g", 4, 32.0, 0.12800)]


class _Flavor:
    def __init__(self, name, vcpus, ram_gb):
        self.name, self.vcpus, self.ram_gb = name, vcpus, ram_gb


@pytest.fixture
def catalogo(monkeypatch):
    monkeypatch.setattr(pod_cost_service.flavor_resolver, "list_flavors",
                        lambda region: [_Flavor(n, v, r) for n, v, r, _ in X0])
    precios = {n: p for n, _, _, p in X0}
    monkeypatch.setattr(pod_cost_service.ecs_pricing, "lookup_price",
                        lambda region, flavor: ({"ondemand_hourly": precios[flavor]}
                                                if flavor in precios else None))
    yield


@pytest.fixture(autouse=True)
def sin_nube(monkeypatch):
    """`reconcile=True` es el default, así que sin esto cada test intentaría
    pegarle a CCE y a BSS de verdad. Los tests que los necesitan los repisan."""
    monkeypatch.setattr(pod_cost_service, "_flavores_por_cce", lambda region: {})
    monkeypatch.setattr(pod_cost_service.obs_billing, "bss_ecs_usage", lambda cycle: None)
    yield


def _con_metricas(monkeypatch, muestras, nodos):
    monkeypatch.setattr(pod_cost_service.pod_metrics, "muestras",
                        lambda ventana: (muestras, nodos))


def test_el_nodo_se_tarifa_por_el_flavor_no_por_la_capacity(catalogo, monkeypatch):
    """Kubernetes reporta 3.92 de 4 vCPU; el precio es de los 4."""
    _con_metricas(monkeypatch,
                  [MuestraPod("ns", "p", "n1", 1.0, cpu_request=4.0, ram_request_gb=8.0)],
                  {"n1": {"vcpus": 3, "ram_gb": 7.2, "hours": 1.0, "flavor": "x0.4u.8g"}})
    res = pod_cost_service.costo_por_pod(1.0, region="la-south-2")
    nodo = res["nodes"][0]
    assert nodo["vcpus"] == 4 and nodo["ram_gb"] == pytest.approx(8.0)
    assert nodo["cost"] == pytest.approx(0.09200)
    # El pod pide los 4 vCPU y 8 GB del flavor → se queda con todo el nodo.
    assert res["totals"]["idle_cost"] == pytest.approx(0.0, abs=1e-9)


def test_lo_que_el_kubelet_se_reserva_queda_como_idle(catalogo, monkeypatch):
    """Un pod que toma toda la capacity de k8s no toma todo el flavor."""
    _con_metricas(monkeypatch,
                  [MuestraPod("ns", "p", "n1", 1.0, cpu_request=3.92, ram_request_gb=7.2)],
                  {"n1": {"vcpus": 3, "ram_gb": 7.2, "hours": 1.0, "flavor": "x0.4u.8g"}})
    res = pod_cost_service.costo_por_pod(1.0, region="la-south-2")
    assert res["totals"]["idle_cost"] > 0
    assert res["nodes"][0]["overallocated"] is False


def test_el_ajuste_usa_toda_la_familia_de_la_region(catalogo, monkeypatch):
    """El cluster tiene un solo flavor, pero el ajuste se arma con sus hermanos."""
    _con_metricas(monkeypatch, [],
                  {"n1": {"vcpus": 4, "ram_gb": 8.0, "hours": 1.0, "flavor": "x0.4u.8g"}})
    res = pod_cost_service.costo_por_pod(1.0, region="la-south-2")
    nodo = res["nodes"][0]
    assert nodo["split_source"] == "fit", "con un solo flavor no habría ajuste"
    assert nodo["cpu_hourly"] * 4 + nodo["ram_hourly"] * 8.0 == pytest.approx(0.09200)
    # $0.020×4 = 0.08 de 0.092 → el 87% del nodo es CPU.
    assert nodo["cpu_share"] == pytest.approx(0.8696, abs=0.001)


def test_un_flavor_sin_precio_deja_el_nodo_sin_costo(catalogo, monkeypatch):
    """Inventarle un precio sería inventar plata: los pods quedan huérfanos."""
    _con_metricas(monkeypatch,
                  [MuestraPod("ns", "p", "n1", 1.0, cpu_request=1.0)],
                  {"n1": {"vcpus": 4, "ram_gb": 8.0, "hours": 1.0, "flavor": "zz.desconocido"}})
    res = pod_cost_service.costo_por_pod(1.0, region="la-south-2")
    assert res["unpriced_nodes"] == ["n1"]
    assert res["pods"] == []
    assert [o["pod"] for o in res["orphans"]] == ["p"]
    assert res["totals"]["node_cost"] == 0.0


def test_si_falta_el_flavor_se_pregunta_a_cce(catalogo, monkeypatch):
    _con_metricas(monkeypatch,
                  [MuestraPod("ns", "p", "n1", 1.0, cpu_request=1.0, ram_request_gb=2.0)],
                  {"n1": {"vcpus": 4, "ram_gb": 8.0, "hours": 1.0, "flavor": None}})
    monkeypatch.setattr(pod_cost_service, "_flavores_por_cce",
                        lambda region: {"n1": ("x0.4u.8g", "ecs-abc")})
    res = pod_cost_service.costo_por_pod(1.0, region="la-south-2")
    assert res["nodes"][0]["flavor"] == "x0.4u.8g"
    # El serverId queda expuesto para poder cruzar contra la factura de BSS.
    assert res["nodes"][0]["resource_id"] == "ecs-abc"


def test_si_cce_falla_igual_se_responde(catalogo, monkeypatch):
    """Sin flavor no hay costo, pero el resto del cluster se sigue reportando."""
    def explota(region):
        raise RuntimeError("CCE no contesta")

    _con_metricas(monkeypatch, [],
                  {"n1": {"vcpus": 4, "ram_gb": 8.0, "hours": 1.0, "flavor": None},
                   "n2": {"vcpus": 2, "ram_gb": 2.0, "hours": 1.0, "flavor": "x0.2u.2g"}})
    monkeypatch.setattr(pod_cost_service, "_flavores_por_cce", explota)
    res = pod_cost_service.costo_por_pod(1.0, region="la-south-2")
    assert res["unpriced_nodes"] == ["n1"]
    assert [n["node"] for n in res["nodes"]] == ["n2"]


def test_con_reconcile_false_la_respuesta_dice_que_es_precio_de_lista(catalogo, monkeypatch):
    """En esta cuenta hay descuentos reales (EVS: 7.05 facturado vs 32.42 lista),
    así que un total de lista tiene que venir etiquetado como tal."""
    _con_metricas(monkeypatch, [],
                  {"n1": {"vcpus": 4, "ram_gb": 8.0, "hours": 1.0, "flavor": "x0.4u.8g"}})
    res = pod_cost_service.costo_por_pod(1.0, region="la-south-2", reconcile=False)
    assert res["cost_basis"] == "catalog_ondemand"
    assert res["reconciliation"]["requested"] is False
    assert res["nodes"][0]["billing"] is None
    assert res["region"] == "la-south-2" and res["window_hours"] == 1.0


def test_sin_nodos_no_pide_el_catalogo(catalogo, monkeypatch):
    """Un cluster vacío no tiene que costar una llamada al API de flavors."""
    llamadas = []
    monkeypatch.setattr(pod_cost_service.flavor_resolver, "list_flavors",
                        lambda region: llamadas.append(region) or [])
    _con_metricas(monkeypatch, [], {})
    res = pod_cost_service.costo_por_pod(1.0, region="la-south-2")
    assert llamadas == []
    assert res["totals"]["node_cost"] == 0.0


def test_el_familia_de_del_servicio_coincide_con_el_del_catalogo():
    assert pod_costing.familia_de("x0.4u.8g") == "x0"


# --- reconciliación contra BSS ---------------------------------------------

def _bss(monkeypatch, registros):
    """`registros`: {resource_id: (usage_sec, amount)}."""
    uso = {rid: {"usage_sec": seg, "amount": plata, "name": rid}
           for rid, (seg, plata) in registros.items()}
    monkeypatch.setattr(pod_cost_service.obs_billing, "bss_ecs_usage", lambda cycle: uso)


def _un_nodo(monkeypatch, muestras=(), flavor="x0.4u.8g", horas=1.0):
    _con_metricas(monkeypatch, list(muestras),
                  {"n1": {"vcpus": 4, "ram_gb": 8.0, "hours": horas, "flavor": flavor}})
    monkeypatch.setattr(pod_cost_service, "_flavores_por_cce",
                        lambda region: {"n1": (flavor, "ecs-1")})


def test_el_nodo_se_cobra_a_la_tarifa_efectiva_de_bss(catalogo, monkeypatch):
    """Lista: $0.092/h. BSS facturó 33.12 por 720 h → $0.046/h, la mitad."""
    _un_nodo(monkeypatch)
    _bss(monkeypatch, {"ecs-1": (720 * 3600, 33.12)})
    res = pod_cost_service.costo_por_pod(1.0, region="la-south-2")
    nodo = res["nodes"][0]
    assert nodo["hourly"] == pytest.approx(0.046)
    assert nodo["cost"] == pytest.approx(0.046)
    assert res["cost_basis"] == "bss_effective"
    b = nodo["billing"]
    assert b["effective_hourly"] == pytest.approx(0.046)
    assert b["catalog_hourly"] == pytest.approx(0.092)
    assert b["factor"] == pytest.approx(0.5)
    assert b["billed_hours"] == pytest.approx(720.0)


def test_se_corrige_la_tarifa_y_no_el_total(catalogo, monkeypatch):
    """BSS trae un mes entero de plata; la ventana es 1 h. Escalar el total daría
    33.12 para una hora de cluster."""
    _un_nodo(monkeypatch)
    _bss(monkeypatch, {"ecs-1": (720 * 3600, 33.12)})
    res = pod_cost_service.costo_por_pod(1.0, region="la-south-2")
    assert res["totals"]["node_cost"] == pytest.approx(0.046)
    assert res["nodes"][0]["billing"]["amount"] == pytest.approx(33.12)


def test_el_factor_no_mueve_el_reparto_cpu_ram(catalogo, monkeypatch):
    """El reparto lo decide el ajuste de la familia; BSS sólo escala el total.
    Y el invariante tiene que seguir cerrando con el precio nuevo."""
    _un_nodo(monkeypatch)
    _bss(monkeypatch, {"ecs-1": (720 * 3600, 33.12)})
    res = pod_cost_service.costo_por_pod(1.0, region="la-south-2")
    nodo = res["nodes"][0]
    assert nodo["cpu_share"] == pytest.approx(0.8696, abs=0.001)
    assert nodo["cpu_hourly"] * 4 + nodo["ram_hourly"] * 8.0 == pytest.approx(0.046)


def test_el_pod_paga_a_la_tarifa_corregida(catalogo, monkeypatch):
    """Si el nodo se abarata, el pod también: si no, la suma no cierra."""
    pod = MuestraPod("ns", "p", "n1", 1.0, cpu_request=4.0, ram_request_gb=8.0)
    _un_nodo(monkeypatch, [pod])
    _bss(monkeypatch, {"ecs-1": (720 * 3600, 33.12)})
    res = pod_cost_service.costo_por_pod(1.0, region="la-south-2")
    assert res["pods"][0]["cost"] == pytest.approx(0.046)
    assert res["totals"]["idle_cost"] == pytest.approx(0.0, abs=1e-9)


def test_si_bss_no_contesta_el_nodo_queda_en_lista_y_lo_dice(catalogo, monkeypatch):
    """Sin permiso de BSS la respuesta no puede quedarse en 0 ni decir que el
    número es real."""
    _un_nodo(monkeypatch)
    monkeypatch.setattr(pod_cost_service.obs_billing, "bss_ecs_usage", lambda cycle: None)
    res = pod_cost_service.costo_por_pod(1.0, region="la-south-2")
    assert res["nodes"][0]["hourly"] == pytest.approx(0.092)
    assert res["cost_basis"] == "catalog_ondemand"
    assert res["nodes"][0]["billing"]["reason"] == "bss unavailable"
    assert res["reconciliation"]["reasons"] == {"bss unavailable": 1}


def test_un_nodo_sin_records_en_bss_queda_en_lista(catalogo, monkeypatch):
    """Pasa con un nodo de otra cuenta o de un ciclo que no es el pedido."""
    _un_nodo(monkeypatch)
    _bss(monkeypatch, {"ecs-otra": (720 * 3600, 33.12)})
    res = pod_cost_service.costo_por_pod(1.0, region="la-south-2")
    assert res["nodes"][0]["hourly"] == pytest.approx(0.092)
    assert res["nodes"][0]["billing"]["reason"] == "no bss records"


def test_un_nodo_con_cero_horas_facturadas_no_divide_por_cero(catalogo, monkeypatch):
    """Un nodo recién creado ya tiene record en BSS con usage en 0."""
    _un_nodo(monkeypatch)
    _bss(monkeypatch, {"ecs-1": (0, 0.0)})
    res = pod_cost_service.costo_por_pod(1.0, region="la-south-2")
    assert res["nodes"][0]["hourly"] == pytest.approx(0.092)
    assert res["nodes"][0]["billing"]["reason"] == "no billed hours"
    assert res["cost_basis"] == "catalog_ondemand"


def test_si_solo_algunos_nodos_se_corrigen_la_base_es_mixta(catalogo, monkeypatch):
    """Decir "bss_effective" con medio cluster en lista sería mentir el total."""
    _con_metricas(monkeypatch, [],
                  {"n1": {"vcpus": 4, "ram_gb": 8.0, "hours": 1.0, "flavor": "x0.4u.8g"},
                   "n2": {"vcpus": 2, "ram_gb": 2.0, "hours": 1.0, "flavor": "x0.2u.2g"}})
    monkeypatch.setattr(pod_cost_service, "_flavores_por_cce",
                        lambda region: {"n1": ("x0.4u.8g", "ecs-1"),
                                        "n2": ("x0.2u.2g", "ecs-2")})
    _bss(monkeypatch, {"ecs-1": (720 * 3600, 33.12)})
    res = pod_cost_service.costo_por_pod(1.0, region="la-south-2")
    assert res["cost_basis"] == "mixed"
    assert res["reconciliation"]["nodes_reconciled"] == 1
    assert res["reconciliation"]["nodes_priced"] == 2
    assert res["reconciliation"]["reasons"] == {"no bss records": 1}


def test_un_nodo_sin_resource_id_no_se_puede_reconciliar(catalogo, monkeypatch):
    """CCE puede no devolver el serverId (nodo en creación o en error)."""
    _con_metricas(monkeypatch, [],
                  {"n1": {"vcpus": 4, "ram_gb": 8.0, "hours": 1.0, "flavor": "x0.4u.8g"}})
    monkeypatch.setattr(pod_cost_service, "_flavores_por_cce",
                        lambda region: {"n1": ("x0.4u.8g", None)})
    _bss(monkeypatch, {"ecs-1": (720 * 3600, 33.12)})
    res = pod_cost_service.costo_por_pod(1.0, region="la-south-2")
    assert res["nodes"][0]["billing"]["reason"] == "no resource id"
    assert res["cost_basis"] == "catalog_ondemand"


def test_se_le_pregunta_a_cce_aunque_no_falte_ningun_flavor(catalogo, monkeypatch):
    """El bug que esto blinda: CCE se llamaba SÓLO si faltaba un flavor, así que
    con la label de instance-type puesta no había serverId y no se reconciliaba
    nada."""
    llamadas = []
    _con_metricas(monkeypatch, [],
                  {"n1": {"vcpus": 4, "ram_gb": 8.0, "hours": 1.0, "flavor": "x0.4u.8g"}})
    monkeypatch.setattr(pod_cost_service, "_flavores_por_cce",
                        lambda region: llamadas.append(region) or {"n1": ("x0.4u.8g", "ecs-1")})
    _bss(monkeypatch, {"ecs-1": (720 * 3600, 33.12)})
    res = pod_cost_service.costo_por_pod(1.0, region="la-south-2")
    assert llamadas == ["la-south-2"]
    assert res["cost_basis"] == "bss_effective"


def test_con_reconcile_false_no_se_toca_ni_cce_ni_bss(catalogo, monkeypatch):
    """Si el que pregunta quiere lista, no tiene que pagar dos APIs de más."""
    llamadas = []
    _con_metricas(monkeypatch, [],
                  {"n1": {"vcpus": 4, "ram_gb": 8.0, "hours": 1.0, "flavor": "x0.4u.8g"}})
    monkeypatch.setattr(pod_cost_service, "_flavores_por_cce",
                        lambda region: llamadas.append("cce") or {})
    monkeypatch.setattr(pod_cost_service.obs_billing, "bss_ecs_usage",
                        lambda cycle: llamadas.append("bss") or None)
    pod_cost_service.costo_por_pod(1.0, region="la-south-2", reconcile=False)
    assert llamadas == []


def test_el_ciclo_pedido_llega_a_bss(catalogo, monkeypatch):
    ciclos = []
    _un_nodo(monkeypatch)
    monkeypatch.setattr(pod_cost_service.obs_billing, "bss_ecs_usage",
                        lambda cycle: ciclos.append(cycle) or None)
    res = pod_cost_service.costo_por_pod(1.0, region="la-south-2", cycle="2026-09")
    assert ciclos == ["2026-09"]
    assert res["reconciliation"]["cycle"] == "2026-09"


def test_un_flavor_sin_precio_no_entra_en_el_conteo_de_reconciliados(catalogo, monkeypatch):
    """Sin precio de catálogo no hay factor posible: el nodo no cuenta ni como
    corregido ni como pendiente de corregir."""
    _un_nodo(monkeypatch, flavor="zz.desconocido")
    _bss(monkeypatch, {"ecs-1": (720 * 3600, 33.12)})
    res = pod_cost_service.costo_por_pod(1.0, region="la-south-2")
    assert res["unpriced_nodes"] == ["n1"]
    assert res["reconciliation"]["nodes_priced"] == 0
    assert res["cost_basis"] == "catalog_ondemand"


def test_un_nodo_prepago_no_se_corrige_a_cero(catalogo, monkeypatch):
    """BSS puede traer horas con amount 0 (la ECS es prepaga: la plata se pagó
    antes del ciclo). Un factor 0 pondría todos sus pods en 0."""
    _un_nodo(monkeypatch)
    _bss(monkeypatch, {"ecs-1": (720 * 3600, 0.0)})
    res = pod_cost_service.costo_por_pod(1.0, region="la-south-2")
    assert res["nodes"][0]["hourly"] == pytest.approx(0.092)
    assert res["nodes"][0]["billing"]["reason"] == "zero billed amount"
    assert res["cost_basis"] == "catalog_ondemand"
