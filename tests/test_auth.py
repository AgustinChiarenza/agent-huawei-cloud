"""Tests de integración del auth de la app (users + JWT + protección de rutas).

Usa TestClient contra la app real con INSIGHTS_ENABLED=0 para no levantar el loop
proactivo. DB sqlite in-memory efímera por test (tmp_path) para no tocar la DB del repo.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Secrets de test (deben setearse antes de importar app.* que los lee a módulo).
os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")
# SQLite en archivo tmp (no :memory: → cada conexión vería su propia DB vacía).
_TEST_DB = Path("/tmp/hwc_iac_test_auth.db")
if _TEST_DB.exists():
    _TEST_DB.unlink()
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_TEST_DB}")

import pytest
from fastapi.testclient import TestClient

from app.auth import hash_password
from app.database import Base, SessionLocal, engine
from app.main import app
from app.models import User


@pytest.fixture(autouse=True)
def fresh_db():
    """Recrea el schema in-memory para cada test (aislamiento) + reset rate limit."""
    from app import rate_limit
    rate_limit.reset()
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def _register(client, email="alice@example.com", password="password123"):
    return client.post("/api/users/register", json={"email": email, "password": password})


def test_register_returns_token_and_first_user_is_admin(client):
    res = _register(client)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["token_type"] == "bearer"
    assert body["access_token"]
    assert body["user"]["email"] == "alice@example.com"
    assert body["user"]["is_admin"] is True  # primer usuario → admin


def test_register_cannot_self_grant_admin(client):
    """Regresión: `is_admin: true` en el body del registro NO debe dar admin.
    Antes el schema aceptaba el campo y el endpoint hacía `is_first or req.is_admin`
    → cualquiera se registraba como admin (escalación de privilegios)."""
    _register(client)  # primer usuario (admin por bootstrap)
    res = client.post(
        "/api/users/register",
        json={"email": "mallory@example.com", "password": "password123", "is_admin": True},
    )
    assert res.status_code == 200, res.text
    assert res.json()["user"]["is_admin"] is False

    # Y el rol tampoco quedó admin en la DB.
    with SessionLocal() as db:
        u = db.query(User).filter(User.email == "mallory@example.com").first()
        assert u is not None and bool(u.is_admin) is False


def test_register_blocked_when_public_registration_disabled(client, monkeypatch):
    """Con ALLOW_PUBLIC_REGISTRATION=0 sólo entra el bootstrap admin."""
    from app import main as main_module
    monkeypatch.setattr(main_module, "ALLOW_PUBLIC_REGISTRATION", False)
    first = _register(client)
    assert first.status_code == 200, first.text  # bootstrap siempre permitido
    second = client.post(
        "/api/users/register", json={"email": "bob@example.com", "password": "password123"}
    )
    assert second.status_code == 403


def test_register_duplicate_email_409(client):
    _register(client)
    res = _register(client)
    assert res.status_code == 409


def test_register_weak_password_400(client):
    res = client.post("/api/users/register", json={"email": "x@example.com", "password": "short"})
    assert res.status_code == 400


def test_login_success_and_me(client):
    _register(client, "bob@example.com", "supersecret1")
    res = client.post("/api/users/login", json={"email": "bob@example.com", "password": "supersecret1"})
    assert res.status_code == 200, res.text
    token = res.json()["access_token"]
    me = client.get("/api/users/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200
    assert me.json()["email"] == "bob@example.com"


def test_login_wrong_password_401(client):
    _register(client, "bob@example.com", "supersecret1")
    res = client.post("/api/users/login", json={"email": "bob@example.com", "password": "wrongpass11"})
    assert res.status_code == 401


def test_protected_route_without_token_401(client):
    # /api/agents está protegida.
    res = client.get("/api/agents")
    assert res.status_code == 401


def test_protected_route_with_token_200(client):
    reg = _register(client)
    token = reg.json()["access_token"]
    res = client.get("/api/agents", headers={"Authorization": f"Bearer {token}"})
    assert res.status_code == 200


def test_public_health_no_token(client):
    res = client.get("/api/health")
    assert res.status_code == 200


def test_invalid_token_401(client):
    res = client.get("/api/agents", headers={"Authorization": "Bearer not-a-jwt"})
    assert res.status_code == 401


# --- Flujo de creds Huawei por usuario ---


def _auth_header(token):
    return {"Authorization": f"Bearer {token}"}


def test_auth_status_no_creds(client):
    tok = _register(client).json()["access_token"]
    res = client.get("/api/auth/status", headers=_auth_header(tok))
    assert res.status_code == 200
    assert res.json()["configured"] is False


def test_auth_login_stores_and_status(client):
    tok = _register(client).json()["access_token"]
    h = _auth_header(tok)
    res = client.post("/api/auth/login", json={"access_key": "HPUATEST1234", "secret_key": "secret-xyz", "region": "la-south-2"}, headers=h)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["configured"] is True
    assert body["region"] == "la-south-2"
    assert "*" in body["access_key"]
    # status ahora configured
    st = client.get("/api/auth/status", headers=h).json()
    assert st["configured"] is True


def test_user_isolation_creds(client):
    a = _register(client, "a@example.com").json()["access_token"]
    b = _register(client, "b@example.com").json()["access_token"]
    client.post("/api/auth/login", json={"access_key": "AK_A", "secret_key": "SK_A", "region": "la-south-2"}, headers=_auth_header(a))
    # B no tiene creds
    st_b = client.get("/api/auth/status", headers=_auth_header(b)).json()
    assert st_b["configured"] is False
    # A sí
    st_a = client.get("/api/auth/status", headers=_auth_header(a)).json()
    assert st_a["configured"] is True


def test_auth_logout_clears_creds(client):
    tok = _register(client).json()["access_token"]
    h = _auth_header(tok)
    client.post("/api/auth/login", json={"access_key": "AK", "secret_key": "SK", "region": "la-south-2"}, headers=h)
    assert client.get("/api/auth/status", headers=h).json()["configured"] is True
    client.post("/api/auth/logout", headers=h)
    assert client.get("/api/auth/status", headers=h).json()["configured"] is False


def test_creds_not_in_os_environ_after_login(client):
    """Security: login no vuelca AK/SK a os.environ del proceso."""
    import os
    os.environ.pop("TF_VAR_access_key", None)
    os.environ.pop("TF_VAR_secret_key", None)
    tok = _register(client).json()["access_token"]
    client.post("/api/auth/login", json={"access_key": "AK_ENV_TEST", "secret_key": "SK_ENV_TEST", "region": "la-south-2"}, headers=_auth_header(tok))
    assert os.environ.get("TF_VAR_access_key") in (None, "AK_ENV_TEST")  # puede estar solo si vino de .env legacy
    # En el contexto de test no hay .env con TF_VAR_*, así que debe quedar ausente.
    assert os.environ.get("TF_VAR_access_key") is None or os.environ.get("TF_VAR_access_key") != "AK_ENV_TEST"


# --- Rate limiting + headers ---


def test_rate_limit_login(client):
    """6 logins fallidos seguidos → 429 en el 6to (límite 5/min)."""
    for _ in range(5):
        r = client.post("/api/users/login", json={"email": "nobody@example.com", "password": "wrongpass12"})
        assert r.status_code == 401
    r6 = client.post("/api/users/login", json={"email": "nobody@example.com", "password": "wrongpass12"})
    assert r6.status_code == 429


def test_security_headers_on_html(client):
    res = client.get("/")
    assert res.headers.get("X-Frame-Options") == "DENY"
    assert res.headers.get("X-Content-Type-Options") == "nosniff"
    assert "max-age=31536000" in res.headers.get("Strict-Transport-Security", "")
    assert "Content-Security-Policy" in res.headers
    assert "nonce-" in res.headers["Content-Security-Policy"]


def test_csp_nonce_in_html(client):
    res = client.get("/")
    # el nonce del inline script debe estar presente y coincidir con el header
    assert "nonce=" in res.text


# --- Multi-tenant: aislamiento de conversaciones ---


def test_conversation_isolation(client):
    from app.database import SessionLocal
    from app.models import Agent, Conversation
    a = _register(client, "a@example.com").json()["access_token"]
    b = _register(client, "b@example.com").json()["access_token"]
    # Crear una conversación perteneciente a A (vía DB, simulando un chat previo).
    with SessionLocal() as db:
        agent = db.query(Agent).first()
        assert agent is not None, "seed de agents no corrió"
        conv = Conversation(title="secreta de A", agent_id=agent.id, user_id=1)
        db.add(conv)
        db.commit()
    # A ve su conversación.
    res_a = client.get("/api/conversations", headers=_auth_header(a))
    assert res_a.status_code == 200
    titles_a = [c["title"] for c in res_a.json()]
    assert "secreta de A" in titles_a
    # B no la ve.
    res_b = client.get("/api/conversations", headers=_auth_header(b))
    assert res_b.status_code == 200
    titles_b = [c["title"] for c in res_b.json()]
    assert "secreta de A" not in titles_b
    # B no puede acceder por id directo (404).
    conv_id = res_a.json()[0]["id"]
    direct = client.get(f"/api/conversations/{conv_id}", headers=_auth_header(b))
    assert direct.status_code == 404


# --- Cambio de password ------------------------------------------------------


def _cambiar(client, token, actual, nueva):
    return client.post(
        "/api/users/password",
        json={"current_password": actual, "new_password": nueva},
        headers={"Authorization": f"Bearer {token}"},
    )


def test_cambio_de_password_deja_entrar_con_la_nueva_y_no_con_la_vieja(client):
    """El caso entero: si la vieja sigue sirviendo, el cambio no cambió nada."""
    token = _register(client, "bob@example.com", "supersecret1").json()["access_token"]
    assert _cambiar(client, token, "supersecret1", "otrasecreta9").status_code == 204

    nueva = client.post("/api/users/login",
                        json={"email": "bob@example.com", "password": "otrasecreta9"})
    vieja = client.post("/api/users/login",
                        json={"email": "bob@example.com", "password": "supersecret1"})
    assert nueva.status_code == 200, nueva.text
    assert vieja.status_code == 401


def test_sin_la_password_actual_no_se_puede_cambiar(client):
    """Un JWT robado alcanzaría para quedarse con la cuenta si el endpoint
    confiara sólo en estar autenticado."""
    token = _register(client, "bob@example.com", "supersecret1").json()["access_token"]
    res = _cambiar(client, token, "la-que-no-es", "otrasecreta9")
    assert res.status_code == 401
    # Y la original tiene que seguir funcionando.
    assert client.post("/api/users/login",
                       json={"email": "bob@example.com",
                             "password": "supersecret1"}).status_code == 200


def test_el_cambio_exige_token(client):
    _register(client, "bob@example.com", "supersecret1")
    res = client.post("/api/users/password",
                      json={"current_password": "supersecret1",
                            "new_password": "otrasecreta9"})
    assert res.status_code == 401


def test_la_password_nueva_respeta_el_minimo_del_registro(client):
    """Si acá el mínimo fuera más laxo, cambiarla sería la forma de esquivar la
    validación del alta."""
    token = _register(client, "bob@example.com", "supersecret1").json()["access_token"]
    assert _cambiar(client, token, "supersecret1", "corta").status_code == 422


def test_no_se_puede_cambiar_la_password_por_la_misma(client):
    """Devolver 204 sin cambiar nada hace creer que la rotación se hizo."""
    token = _register(client, "bob@example.com", "supersecret1").json()["access_token"]
    assert _cambiar(client, token, "supersecret1", "supersecret1").status_code == 400


def test_el_cambio_no_le_toca_la_password_a_otro_usuario(client):
    """El endpoint saca el usuario del token, no del body: si mirara un email
    de afuera, cualquiera le cambiaría la password a cualquiera."""
    _register(client, "alice@example.com", "supersecret1")
    token_bob = _register(client, "bob@example.com", "password456").json()["access_token"]
    assert _cambiar(client, token_bob, "password456", "otrasecreta9").status_code == 204
    assert client.post("/api/users/login",
                       json={"email": "alice@example.com",
                             "password": "supersecret1"}).status_code == 200
