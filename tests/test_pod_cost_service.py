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


def test_la_respuesta_dice_que_el_total_es_precio_de_lista(catalogo, monkeypatch):
    """En esta cuenta hay descuentos reales (EVS: 7.05 facturado vs 32.42 lista)."""
    _con_metricas(monkeypatch, [],
                  {"n1": {"vcpus": 4, "ram_gb": 8.0, "hours": 1.0, "flavor": "x0.4u.8g"}})
    res = pod_cost_service.costo_por_pod(1.0, region="la-south-2")
    assert res["cost_basis"] == "catalog_ondemand"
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
