"""Inventario multi-región.

El inventario miraba sólo la región del login. Un cliente con recursos en tres
regiones veía un tercio de su infra — y sus costos y detectores trabajaban sobre
esa parte, sin ninguna señal de que faltaba algo. No es una limitación: es una
vista incompleta que parece completa.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")

import pytest

from app import credentials, obs_client, obs_regions
from app import observability_service as obs
from app.obs_client import ObsError


@pytest.fixture(autouse=True)
def limpio(monkeypatch):
    obs._list_resources_cache.update(key=None, ts=0.0, data=None)
    obs_client._regiones_cache.clear()
    monkeypatch.delenv("HUAWEI_REGIONS", raising=False)
    credentials.set_credentials("AK-MULTI", "SK", "la-south-2")
    yield
    credentials.clear()
    obs._list_resources_cache.update(key=None, ts=0.0, data=None)
    obs_client._regiones_cache.clear()


@pytest.fixture
def listers(monkeypatch):
    """Un lister que devuelve un recurso distinto según la región del contexto."""
    vistas = []

    def _ecs():
        region = credentials.resolve_creds().region
        vistas.append(region)
        if region == "vacia":
            return []
        if region == "rota":
            raise RuntimeError("región no habilitada")
        return [{"type": "ecs", "id": f"ecs-{region}"}]

    monkeypatch.setattr(obs, "_LISTERS", {"ecs": _ecs})
    return vistas


def test_junta_los_recursos_de_todas_las_regiones(listers, monkeypatch):
    monkeypatch.setattr(obs_regions.obs_client, "regiones_de_la_cuenta",
                        lambda: ["la-south-2", "cn-north-4", "ap-southeast-3"])

    items = obs.list_resources()

    assert {r["id"] for r in items} == {"ecs-la-south-2", "ecs-cn-north-4", "ecs-ap-southeast-3"}
    assert sorted(listers) == ["ap-southeast-3", "cn-north-4", "la-south-2"]


def test_cada_recurso_queda_etiquetado_con_su_region(listers, monkeypatch):
    monkeypatch.setattr(obs_regions.obs_client, "regiones_de_la_cuenta", lambda: ["la-south-2", "cn-north-4"])
    por_region = {r["id"]: r["region"] for r in obs.list_resources()}
    assert por_region == {"ecs-la-south-2": "la-south-2", "ecs-cn-north-4": "cn-north-4"}


def test_una_region_rota_no_se_lleva_a_las_demas(listers, monkeypatch):
    """Una región sin habilitar hace fallar sus listers; las otras tienen que
    responder igual."""
    monkeypatch.setattr(obs_regions.obs_client, "regiones_de_la_cuenta", lambda: ["la-south-2", "rota"])
    items = obs.list_resources()
    assert {r["id"] for r in items} == {"ecs-la-south-2"}


def test_si_fallan_TODAS_avisa_en_vez_de_devolver_vacio(listers, monkeypatch):
    """Cero recursos porque no hay, y cero porque no se pudo mirar, son cosas
    distintas: la segunda tiene que doler."""
    monkeypatch.setattr(obs_regions.obs_client, "regiones_de_la_cuenta", lambda: ["rota"])
    with pytest.raises(ObsError) as e:
        obs.list_resources()
    assert "credenciales" in str(e.value)


def test_una_region_sin_recursos_no_es_un_error(listers, monkeypatch):
    monkeypatch.setattr(obs_regions.obs_client, "regiones_de_la_cuenta", lambda: ["la-south-2", "vacia"])
    assert {r["id"] for r in obs.list_resources()} == {"ecs-la-south-2"}


def test_la_lista_explicita_del_env_manda(listers, monkeypatch):
    monkeypatch.setenv("HUAWEI_REGIONS", "cn-north-4, ap-southeast-3")
    monkeypatch.setattr(obs_regions.obs_client, "regiones_de_la_cuenta",
                        lambda: ["no-deberia-usarse"])
    items = obs.list_resources()
    assert {r["region"] for r in items} == {"cn-north-4", "ap-southeast-3"}


def test_se_puede_apagar(listers, monkeypatch):
    monkeypatch.setattr(obs_regions, "MULTI_REGION", False)
    monkeypatch.setattr(obs_regions.obs_client, "regiones_de_la_cuenta",
                        lambda: ["la-south-2", "cn-north-4"])
    items = obs.list_resources()
    assert {r["region"] for r in items} == {"la-south-2"}, "sólo la región del login"


def test_hay_tope_de_regiones(listers, monkeypatch):
    """Una cuenta puede tener proyecto habilitado en muchas regiones donde no hay
    nada; cada una son 8 listers."""
    monkeypatch.setattr(obs_regions, "MAX_REGIONES", 2)
    monkeypatch.setattr(obs_regions.obs_client, "regiones_de_la_cuenta",
                        lambda: ["r1", "r2", "r3", "r4", "r5"])
    obs.list_resources()
    assert len(listers) == 2


def test_el_cache_distingue_conjuntos_de_regiones(listers, monkeypatch):
    monkeypatch.setattr(obs_regions.obs_client, "regiones_de_la_cuenta", lambda: ["la-south-2"])
    obs.list_resources()
    n = len(listers)

    monkeypatch.setattr(obs_regions.obs_client, "regiones_de_la_cuenta", lambda: ["la-south-2", "cn-north-4"])
    items = obs.list_resources()
    assert len(listers) > n, "cambió el conjunto de regiones: no puede servir el cache viejo"
    assert len({r["region"] for r in items}) == 2


def test_con_region_no_toca_las_credenciales_originales():
    c = credentials.resolve_creds()
    otra = credentials.con_region(c, "cn-north-4")
    assert otra.region == "cn-north-4"
    assert otra.access_key == c.access_key
    assert c.region == "la-south-2", "las originales no se mutan"


# --- Preguntar por un recurso en SU región ----------------------------------
# El fan-out sólo resuelve el listado. Todo lo que después pregunta algo por
# recurso (métricas, costo, rightsizing) pega contra CloudEye, que es regional:
# desde la región equivocada no falla, devuelve vacío. Un ECS de otra región se
# vería con "CPU 0%" y el rightsizing recomendaría achicarlo.

def test_en_region_apunta_a_la_region_del_recurso():
    visto = []
    fn = credentials.en_region(lambda: visto.append(credentials.resolve_creds().region), "cn-north-4")
    fn()
    assert visto == ["cn-north-4"]
    assert credentials.resolve_creds().region == "la-south-2", "no toca el contexto de afuera"


def test_en_region_sin_region_usa_la_del_contexto():
    visto = []
    credentials.en_region(lambda: visto.append(credentials.resolve_creds().region), None)()
    assert visto == ["la-south-2"]


def test_rightsizing_pide_las_metricas_en_la_region_del_ecs(monkeypatch):
    """Regresión: con inventario multi-región, un ECS de cn-north-4 se consultaba
    en CloudEye de la-south-2 — sin métricas, o sea CPU baja falsa."""
    from app import rightsizing

    regiones_consultadas = []

    def _fake_metric(*a, **kw):
        regiones_consultadas.append(credentials.resolve_creds().region)
        return {"points": [{"avg": 3.0}]}

    monkeypatch.setattr(rightsizing.observability_service, "get_metric", _fake_metric)
    rightsizing._ecs_cpu_avg_7d("ecs-1", "cn-north-4")
    assert regiones_consultadas == ["cn-north-4"]
