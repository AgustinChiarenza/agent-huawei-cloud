"""Aislamiento entre tenants: nada derivado de la cuenta puede compartirse.

Cubre las tres fugas cross-tenant que existían:
  1. `resolve_creds()` caía al singleton global (creds del operador) cuando el
     request no traía creds del usuario.
  2. `project_id` se cacheaba sólo por región → el primer tenant que resolvía una
     región le prestaba su project_id a todos los demás.
  3. Los caches de billing (memoria y disco) se keyaban sólo por ciclo → la
     factura del primer tenant se le servía a cualquier otro.
"""
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")

import pytest

from app import credentials, obs_billing, obs_client

AK_A, SK_A = "AKTENANTA0001", "sk-tenant-a"
AK_B, SK_B = "AKTENANTB0002", "sk-tenant-b"


@pytest.fixture(autouse=True)
def clean_caches():
    obs_client._project_id_cache.clear()
    obs_billing._billing_cache.clear()
    obs_billing._bss_cache.update(key=None, ts=0.0, data=None)
    yield
    credentials.clear()
    obs_client._project_id_cache.clear()
    obs_billing._billing_cache.clear()
    obs_billing._bss_cache.update(key=None, ts=0.0, data=None)


def _login(ak, sk, region="la-south-2"):
    credentials.set_request_creds(credentials.Credentials(access_key=ak, secret_key=sk, region=region))


# --- 1. sin fallback a las creds del operador ------------------------------

def test_resolve_creds_sin_contexto_es_none():
    credentials.clear()
    assert credentials.resolve_creds() is None
    assert credentials.is_configured() is False


def test_no_hay_singleton_global():
    """El módulo no debe reintroducir un `_current` global: era el fallback."""
    assert not hasattr(credentials, "_current")


def test_require_creds_falla_sin_creds():
    credentials.clear()
    with pytest.raises(obs_client.ObsError):
        obs_client.require_creds()


# --- 2. project_id por (cuenta, región) ------------------------------------

def test_project_id_no_se_comparte_entre_cuentas(monkeypatch):
    calls = []

    def fake_resolve(creds, region):
        calls.append((creds.ak, region))
        return f"project-of-{creds.ak}"

    monkeypatch.setattr(obs_client, "_resolve_project_id", fake_resolve)

    _login(AK_A, SK_A)
    assert obs_client.project_id("la-south-2") == f"project-of-{AK_A}"
    _login(AK_B, SK_B)
    assert obs_client.project_id("la-south-2") == f"project-of-{AK_B}"
    # Una resolución por cuenta (no un hit del cache ajeno).
    assert len(calls) == 2

    # Segunda vuelta de A → hit de cache, sin llamada nueva.
    _login(AK_A, SK_A)
    assert obs_client.project_id("la-south-2") == f"project-of-{AK_A}"
    assert len(calls) == 2


def test_reset_cache_solo_borra_la_cuenta_activa(monkeypatch):
    monkeypatch.setattr(obs_client, "_resolve_project_id", lambda creds, region: f"pid-{creds.ak}")
    _login(AK_A, SK_A)
    obs_client.project_id("la-south-2")
    _login(AK_B, SK_B)
    obs_client.project_id("la-south-2")
    assert len(obs_client._project_id_cache) == 2

    obs_client.reset_cache()  # cuenta activa = B
    keys = list(obs_client._project_id_cache)
    assert len(keys) == 1
    assert keys[0][0] == obs_client._ak_fingerprint(AK_A)


# --- 3. caches de billing con dimensión de cuenta --------------------------

class _FakeRecord:
    def __init__(self, ak):
        self.resource_id = f"ecs-of-{ak}"
        self.resource_name = f"vm-{ak}"
        self.usage = 3600.0
        self.amount = 10.0
        self.unit_price = 0.01


class _FakeResp:
    def __init__(self, records):
        self.fee_records = records


class _FakeBssClient:
    """Devuelve records distintos según la cuenta activa — como la API real."""

    def list_customerself_resource_records(self, req):
        creds = credentials.resolve_creds()
        if getattr(req, "offset", 0):
            return _FakeResp([])
        return _FakeResp([_FakeRecord(creds.access_key)])


