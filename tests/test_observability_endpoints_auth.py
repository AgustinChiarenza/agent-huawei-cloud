"""El exporter y el proxy de Grafana no pueden quedar abiertos.

`/api/obs/prometheus` usa las credenciales Huawei de un usuario real y devuelve
el inventario de la cuenta (ids, nombres, regiones, métricas). Estuvo en
PUBLIC_API_PATHS: con el 443 publicado, cualquiera se lo bajaba sin autenticarse.
`/grafana/*` quedaba fuera del middleware, que sólo cubre /api/*.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")
_TEST_DB = Path("/tmp/hwc_iac_test_obsauth.db")
if _TEST_DB.exists():
    _TEST_DB.unlink()
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_TEST_DB}")

import pytest
from fastapi.testclient import TestClient

from app import auth as auth_module
from app.database import Base, engine
from app.main import app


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


def _token(client, email="obs@example.com"):
    return client.post(
        "/api/users/register", json={"email": email, "password": "password123"}
    ).json()["access_token"]


def test_el_exporter_no_es_publico(client):
    assert "/api/obs/prometheus" not in auth_module.PUBLIC_API_PATHS
    assert client.get("/api/obs/prometheus").status_code == 401


def test_el_exporter_acepta_el_jwt_del_front(client):
    tok = _token(client)
    r = client.get("/api/obs/prometheus", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 200
    assert "huawei_exporter_up" in r.text


def test_el_exporter_acepta_el_token_de_scrape(client, monkeypatch):
    monkeypatch.setattr(auth_module, "PROM_SCRAPE_TOKEN", "token-de-scrape-secreto")
    r = client.get(
        "/api/obs/prometheus", headers={"Authorization": "Bearer token-de-scrape-secreto"}
    )
    assert r.status_code == 200


def test_un_token_de_scrape_equivocado_no_entra(client, monkeypatch):
    monkeypatch.setattr(auth_module, "PROM_SCRAPE_TOKEN", "token-de-scrape-secreto")
    r = client.get("/api/obs/prometheus", headers={"Authorization": "Bearer otra-cosa"})
    assert r.status_code == 401


def test_sin_token_configurado_no_se_abre_el_endpoint(client, monkeypatch):
    """Un PROM_SCRAPE_TOKEN vacío no puede volver público el exporter."""
    monkeypatch.setattr(auth_module, "PROM_SCRAPE_TOKEN", "")
    assert auth_module.is_valid_scrape_token("") is False
    assert auth_module.is_valid_scrape_token(None) is False
    assert client.get("/api/obs/prometheus").status_code == 401


def test_el_token_de_scrape_no_abre_otras_rutas(client, monkeypatch):
    monkeypatch.setattr(auth_module, "PROM_SCRAPE_TOKEN", "token-de-scrape-secreto")
    h = {"Authorization": "Bearer token-de-scrape-secreto"}
    assert client.get("/api/obs/overview", headers=h).status_code == 401
    assert client.get("/api/conversations", headers=h).status_code == 401


def test_grafana_sin_sesion_da_401(client):
    """Sin esto el proxy quedaba abierto: el middleware sólo cubre /api/*."""
    assert client.get("/grafana/", follow_redirects=False).status_code == 401
    assert client.get("/grafana/d/huawei-overview").status_code == 401


@pytest.fixture
def grafana_mockeado(monkeypatch):
    """Doble del container de Grafana: acá sólo se prueba la puerta de auth."""
    from app import grafana_proxy

    class _Resp:
        status_code = 200
        headers: dict = {}
        content = b"<html>dashboard</html>"

    class _Client:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def request(self, *a, **kw):
            return _Resp()

    monkeypatch.setattr(grafana_proxy.httpx, "AsyncClient", _Client)


def test_la_cookie_de_sesion_habilita_el_iframe(client, grafana_mockeado):
    """El iframe es un documento: no puede mandar bearer, sólo la cookie."""
    tok = _token(client, "iframe@example.com")
    r = client.post("/api/users/session", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 200
    assert auth_module.SESSION_COOKIE in r.cookies

    # Con la cookie ya en el client, el proxy deja pasar.
    assert client.get("/grafana/d/huawei-overview").status_code == 200


def test_el_proxy_no_le_pasa_el_jwt_a_grafana(client, monkeypatch):
    """Grafana no necesita las credenciales de la app y no debería verlas."""
    from app import grafana_proxy

    visto = {}

    class _Resp:
        status_code = 200
        headers: dict = {}
        content = b"ok"

    class _Client:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def request(self, method, url, headers=None, content=None):
            visto.update(headers or {})
            return _Resp()

    monkeypatch.setattr(grafana_proxy.httpx, "AsyncClient", _Client)
    tok = _token(client, "nofwd@example.com")
    client.post("/api/users/session", headers={"Authorization": f"Bearer {tok}"})
    client.get("/grafana/d/huawei-overview", headers={"Authorization": f"Bearer {tok}"})

    enviados = {k.lower() for k in visto}
    assert "authorization" not in enviados
    assert "cookie" not in enviados


def test_logout_borra_la_cookie(client, grafana_mockeado):
    tok = _token(client, "out@example.com")
    client.post("/api/users/session", headers={"Authorization": f"Bearer {tok}"})
    client.post("/api/users/logout")
    assert not client.cookies.get(auth_module.SESSION_COOKIE)
    assert client.get("/grafana/d/huawei-overview").status_code == 401
