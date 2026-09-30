"""El DNS del container falla intermitentemente y se llevaba puesto el request.

El resolver interno de Docker descarta consultas UDP cuando el fan-out del
inventario le mete decenas de lookups a la vez: en un loop tranquilo resuelve
40/40, pero con los 8 listers × N regiones corriendo aparecía "Failed to resolve
iam.ap-southeast-1.myhuaweicloud.com ([Errno -5] No address associated with
hostname)". Durante una sola sesión tiró abajo cuatro consultas a BSS.

Dos cosas tenían que cambiar: reintentar (es transitorio y local), y NO tratarlo
como "la región no contesta" — eso abría el breaker de una región sana 60 s.
"""
import os
import socket
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")

import pytest
from huaweicloudsdkcore.exceptions.exceptions import (
    ConnectionException,
    SdkError,
    ServiceResponseException,
)

from app import credentials, obs_client
from app import observability_service as obs


@pytest.fixture(autouse=True)
def limpio(monkeypatch):
    # Sin esperas reales: el reintento de DNS duerme entre intentos.
    monkeypatch.setattr(obs_client.time, "sleep", lambda s: None)
    obs_client._regiones_caidas.clear()
    obs_client._bss_clients.clear()
    obs_client._bss_domain_ids.clear()
    credentials.set_credentials("AK-DNS", "SK", "la-south-2")
    yield
    credentials.clear()
    obs_client._regiones_caidas.clear()
    obs_client._bss_clients.clear()
    obs_client._bss_domain_ids.clear()


def _dns_error():
    """Como lo envuelve el SDK: ConnectionException con el gaierror en la causa."""
    e = ConnectionException(
        "ConnectionException - HTTPSConnection(host='iam.ap-southeast-1.myhuaweicloud.com', "
        "port=443): Failed to resolve 'iam.ap-southeast-1.myhuaweicloud.com' "
        "([Errno -5] No address associated with hostname)")
    e.__cause__ = socket.gaierror(-5, "No address associated with hostname")
    return e


def _timeout():
    return ConnectionException(
        "HTTPSConnectionPool(host='ecs.af-south-1'): Read timed out. (read timeout=30)")


# --- reconocer el fallo de DNS ---------------------------------------------

def test_reconoce_el_fallo_de_dns():
    assert obs_client.es_error_de_dns(_dns_error()) is True


def test_reconoce_el_gaierror_pelado():
    assert obs_client.es_error_de_dns(socket.gaierror(-2, "Name or service not known")) is True


def test_un_timeout_no_es_un_fallo_de_dns():
    assert obs_client.es_error_de_dns(_timeout()) is False


def test_un_403_no_es_un_fallo_de_dns():
    assert obs_client.es_error_de_dns(ServiceResponseException(403, SdkError(error_code="APIGW.0301", error_msg="forbidden"))) is False


# --- no confundirlo con "la región no contesta" ----------------------------

def test_el_dns_no_cuenta_como_region_caida():
    """Marcar la región por un blip del resolver local la saca del inventario
    60 s sin que la región tenga nada que ver."""
    assert obs_client.es_error_de_red(_timeout()) is True
    assert obs_client.es_error_de_red(_dns_error()) is False


def test_un_fallo_de_dns_no_abre_el_breaker():
    def _lister():
        raise _dns_error()

    assert obs._safe(_lister) is None
    assert obs_client.region_caida("la-south-2") is False, \
        "un blip de DNS local no puede sacar la región del inventario"


# --- reintentar ------------------------------------------------------------

def test_reintenta_y_sale_bien_al_segundo_intento():
    intentos = []

    def _flaky():
        intentos.append(1)
        if len(intentos) < 2:
            raise _dns_error()
        return "ok"

    assert obs_client.con_reintento_dns(_flaky) == "ok"
    assert len(intentos) == 2


def test_no_reintenta_lo_que_no_es_dns():
    """Un 403 reintentado son tres llamadas para el mismo error."""
    intentos = []

    def _prohibido():
        intentos.append(1)
        raise ServiceResponseException(403, SdkError(error_code="APIGW.0301", error_msg="forbidden"))

    with pytest.raises(ServiceResponseException):
        obs_client.con_reintento_dns(_prohibido)
    assert len(intentos) == 1


def test_si_el_dns_no_vuelve_se_rinde_y_propaga():
    intentos = []

    def _muerto():
        intentos.append(1)
        raise _dns_error()

    with pytest.raises(ConnectionException):
        obs_client.con_reintento_dns(_muerto)
    assert len(intentos) == len(obs_client._DNS_ESPERAS) + 1


def test_safe_sobrevive_un_blip_de_dns():
    """Antes, el primer fallo de resolución devolvía None y el lister quedaba
    vacío aunque el servicio estuviera perfecto."""
    intentos = []

    def _lister():
        intentos.append(1)
        if len(intentos) < 3:
            raise _dns_error()
        return ["un recurso"]

    assert obs._safe(_lister) == ["un recurso"]


# --- menos lookups: el cliente de BSS se cachea ----------------------------

def test_el_cliente_de_bss_se_cachea_por_cuenta(monkeypatch):
    """Cada construcción resolvía el domain_id con una llamada a IAM, y
    bss_client() se llama en 7 lugares: 7 round-trips y 7 lookups por nada."""
    construidos = []

    class _FakeCreds:
        def __init__(self, ak, sk, domain_id=None):
            self.domain_id = domain_id or "dom-1"

    class _FakeBuilder:
        def with_credentials(self, c):
            return self

        def with_region(self, r):
            return self

        def with_http_config(self, cfg):
            return self

        def build(self):
            construidos.append(1)
            return object()

    import huaweicloudsdkbssintl.v2 as bssintl
    from huaweicloudsdkcore.auth import credentials as sdk_creds
    monkeypatch.setattr(bssintl.BssintlClient, "new_builder", staticmethod(lambda: _FakeBuilder()))
    monkeypatch.setattr(sdk_creds, "GlobalCredentials", _FakeCreds)

    a = obs_client.bss_client()
    b = obs_client.bss_client()

    assert a is b
    assert len(construidos) == 1, "se reconstruyó y volvió a pegarle a IAM"
    assert obs_client._bss_domain_ids[obs_client.account_fingerprint()] == "dom-1"


def test_el_cache_de_bss_es_por_cuenta(monkeypatch):
    """Un cliente compartido entre cuentas sería la factura de un tenant
    servida a otro."""
    class _FakeCreds:
        def __init__(self, ak, sk, domain_id=None):
            self.domain_id = domain_id or f"dom-{ak}"

    class _FakeBuilder:
        def with_credentials(self, c):
            return self

        def with_region(self, r):
            return self

        def with_http_config(self, cfg):
            return self

        def build(self):
            return object()

    import huaweicloudsdkbssintl.v2 as bssintl
    from huaweicloudsdkcore.auth import credentials as sdk_creds
    monkeypatch.setattr(bssintl.BssintlClient, "new_builder", staticmethod(lambda: _FakeBuilder()))
    monkeypatch.setattr(sdk_creds, "GlobalCredentials", _FakeCreds)

    a = obs_client.bss_client()
    credentials.set_credentials("AK-OTRA", "SK", "la-south-2")
    b = obs_client.bss_client()

    assert a is not b


def test_relogin_tira_el_cliente_cacheado(monkeypatch):
    monkeypatch.setattr(obs_client, "_build_client", lambda *a, **k: object())
    obs_client._bss_clients[obs_client.account_fingerprint()] = object()
    obs_client.reset_cache()
    assert obs_client._bss_clients == {}