def test_bss_ecs_usage_no_filtra_entre_cuentas(monkeypatch):
    monkeypatch.setattr(obs_client, "bss_client", lambda: _FakeBssClient())
    monkeypatch.setattr(obs_billing, "_is_closed_cycle", lambda cycle: False)

    _login(AK_A, SK_A)
    a = obs_billing.bss_ecs_usage("2025-01")
    _login(AK_B, SK_B)
    b = obs_billing.bss_ecs_usage("2025-01")

    assert a is not None and b is not None
    assert list(a) == [f"ecs-of-{AK_A}"]
    assert list(b) == [f"ecs-of-{AK_B}"]


def test_cache_en_disco_de_billing_lleva_la_cuenta_en_la_key(monkeypatch):
    """Los meses cerrados se cachean en disco para siempre: si la key no lleva la
    cuenta, la factura de un tenant queda servida a todos de forma permanente."""
    written: list[str] = []
    monkeypatch.setattr(obs_client, "bss_client", lambda: _FakeBssClient())
    monkeypatch.setattr(obs_billing, "_is_closed_cycle", lambda cycle: True)
    monkeypatch.setattr(obs_billing, "_bss_disk_get", lambda key: None)
    monkeypatch.setattr(obs_billing, "_bss_disk_set", lambda key, data: written.append(key))

    _login(AK_A, SK_A)
    obs_billing.bss_ecs_usage("2025-01")
    _login(AK_B, SK_B)
    obs_billing.bss_ecs_usage("2025-01")

    assert len(written) == 2
    assert written[0] != written[1]
    assert obs_client._ak_fingerprint(AK_A) in written[0]
    assert obs_client._ak_fingerprint(AK_B) in written[1]


# --- 4. los pools de threads no pierden las creds --------------------------

def test_bind_creds_propaga_al_thread_pool():
    """ThreadPoolExecutor no propaga ContextVars: sin bind_creds los workers se
    quedaban sin cuenta (antes lo tapaba el fallback global)."""
    _login(AK_A, SK_A)

    def _worker(_):
        c = credentials.resolve_creds()
        return None if c is None else c.access_key

    with ThreadPoolExecutor(max_workers=4) as ex:
        sin_bind = list(ex.map(_worker, range(4)))
        con_bind = list(ex.map(credentials.bind_creds(_worker), range(4)))

    assert sin_bind == [None] * 4          # comportamiento del pool crudo
    assert con_bind == [AK_A] * 4


# --- 5. el MCP hwc-ops corre con UNA cuenta: no rutear la de otro ----------

def test_hwc_ops_solo_si_la_cuenta_del_request_es_la_del_mcp(monkeypatch):
    from app import mcp_client

    monkeypatch.setattr(mcp_client, "MCP_HUAWEI_PER_REQUEST_CREDS", False)
    monkeypatch.setattr(mcp_client, "MCP_HUAWEI_ACCOUNT_AK", AK_A)
    _login(AK_A, SK_A)
    assert mcp_client._hwc_ops_allowed() is True
    _login(AK_B, SK_B)
    assert mcp_client._hwc_ops_allowed() is False
    credentials.clear()
    assert mcp_client._hwc_ops_allowed() is False


def test_hwc_ops_deshabilitado_si_no_se_declara_la_cuenta(monkeypatch):
    """Sin MCP_HUAWEI_ACCOUNT_AK no se puede verificar de quién son los datos."""
    from app import mcp_client

    monkeypatch.setattr(mcp_client, "MCP_HUAWEI_PER_REQUEST_CREDS", False)
    monkeypatch.setattr(mcp_client, "MCP_HUAWEI_ACCOUNT_AK", "")
    _login(AK_A, SK_A)
    assert mcp_client._hwc_ops_allowed() is False


async def test_call_tool_no_rutea_a_hwc_ops_con_cuenta_ajena(monkeypatch):
    """El routing por intención tiene que cortar ANTES de llamar al MCP."""
    from app import mcp_client

    monkeypatch.setattr(mcp_client, "MCP_HUAWEI_PER_REQUEST_CREDS", False)
    monkeypatch.setattr(mcp_client, "MCP_HUAWEI_URL", "http://hwc-ops:8080")
    monkeypatch.setattr(mcp_client, "MCP_HUAWEI_ACCOUNT_AK", AK_A)

    called = []

    async def _boom(url, tool, args=None):
        called.append(tool)
        return {"status": "ok"}

    monkeypatch.setattr(mcp_client, "list_tools", _boom)

    _login(AK_B, SK_B)  # usuario de OTRA cuenta
    res = await mcp_client.call_tool("", "execute", {"query": "listame las ECS que tengo"})
    assert res["status"] == "skipped"
    assert "otra cuenta" in res["result"]
    assert called == []


