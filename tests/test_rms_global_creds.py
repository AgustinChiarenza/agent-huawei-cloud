"""RMS es un servicio global: quiere GlobalCredentials.

El inventario "Toda la cuenta (RMS)" —que es el modo que trae marcado la vista
de Ops— devolvía SIEMPRE cero recursos. No fallaba: el SDK rechazaba las
credenciales con `TypeError: credential type error, supported credential type is
GlobalCredentials`, `_safe` se lo tragaba y la tabla quedaba vacía. Cero recursos
porque no hay y cero porque el cliente estaba mal armado se veían idénticos.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")

import pytest
from huaweicloudsdkcore.auth.credentials import BasicCredentials, GlobalCredentials

from app import credentials, obs_client
from app import observability_service as obs
from app.obs_client import ObsError


@pytest.fixture(autouse=True)
def creds():
    credentials.set_credentials("AK-RMS", "SK-RMS", "la-south-2")
    obs_client.reset_cache()
    yield
    credentials.clear()
    obs_client.reset_cache()


@pytest.fixture
def espia(monkeypatch):
    """Intercepta con qué credenciales se arma cada cliente, sin salir a la red."""
    usadas = {}

    class _Builder:
        def with_credentials(self, c):
            usadas["cred"] = c
            return self

        def with_region(self, r):
            usadas["region"] = r
            return self

        def with_http_config(self, cfg):
            usadas["timeout"] = cfg.timeout
            return self

        def build(self):
            return object()

    class _Client:
        @staticmethod
        def new_builder():
            return _Builder()

    import importlib
    real = importlib.import_module

    def _fake_import(nombre):
        if nombre.startswith("huaweicloudsdk") and "client" in nombre:
            mod = type("M", (), {})
            for _, _, cm, cc in obs_client._SERVICES.values():
                if cm == nombre:
                    setattr(mod, cc, _Client)
            return mod
        return real(nombre)

    monkeypatch.setattr(obs_client.importlib, "import_module", _fake_import)
    return usadas


def test_rms_se_arma_con_credenciales_globales(espia):
    obs_client._build_client("rms", obs_client.require_creds())
    assert isinstance(espia["cred"], GlobalCredentials), \
        "con BasicCredentials el SDK rechaza la llamada y el inventario queda vacío"


def test_rms_no_pide_project_id(espia, monkeypatch):
    """Los servicios globales no tienen project: pedirlo era una llamada IAM de
    más y, en cuentas sin el proyecto resuelto, un error."""
    def _explota(*a, **kw):
        raise AssertionError("un servicio global no debería resolver project_id")

    monkeypatch.setattr(obs_client, "_project_id_for", _explota)
    obs_client._build_client("rms", obs_client.require_creds())


def test_los_servicios_regionales_siguen_con_basic(espia, monkeypatch):
    monkeypatch.setattr(obs_client, "_project_id_for", lambda *a, **kw: "pid-1")
    obs_client._build_client("ecs", obs_client.require_creds())
    assert isinstance(espia["cred"], BasicCredentials)
    assert not isinstance(espia["cred"], GlobalCredentials)


def test_si_rms_falla_lo_dice_en_vez_de_devolver_vacio(monkeypatch):
    """Una lista vacía es una respuesta legítima ("no tenés recursos"); usarla
    también para "no pude preguntar" es lo que hizo que esto pasara meses sin
    que nadie lo viera."""
    class _Roto:
        def list_all_resources(self, req):
            raise TypeError("credential type error, supported credential type is GlobalCredentials")

    monkeypatch.setattr(obs_client, "client", lambda s: _Roto())
    with pytest.raises(ObsError) as e:
        obs.list_all_resources()
    assert "RMS" in str(e.value)


def test_todos_los_clientes_salen_con_el_timeout_corto(espia, monkeypatch):
    """El SDK trae 120 s de lectura; af-south-1 colgó cada lister ese tiempo.
    Global o regional, el cliente tiene que armarse con el timeout nuestro."""
    monkeypatch.delenv("HUAWEI_SDK_TIMEOUT", raising=False)
    monkeypatch.setattr(obs_client, "_project_id_for", lambda *a, **kw: "pid-1")
    obs_client._build_client("rms", obs_client.require_creds())
    assert espia["timeout"] == (10.0, 30.0)
    obs_client._build_client("ecs", obs_client.require_creds())
    assert espia["timeout"] == (10.0, 30.0)
