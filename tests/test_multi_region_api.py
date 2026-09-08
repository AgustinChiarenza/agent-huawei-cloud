"""Los endpoints del inventario multi-región.

La ruta es un passthrough fino, pero es donde un argumento en el orden
equivocado (`types` por `regiones`) no rompe nada visible: devuelve recursos,
sólo que los de la región que no era.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")
_TEST_DB = Path("/tmp/hwc_iac_test_multiregion.db")
if _TEST_DB.exists():
    _TEST_DB.unlink()
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_TEST_DB}")

import pytest
from fastapi.testclient import TestClient

from app import credential_store, obs_regions, observability_service
from app.database import Base, SessionLocal, engine
from app.main import app
from app.models import User


@pytest.fixture(autouse=True)
def fresh_db():
    from app import rate_limit
    rate_limit.reset()
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)


@pytest.fixture
def auth():
    with TestClient(app) as c:
        tok = c.post("/api/users/register",
                     json={"email": "mr@example.com", "password": "password123"}).json()["access_token"]
        h = {"Authorization": f"Bearer {tok}"}
        # Creds Huawei de mentira: no salen a la red (los servicios están
        # mockeados), y la DB es un SQLite descartable de /tmp.
        db = SessionLocal()
        try:
            user = db.query(User).first()
            credential_store.save_credentials(db, user.id, "AK-API-TEST", "SK-API-TEST", "la-south-2")
        finally:
            db.close()
        yield c, h


def test_regions_devuelve_las_de_la_cuenta(auth, monkeypatch):
    c, h = auth
    monkeypatch.setattr(obs_regions, "regiones_a_mirar", lambda _r: ["la-south-2", "cn-north-4"])
    r = c.get("/api/obs/regions", headers=h)
    assert r.status_code == 200
    assert r.json() == {"regiones": ["la-south-2", "cn-north-4"], "login": "la-south-2"}


def test_el_filtro_de_region_llega_al_servicio(auth, monkeypatch):
    c, h = auth
    visto = {}

    def _fake(types=None, regiones=None):
        visto["types"], visto["regiones"] = types, regiones
        return [{"type": "ecs", "id": "i-1", "region": "cn-north-4"}]

    monkeypatch.setattr(observability_service, "list_resources", _fake)
    r = c.get("/api/obs/resources?types=ecs&regiones=cn-north-4", headers=h)
    assert r.status_code == 200
    assert visto == {"types": ["ecs"], "regiones": ["cn-north-4"]}
    assert r.json()["items"][0]["region"] == "cn-north-4"


def test_sin_filtro_no_acota_regiones(auth, monkeypatch):
    c, h = auth
    visto = {}

    def _fake(types=None, regiones=None):
        visto["regiones"] = regiones
        return []

    monkeypatch.setattr(observability_service, "list_resources", _fake)
    assert c.get("/api/obs/resources", headers=h).status_code == 200
    assert visto["regiones"] is None, "None = el servicio decide (todas las de la cuenta)"


def test_regions_exige_credenciales(auth):
    c, _ = auth
    assert c.get("/api/obs/regions").status_code == 401
