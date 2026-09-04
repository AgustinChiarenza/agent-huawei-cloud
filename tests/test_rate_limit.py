"""Rate limiting: la key del cliente no puede ser falsificable, y los buckets
no pueden crecer para siempre."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")
_TEST_DB = Path("/tmp/hwc_iac_test_ratelimit.db")
if _TEST_DB.exists():
    _TEST_DB.unlink()
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_TEST_DB}")

import pytest
from fastapi.testclient import TestClient

from app import rate_limit
from app.database import Base, engine
from app.main import app


@pytest.fixture(autouse=True)
def fresh():
    rate_limit.reset()
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)
    rate_limit.reset()


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def _login(client, headers=None):
    return client.post(
        "/api/users/login",
        json={"email": "nadie@example.com", "password": "loquesea1"},
        headers=headers or {},
    )


def test_login_se_limita_a_5_por_minuto(client):
    codes = [_login(client).status_code for _ in range(7)]
    assert codes.count(429) >= 2, codes


def test_x_forwarded_for_no_saltea_el_limite(client):
    """Sin proxy de confianza declarado, rotar el XFF no debe dar cupos nuevos:
    era un bypass completo del anti-bruteforce de login."""
    assert rate_limit.TRUST_PROXY_HEADERS is False  # default seguro
    codes = [
        _login(client, {"X-Forwarded-For": f"10.0.0.{i}"}).status_code
        for i in range(8)
    ]
    assert 429 in codes, codes


def test_con_proxy_de_confianza_el_xff_si_separa_clientes(monkeypatch):
    monkeypatch.setattr(rate_limit, "TRUST_PROXY_HEADERS", True)

    class _Req:
        def __init__(self, xff):
            self.headers = {"x-forwarded-for": xff}
            self.state = type("S", (), {"user_id": None})()
            self.client = type("C", (), {"host": "1.2.3.4"})()

    assert rate_limit._client_key(_Req("10.0.0.1")) == "ip:10.0.0.1"
    assert rate_limit._client_key(_Req("10.0.0.2")) == "ip:10.0.0.2"


def test_los_buckets_se_liberan(monkeypatch):
    """Antes cada (path, key) quedaba en el dict para siempre."""
    monkeypatch.setattr(rate_limit, "_SWEEP_EVERY", 10)
    for i in range(60):
        rate_limit.is_rate_limited("/api/users/login", f"ip:10.0.0.{i}", 5, 60)
    assert len(rate_limit._window) > 0
    # Todo lo anterior queda fuera de ventana → el próximo barrido lo limpia.
    monkeypatch.setattr(rate_limit, "_MAX_WINDOW", 0)
    for _ in range(10):
        rate_limit.is_rate_limited("/api/users/login", "ip:9.9.9.9", 5, 60)
    assert len(rate_limit._window) <= 2, len(rate_limit._window)


def test_los_endpoints_que_cuestan_plata_tienen_limite():
    """Deepgram (stt/tts) factura por llamada y /api/extract parsea PDFs."""
    limitados = {prefix for prefix, _, _ in rate_limit.LIMITS}
    for path in ("/api/stt", "/api/tts", "/api/extract"):
        assert path in limitados, f"{path} sin rate limit"


def test_tts_devuelve_429_al_pasarse(client):
    tok = client.post(
        "/api/users/register", json={"email": "rl@example.com", "password": "password123"}
    ).json()["access_token"]
    headers = {"Authorization": f"Bearer {tok}"}
    codes = [
        client.post("/api/tts", json={"text": "hola"}, headers=headers).status_code
        for _ in range(25)
    ]
    assert 429 in codes, codes
