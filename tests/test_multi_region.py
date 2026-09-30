"""Inventario multi-región.

El inventario miraba sólo la región del login. Un cliente con recursos en tres
regiones veía un tercio de su infra — y sus costos y detectores trabajaban sobre
esa parte, sin ninguna señal de que faltaba algo. No es una limitación: es una
vista incompleta que parece completa.
"""
import os
import sys
import time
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
    obs._list_resources_cache.clear()
    obs_client._regiones_cache.clear()
    obs_client._regiones_caidas.clear()
    monkeypatch.delenv("HUAWEI_REGIONS", raising=False)
    credentials.set_credentials("AK-MULTI", "SK", "la-south-2")
    yield
    credentials.clear()
    obs._list_resources_cache.clear()
    obs_client._regiones_cache.clear()
    obs_client._regiones_caidas.clear()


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


# --- De dónde salen las regiones -------------------------------------------
# IAM lista las regiones donde la cuenta PODRÍA operar (16 en una cuenta común,
# casi todas vacías) e incluye entradas que no son regiones, como "MOS". Meter
# eso en el fan-out son 8 listers que fallan por nada, y con el tope de
# MAX_REGIONES el orden alfabético dejaba afuera regiones que sí tenían recursos.

def test_prefiere_las_regiones_donde_hay_recursos(monkeypatch):
    monkeypatch.setattr(obs_client, "_regiones_por_rms",
                        lambda c: ["la-south-2", "sa-argentina-1"])
    monkeypatch.setattr(obs_client, "_regiones_por_iam",
                        lambda c: pytest.fail("con RMS disponible no hace falta IAM"))
    assert obs_client.regiones_de_la_cuenta() == ["la-south-2", "sa-argentina-1"]


def test_si_no_hay_RMS_cae_a_IAM(monkeypatch):
    monkeypatch.setattr(obs_client, "_regiones_por_rms",
                        lambda c: (_ for _ in ()).throw(RuntimeError("sin permiso rms")))
    monkeypatch.setattr(obs_client, "_regiones_por_iam", lambda c: ["cn-north-4", "la-south-2"])
    assert obs_client.regiones_de_la_cuenta() == ["la-south-2", "cn-north-4"]


def test_si_no_hay_nada_queda_la_del_login(monkeypatch):
    monkeypatch.setattr(obs_client, "_regiones_por_rms", lambda c: [])
    monkeypatch.setattr(obs_client, "_regiones_por_iam", lambda c: [])
    assert obs_client.regiones_de_la_cuenta() == ["la-south-2"]


@pytest.mark.parametrize("nombre", ["MOS", "la-south-2_subproyecto", "", "eu-west"])
def test_lo_que_no_es_una_region_no_entra(nombre):
    assert not obs_client._RE_REGION.match(nombre)


@pytest.mark.parametrize("nombre", ["la-south-2", "sa-argentina-1", "cn-north-4", "eu-west-101"])
def test_las_regiones_de_verdad_pasan(nombre):
    assert obs_client._RE_REGION.match(nombre)


def test_la_del_login_va_primera_y_sobrevive_al_tope(monkeypatch):
    """El tope corta por el final; si la del login no fuera primera, una cuenta
    con 16 regiones podía no mirar justamente la que el usuario está viendo."""
    monkeypatch.setattr(obs_client, "_regiones_por_rms",
                        lambda c: ["af-north-1", "af-south-1", "la-south-2"])
    assert obs_client.regiones_de_la_cuenta()[0] == "la-south-2"


# --- Estampida --------------------------------------------------------------
# Al abrir Ops el front dispara overview + billing + breakdown + resources a la
# vez, y los cuatro terminan en list_resources. Con una región eran 8 llamadas
# al SDK por invocación y duplicarlas no se notaba. Con el fan-out son 8 por
# región: cuatro invocaciones en paralelo se volvieron ~200 llamadas simultáneas
# y el breakdown pasó de 44s a colgarse (el front lo ve como "Load failed").