# --- 6. credenciales por request al MCP hwc-ops ---------------------------

def test_con_creds_por_request_cada_usuario_puede_consultar(monkeypatch):
    """Con el modo per-request, el MCP usa las creds que le mandamos: ya no hace
    falta que la cuenta coincida con la del contenedor."""
    from app import mcp_client

    monkeypatch.setattr(mcp_client, "MCP_HUAWEI_PER_REQUEST_CREDS", True)
    monkeypatch.setattr(mcp_client, "MCP_HUAWEI_ACCOUNT_AK", AK_A)

    _login(AK_B, SK_B)  # cuenta distinta a la del contenedor
    assert mcp_client._hwc_ops_allowed() is True

    credentials.clear()  # sin creds no hay nada que mandar
    assert mcp_client._hwc_ops_allowed() is False


def test_los_headers_llevan_las_creds_del_usuario(monkeypatch):
    from app import mcp_client

    monkeypatch.setattr(mcp_client, "MCP_HUAWEI_PER_REQUEST_CREDS", True)
    _login(AK_B, SK_B)
    headers = mcp_client._hwc_creds_headers()
    assert headers["X-Huawei-Access-Key"] == AK_B
    assert headers["X-Huawei-Secret-Key"] == SK_B
    assert headers["X-Huawei-Region"]

    credentials.clear()
    assert mcp_client._hwc_creds_headers() == {}


async def test_las_creds_solo_viajan_al_mcp_de_huawei(monkeypatch):
    """El MCP de terraform es un registry público: no tiene por qué verlas."""
    from app import mcp_client

    monkeypatch.setattr(mcp_client, "MCP_HUAWEI_PER_REQUEST_CREDS", True)
    monkeypatch.setattr(mcp_client, "MCP_HUAWEI_URL", "http://hwc-ops:8080")
    monkeypatch.setattr(mcp_client, "MCP_TERRAFORM_URL", "http://tf-mcp:8080")
    _login(AK_A, SK_A)

    vistos: dict[str, dict] = {}

    class _FakeResponse:
        status_code = 200
        headers: dict = {}

        def json(self):
            return {"result": {}}

    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def post(self, endpoint, json=None, headers=None):
            vistos[endpoint] = dict(headers or {})
            return _FakeResponse()

        async def aclose(self):
            pass

    monkeypatch.setattr(mcp_client.httpx, "AsyncClient", _FakeClient)

    await mcp_client._mcp_session("http://hwc-ops:8080")
    await mcp_client._mcp_session("http://tf-mcp:8080")

    hwc = vistos["http://hwc-ops:8080/mcp"]
    tf = vistos["http://tf-mcp:8080/mcp"]
    assert hwc["X-Huawei-Access-Key"] == AK_A
    assert "X-Huawei-Access-Key" not in tf
    assert "X-Huawei-Secret-Key" not in tf
    credentials.clear()


# --- 7. el cache de inventario también lleva cuenta ------------------------

def test_el_inventario_no_se_comparte_entre_cuentas(monkeypatch):
    """list_resources cacheaba por (región, tipos): dos usuarios en la misma
    región compartían inventario durante el TTL. Lo destapó un test de otro
    módulo que quedaba viendo los recursos que había cacheado el anterior."""
    from app import observability_service as obs

    obs._list_resources_cache.update(key=None, ts=0, data=None)

    llamadas = {"n": 0}

    def lister_falso(*a, **kw):
        llamadas["n"] += 1
        creds = credentials.resolve_creds()
        return [{"type": "ecs", "id": f"ecs-de-{creds.access_key}", "region": creds.region}]

    monkeypatch.setattr(obs, "_LISTERS", {"ecs": lister_falso})

    _login(AK_A, SK_A)
    a = obs.list_resources()
    _login(AK_B, SK_B)          # misma región, otra cuenta
    b = obs.list_resources()

    assert a[0]["id"] == f"ecs-de-{AK_A}"
    assert b[0]["id"] == f"ecs-de-{AK_B}", "le sirvió el inventario de la otra cuenta"
    assert llamadas["n"] == 2, "cada cuenta tiene que listar la suya"

    # Y dentro de la misma cuenta el cache sigue funcionando.
    obs.list_resources()
    assert llamadas["n"] == 2
    credentials.clear()
