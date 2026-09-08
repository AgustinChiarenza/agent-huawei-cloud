"""Tests de hardening: M5 (guardrails fail-closed) y L6 (MAAS https)."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")
_TEST_DB = Path("/tmp/hwc_iac_test_harden.db")
if _TEST_DB.exists():
    _TEST_DB.unlink()
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_TEST_DB}")

import pytest
from fastapi.testclient import TestClient

from app.database import Base, SessionLocal, engine
from app.main import app
from app.models import Agent, Conversation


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


def _auth_header(token):
    return {"Authorization": f"Bearer {token}"}


def _owned_conv(user_id=1):
    with SessionLocal() as db:
        agent = db.query(Agent).first()
        conv = Conversation(title="c", agent_id=agent.id, user_id=user_id)
        db.add(conv)
        db.commit()
        db.refresh(conv)
        return conv.id


# --- M5: guardrails fail-closed ---

def test_guardrails_strict_blocks_apply_on_eval_error(client, monkeypatch):
    """HWC_GUARDRAILS_STRICT=1 + guardrails.evaluate_conversation lanza → 500
    (fail-closed), en vez de dejar pasar el apply (fail-open).

    Corre en modo apply_auto, que es el único donde /api/tf/run ejecuta el apply
    directo. En modo plan el arnés de permisos lo propone antes de llegar acá, y
    los guardrails se evalúan al proponer y otra vez al ejecutar la aprobación
    (ver actions._ejecutar_tf).
    """
    monkeypatch.setenv("HWC_GUARDRAILS_STRICT", "1")
    # Forzar guardrails habilitado.
    monkeypatch.setenv("HWC_GUARDRAILS_ENABLED", "1")

    async def _boom(_conv_id):
        raise RuntimeError("eval roto")

    monkeypatch.setattr("app.tf_guardrails.evaluate_conversation", _boom)

    tok = client.post("/api/users/register", json={"email": "a@example.com", "password": "password123"}).json()["access_token"]
    conv_id = _owned_conv(1)
    client.put(f"/api/conversations/{conv_id}/mode", json={"mode": "apply_auto"},
               headers=_auth_header(tok))
    res = client.post("/api/tf/run", json={"conversation_id": conv_id, "command": "apply"}, headers=_auth_header(tok))
    assert res.status_code == 500, res.text
    assert "fail-closed" in res.json()["detail"].lower() or "guardrails" in res.json()["detail"].lower()


def test_guardrails_failopen_by_default(client, monkeypatch):
    """Sin STRICT, un error de guardrails no bloquea (fail-open): el apply sigue
    y falla después por terraform/creds, pero NO con 500 de guardrails."""
    monkeypatch.delenv("HWC_GUARDRAILS_STRICT", raising=False)
    monkeypatch.setenv("HWC_GUARDRAILS_ENABLED", "1")

    async def _boom(_conv_id):
        raise RuntimeError("eval roto")

    monkeypatch.setattr("app.tf_guardrails.evaluate_conversation", _boom)

    tok = client.post("/api/users/register", json={"email": "a@example.com", "password": "password123"}).json()["access_token"]
    conv_id = _owned_conv(1)
    client.put(f"/api/conversations/{conv_id}/mode", json={"mode": "apply_auto"},
               headers=_auth_header(tok))
    res = client.post("/api/tf/run", json={"conversation_id": conv_id, "command": "apply"}, headers=_auth_header(tok))
    # No es el 500 fail-closed de guardrails. (Puede ser 200 con success=False si
    # terraform corre, u otro error, pero no el mensaje de fail-closed.)
    assert res.status_code != 500 or "fail-closed" not in res.json().get("detail", "").lower()


# --- L6: MAAS https enforcement ---

def test_maas_require_https_rejects_http(monkeypatch):
    from app import maas_client
    monkeypatch.setenv("MAAS_REQUIRE_HTTPS", "1")
    monkeypatch.setattr(maas_client, "MAAS_BASE_URL", "http://maas.internal/v1")
    monkeypatch.setattr(maas_client, "MAAS_API_KEY", "k")
    with pytest.raises(ValueError, match="https://"):
        maas_client._check_config()


def test_maas_require_https_accepts_https(monkeypatch):
    from app import maas_client
    monkeypatch.setenv("MAAS_REQUIRE_HTTPS", "1")
    monkeypatch.setattr(maas_client, "MAAS_BASE_URL", "https://maas.api/v1")
    monkeypatch.setattr(maas_client, "MAAS_API_KEY", "k")
    # No raise.
    maas_client._check_config()


def test_maas_https_not_required_by_default(monkeypatch):
    from app import maas_client
    monkeypatch.delenv("MAAS_REQUIRE_HTTPS", raising=False)
    monkeypatch.setattr(maas_client, "MAAS_BASE_URL", "http://maas.internal/v1")
    monkeypatch.setattr(maas_client, "MAAS_API_KEY", "k")
    maas_client._check_config()  # no raise


# --- X-Credential-Id inválido: 400 en vez de caer a la cuenta activa ---

def test_x_credential_id_invalido_da_400(client):
    """Un header basura se ignoraba y la request seguía contra la cuenta activa:
    pedías la cuenta X y te respondía la Y sin decirte nada."""
    tok = client.post(
        "/api/users/register", json={"email": "h@example.com", "password": "password123"}
    ).json()["access_token"]
    headers = {**_auth_header(tok), "X-Credential-Id": "no-soy-un-int"}
    res = client.get("/api/auth/status", headers=headers)
    assert res.status_code == 400, res.text
    assert "X-Credential-Id" in res.json()["detail"]


def test_x_credential_id_valido_pasa(client):
    tok = client.post(
        "/api/users/register", json={"email": "h2@example.com", "password": "password123"}
    ).json()["access_token"]
    headers = {**_auth_header(tok), "X-Credential-Id": "7"}
    assert client.get("/api/auth/status", headers=headers).status_code == 200


# --- Uploads con tope de tamaño (antes: read() del archivo entero a memoria) ---

def test_extract_rechaza_archivo_gigante(client, monkeypatch):
    from app import main as main_module
    monkeypatch.setattr(main_module, "MAX_UPLOAD_DOC_MB", 1)
    tok = client.post(
        "/api/users/register", json={"email": "up@example.com", "password": "password123"}
    ).json()["access_token"]
    big = b"x" * (2 * 1024 * 1024)
    res = client.post(
        "/api/extract",
        files={"file": ("gordo.pdf", big, "application/pdf")},
        headers=_auth_header(tok),
    )
    assert res.status_code == 413, res.text
    assert "MB" in res.json()["detail"]


def test_stt_rechaza_audio_gigante(client, monkeypatch):
    from app import main as main_module
    monkeypatch.setattr(main_module, "MAX_UPLOAD_AUDIO_MB", 1)
    tok = client.post(
        "/api/users/register", json={"email": "up2@example.com", "password": "password123"}
    ).json()["access_token"]
    res = client.post(
        "/api/stt",
        files={"audio": ("a.webm", b"y" * (2 * 1024 * 1024), "audio/webm")},
        headers=_auth_header(tok),
    )
    assert res.status_code == 413, res.text


def test_tts_rechaza_texto_gigante(client, monkeypatch):
    from app import main as main_module
    monkeypatch.setattr(main_module, "MAX_TTS_CHARS", 100)
    tok = client.post(
        "/api/users/register", json={"email": "up3@example.com", "password": "password123"}
    ).json()["access_token"]
    res = client.post(
        "/api/tts", json={"text": "a" * 500}, headers=_auth_header(tok)
    )
    assert res.status_code == 413, res.text