def test_llamadas_concurrentes_hacen_un_solo_fanout(monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    veces = []
    arrancaron = threading.Barrier(4)

    def _ecs():
        veces.append(1)
        time.sleep(0.2)  # el fan-out real tarda; sin lock los otros 3 entran acá
        return [{"type": "ecs", "id": "i-1"}]

    monkeypatch.setattr(obs, "_LISTERS", {"ecs": _ecs})
    monkeypatch.setattr(obs_regions.obs_client, "regiones_de_la_cuenta", lambda: ["la-south-2"])

    creds = credentials.resolve_creds()

    def _pedir():
        credentials.set_request_creds(creds)
        arrancaron.wait()
        return obs.list_resources()

    with ThreadPoolExecutor(max_workers=4) as ex:
        res = [f.result() for f in [ex.submit(_pedir) for _ in range(4)]]

    assert len(veces) == 1, f"cuatro pedidos concurrentes hicieron {len(veces)} fan-outs"
    assert all(r == res[0] for r in res), "todos tienen que ver lo mismo"


def test_el_cache_tambien_sirve_a_las_llamadas_filtradas(monkeypatch):
    """`list_resources(['ecs'])` la llaman billing, rightsizing y los detectores.
    Antes no cacheaba nada: cada una repetía el fan-out entero."""
    veces = []
    monkeypatch.setattr(obs, "_LISTERS", {"ecs": lambda: veces.append(1) or [{"type": "ecs", "id": "i"}]})
    monkeypatch.setattr(obs_regions.obs_client, "regiones_de_la_cuenta", lambda: ["la-south-2"])

    obs.list_resources(["ecs"])
    obs.list_resources(["ecs"])
    assert len(veces) == 1


def test_el_lock_no_serializa_cuentas_distintas(monkeypatch):
    """El lock es por key, y la key lleva la huella de cuenta: dos usuarios no
    se hacen cola el uno al otro."""
    monkeypatch.setattr(obs_regions.obs_client, "regiones_de_la_cuenta", lambda: ["la-south-2"])
    monkeypatch.setattr(obs, "_LISTERS", {"ecs": lambda: []})

    obs.list_resources()
    k1 = next(iter(obs._list_resources_cache))
    credentials.set_credentials("AK-OTRA-CUENTA", "SK", "la-south-2")
    obs.list_resources()
    keys = list(obs._list_resources_cache)
    assert len(keys) == 2, "cada cuenta su entrada"
    assert obs._lock_de(k1) is not obs._lock_de(keys[1])


# --- Regiones que no contestan -----------------------------------------------
# En el log del container había 30 "Read timed out (read timeout=120)" contra
# af-south-1. Cada lister esperaba sus dos minutos, y como `_safe` convierte el
# timeout en [], el inventario terminaba minutos después con la región
# "vacía", sin que nadie supiera que en realidad no contestó.

def _timeout():
    from huaweicloudsdkcore.exceptions.exceptions import ConnectionException
    return ConnectionException("HTTPSConnectionPool(host='ecs.af-south-1'): Read timed out. (read timeout=30)")


def test_el_timeout_del_sdk_ya_no_es_de_dos_minutos(monkeypatch):
    monkeypatch.delenv("HUAWEI_SDK_TIMEOUT", raising=False)
    assert obs_client._http_config().timeout == (10.0, 30.0)


def test_el_timeout_se_puede_ajustar_por_env(monkeypatch):
    monkeypatch.setenv("HUAWEI_SDK_TIMEOUT", "5,15")
    assert obs_client.sdk_timeout() == (5.0, 15.0)
    monkeypatch.setenv("HUAWEI_SDK_TIMEOUT", "cualquier cosa")
    assert obs_client.sdk_timeout() == obs_client._TIMEOUT_DEFAULT


def test_un_timeout_abre_el_breaker_de_la_region():
    """El primer lister que se come el timeout marca la región; los demás no
    tienen que esperar el suyo."""
    def _ecs():
        raise _timeout()

    assert obs._safe(_ecs) is None
    assert obs_client.region_caida("la-south-2") is True
    assert obs_client.region_caida("cn-north-4") is False


def test_un_403_no_abre_el_breaker():
    """Sin permiso para una API no quiere decir que la región esté caída.

    (La primera versión de este test construía el ServiceResponseException con
    la firma equivocada: el TypeError resultante lo comía `_safe` y el test
    pasaba sin haber probado nunca un 403.)"""
    from huaweicloudsdkcore.exceptions.exceptions import SdkError, ServiceResponseException

    def _ecs():
        raise ServiceResponseException(
            403, SdkError(error_code="APIGW.0301", error_msg="forbidden"))

    assert obs._safe(_ecs) is None
    assert obs_client.region_caida("la-south-2") is False


def test_con_el_breaker_abierto_client_corta_sin_pegar(monkeypatch):
    """Construir un cliente ya es un round-trip a IAM por el project_id; con
    la región caída, ése también se cuelga."""
    monkeypatch.setattr(obs_client, "_build_client",
                        lambda *a, **k: pytest.fail("no tenía que construir nada"))
    obs_client.marcar_region_caida("la-south-2", "timeout")
    with pytest.raises(obs_client.RegionCaida):
        obs_client.client("ecs")


def test_el_breaker_vence_solo(monkeypatch):
    ahora = [1000.0]
    monkeypatch.setattr(obs_client.time, "monotonic", lambda: ahora[0])
    obs_client.marcar_region_caida("la-south-2", "timeout")
    assert obs_client.region_caida("la-south-2") is True
    ahora[0] += obs_client._REGION_CAIDA_TTL + 1
    assert obs_client.region_caida("la-south-2") is False


def test_el_breaker_es_por_cuenta():
    obs_client.marcar_region_caida("la-south-2", "timeout")
    credentials.set_credentials("AK-OTRA", "SK", "la-south-2")
    assert obs_client.region_caida("la-south-2") is False


def test_el_fan_out_no_llama_a_los_listers_de_una_region_caida(listers, monkeypatch):
    monkeypatch.setattr(obs_regions.obs_client, "regiones_de_la_cuenta",
                        lambda: ["la-south-2", "cn-north-4"])
    obs_client.marcar_region_caida("cn-north-4", "timeout")

    items = obs.list_resources()

    assert {r["id"] for r in items} == {"ecs-la-south-2"}
    assert listers == ["la-south-2"], "cn-north-4 estaba caída: ni se la mira"


def test_una_region_que_no_contesta_no_es_una_region_vacia(monkeypatch):
    """`_safe` devuelve [] ante un timeout, y antes eso contaba como "no hay
    recursos". Si la única región no contestó, tiene que doler igual que si
    fallaran las credenciales."""
    monkeypatch.setattr(obs_regions.obs_client, "regiones_de_la_cuenta", lambda: ["la-south-2"])

    def _ecs():
        resp = obs._safe(lambda: (_ for _ in ()).throw(_timeout()))
        return list(getattr(resp, "servers", None) or [])

    monkeypatch.setattr(obs, "_LISTERS", {"ecs": _ecs})
    with pytest.raises(ObsError) as e:
        obs.list_resources()
    assert "No se pudo listar ninguna región" in str(e.value)


def test_lo_que_si_contesto_de_una_region_caida_se_conserva(monkeypatch):
    """Si RDS llegó a responder antes de que ECS marcara la región, esos datos
    son reales: no se tiran por el breaker."""
    monkeypatch.setattr(obs_regions.obs_client, "regiones_de_la_cuenta", lambda: ["la-south-2"])

    def _rds():
        # El breaker se abre mientras este lister corre (otro se comió el
        # timeout), pero éste ya tenía la respuesta en mano.
        obs_client.marcar_region_caida("la-south-2", "timeout")
        return [{"type": "rds", "id": "rds-1"}]

    monkeypatch.setattr(obs, "_LISTERS", {"rds": _rds})
    assert [r["id"] for r in obs.list_resources()] == ["rds-1"]
