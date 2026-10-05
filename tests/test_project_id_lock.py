"""En un inventario frío los 8 listers de una región resolvían el project_id a la vez.

`_fan_out` manda un job por (región × lister) y los 8 de una misma región
arrancan juntos: los 8 fallan el cache de `_project_id_cache` y los 8 llaman a
IAM. Peor: cada `_resolve_project_id` construye un cliente de IAM con
`BasicCredentials` sin project_id, y el SDK resuelve el suyo con otro
keystone_list_projects al construir — 16 round-trips por región donde alcanzaba
con 2, y justo en el momento de máxima concurrencia (que es cuando el resolver
de DNS del container empieza a descartar consultas).

El lock es por (cuenta, región), no global: dos regiones tienen que seguir
resolviendo en paralelo. Y después de agarrarlo hay que volver a mirar el
breaker, o el lock EMPEORA una región muerta: en vez de fallar los 8 en
paralelo, cada uno espera su turno para repetir la misma llamada muerta.
"""
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")

import pytest

from app import credentials, obs_client
from app.obs_client import Creds, ObsError, RegionCaida


@pytest.fixture(autouse=True)
def limpio():
    obs_client._project_id_cache.clear()
    obs_client._project_id_locks.clear()
    obs_client._regiones_caidas.clear()
    yield
    credentials.clear()
    obs_client._project_id_cache.clear()
    obs_client._project_id_locks.clear()
    obs_client._regiones_caidas.clear()


def _creds(ak="AK-PID", region="la-south-2"):
    return Creds(ak=ak, sk="SK", region=region)


class _Resolver:
    """Cuenta llamadas y tarda, para que la concurrencia se note."""

    def __init__(self, demora=0.05, pid="pid-xxx"):
        self.demora = demora
        self.pid = pid
        self.llamadas = 0
        self.vistas: list[tuple[str, str]] = []
        self._lock = threading.Lock()

    def __call__(self, creds, region):
        with self._lock:
            self.llamadas += 1
            self.vistas.append((creds.ak, region))
        time.sleep(self.demora)
        return f"{self.pid}-{region}"


def test_los_ocho_listers_de_una_region_resuelven_una_sola_vez(monkeypatch):
    r = _Resolver()
    monkeypatch.setattr(obs_client, "_resolve_project_id", r)
    creds = _creds()

    with ThreadPoolExecutor(max_workers=8) as ex:
        pids = [f.result() for f in
                [ex.submit(obs_client._project_id_for, creds, "la-south-2") for _ in range(8)]]

    assert r.llamadas == 1, f"IAM llamado {r.llamadas} veces, tenía que ser 1"
    assert set(pids) == {"pid-xxx-la-south-2"}


def test_regiones_distintas_no_se_serializan(monkeypatch):
    # Barrera de 2: si el lock fuese global, el segundo no llega nunca y la
    # barrera revienta por timeout.
    barrera = threading.Barrier(2, timeout=5)

    def resolver(creds, region):
        barrera.wait()
        return f"pid-{region}"

    monkeypatch.setattr(obs_client, "_resolve_project_id", resolver)
    creds = _creds()

    with ThreadPoolExecutor(max_workers=2) as ex:
        a = ex.submit(obs_client._project_id_for, creds, "la-south-2")
        b = ex.submit(obs_client._project_id_for, creds, "cn-north-4")
        assert {a.result(), b.result()} == {"pid-la-south-2", "pid-cn-north-4"}


def test_dos_cuentas_en_la_misma_region_no_comparten_nada(monkeypatch):
    r = _Resolver()
    monkeypatch.setattr(obs_client, "_resolve_project_id", r)

    uno = obs_client._project_id_for(_creds(ak="AK-UNO"), "la-south-2")
    dos = obs_client._project_id_for(_creds(ak="AK-DOS"), "la-south-2")

    assert r.llamadas == 2, "una cuenta no puede usar el project_id de la otra"
    assert uno == dos == "pid-xxx-la-south-2"  # el fake devuelve lo mismo
    assert {ak for ak, _ in r.vistas} == {"AK-UNO", "AK-DOS"}
    huellas = {k[0] for k in obs_client._project_id_cache}
    assert len(huellas) == 2


def test_si_el_breaker_se_abre_los_que_esperan_no_repiten_la_llamada(monkeypatch):
    """El que tiene el lock falla y marca la región caída; los otros 7 se van."""
    arrancaron = threading.Barrier(8, timeout=5)
    llamadas = []
    lock = threading.Lock()

    def resolver(creds, region):
        with lock:
            llamadas.append(region)
        # Marco el breaker a mano y no con `marcar_region_caida`: esa resuelve
        # la cuenta con `require_creds()`, y las creds viven en un ContextVar
        # que no cruza al thread del executor (en prod sí está, porque
        # `_fan_out` las re-publica con `bind_creds` en cada worker).
        obs_client._regiones_caidas[(obs_client._ak_fingerprint("AK-PID"), region)] = (
            time.monotonic() + 60)
        raise ObsError("IAM no contesta")

    monkeypatch.setattr(obs_client, "_resolve_project_id", resolver)
    creds = _creds()

    def intentar():
        arrancaron.wait()
        try:
            return obs_client._project_id_for(creds, "la-south-2")
        except BaseException as e:  # noqa: BLE001 — queremos ver el tipo
            return e

    with ThreadPoolExecutor(max_workers=8) as ex:
        res = [f.result() for f in [ex.submit(intentar) for _ in range(8)]]

    assert len(llamadas) == 1, f"se repitió la llamada muerta {len(llamadas)} veces"
    assert sum(isinstance(x, RegionCaida) for x in res) == 7
    assert sum(isinstance(x, ObsError) and not isinstance(x, RegionCaida) for x in res) == 1


def test_un_fallo_no_queda_cacheado(monkeypatch):
    intentos = []

    def resolver(creds, region):
        intentos.append(region)
        if len(intentos) == 1:
            raise ObsError("blip")
        return "pid-ok"

    monkeypatch.setattr(obs_client, "_resolve_project_id", resolver)
    creds = _creds()

    with pytest.raises(ObsError):
        obs_client._project_id_for(creds, "la-south-2")
    assert obs_client._project_id_cache == {}
    assert obs_client._project_id_for(creds, "la-south-2") == "pid-ok"


def test_el_lock_no_se_vuelve_a_pedir_cuando_el_project_id_ya_esta(monkeypatch):
    """Camino caliente: con cache hit no se toca el lock (es el 99% de los casos)."""
    r = _Resolver(demora=0)
    monkeypatch.setattr(obs_client, "_resolve_project_id", r)
    creds = _creds()
    obs_client._project_id_for(creds, "la-south-2")

    pedidos = []
    original = obs_client._lock_project_id
    monkeypatch.setattr(obs_client, "_lock_project_id",
                        lambda key: (pedidos.append(key), original(key))[1])

    assert obs_client._project_id_for(creds, "la-south-2") == "pid-xxx-la-south-2"
    assert pedidos == [], "el cache hit tiene que salir sin lock"
    assert r.llamadas == 1


def test_relogin_limpia_los_locks_de_esa_cuenta(monkeypatch):
    r = _Resolver(demora=0)
    monkeypatch.setattr(obs_client, "_resolve_project_id", r)
    credentials.set_credentials("AK-PID", "SK", "la-south-2")
    obs_client.project_id("la-south-2")
    assert obs_client._project_id_locks, "tenía que haber quedado un lock"

    obs_client.reset_cache()

    assert obs_client._project_id_locks == {}, "los locks quedaron colgados por cuenta"
    assert obs_client._project_id_cache == {}
