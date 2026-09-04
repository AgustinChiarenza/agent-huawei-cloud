"""Tests de ownership (IDOR) de los endpoints de Terraform.

Verifica que un usuario no pueda operar (write/run/pipeline/drift/reconcile/
guardrails) sobre el conversation_id de otro usuario. Defensa contra H1:
los endpoints de TF trabajan sobre el work dir /tmp/.../<conv_id>, así que
sin el check de ownership un usuario podría correr terraform sobre la
conversación ajena.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")
_TEST_DB = Path("/tmp/hwc_iac_test_tf_owner.db")
if _TEST_DB.exists():
    _TEST_DB.unlink()
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_TEST_DB}")

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.database import engine, Base, SessionLocal
from app.models import Conversation, Agent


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


def _register(client, email="alice@example.com", password="password123"):
    return client.post("/api/users/register", json={"email": email, "password": password})


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def two_users_with_conv(client):
    """A y B registrados; una conversación perteneciente a A."""
    tok_a = _register(client, "a@example.com").json()["access_token"]
    tok_b = _register(client, "b@example.com").json()["access_token"]
    with SessionLocal() as db:
        agent = db.query(Agent).first()
        assert agent is not None, "seed de agents no corrió"
        conv = Conversation(title="TF de A", agent_id=agent.id, user_id=1)
        db.add(conv)
        db.commit()
        db.refresh(conv)
        conv_id = conv.id
    return tok_a, tok_b, conv_id


def test_b_cannot_write_into_a_conv(client, two_users_with_conv):
    tok_a, tok_b, conv_id = two_users_with_conv
    body = {"conversation_id": conv_id, "files": [{"filename": "main.tf", "content": "# x"}]}
    # B → 404 (no es su conv)
    res_b = client.post("/api/tf/write", json=body, headers=_auth(tok_b))
    assert res_b.status_code == 404, res_b.text
    # A → 200 (es su conv)
    res_a = client.post("/api/tf/write", json=body, headers=_auth(tok_a))
    assert res_a.status_code == 200, res_a.text


def test_b_cannot_run_tf_on_a_conv(client, two_users_with_conv):
    tok_a, tok_b, conv_id = two_users_with_conv
    body = {"conversation_id": conv_id, "command": "validate"}
    # B → 404 antes de tocar terraform (ownership check primero)
    res_b = client.post("/api/tf/run", json=body, headers=_auth(tok_b))
    assert res_b.status_code == 404, res_b.text


def test_b_cannot_pipeline_a_conv(client, two_users_with_conv):
    tok_a, tok_b, conv_id = two_users_with_conv
    body = {"conversation_id": conv_id, "command": "pipeline"}
    res_b = client.post("/api/tf/pipeline", json=body, headers=_auth(tok_b))
    assert res_b.status_code == 404, res_b.text


def test_b_cannot_drift_a_conv(client, two_users_with_conv):
    tok_a, tok_b, conv_id = two_users_with_conv
    # B sin creds → 424 antes del ownership. Le damos creds a B para que llegue
    # al check de ownership y reciba 404.
    client.post("/api/auth/login", json={
        "access_key": "HPUAB1234", "secret_key": "SK_B", "region": "la-south-2",
    }, headers=_auth(tok_b))
    res_b = client.post("/api/tf/drift", json={"conversation_id": conv_id}, headers=_auth(tok_b))
    assert res_b.status_code == 404, res_b.text


def test_b_cannot_guardrails_evaluate_a_conv(client, two_users_with_conv):
    tok_a, tok_b, conv_id = two_users_with_conv
    client.post("/api/auth/login", json={
        "access_key": "HPUAB1234", "secret_key": "SK_B", "region": "la-south-2",
    }, headers=_auth(tok_b))
    res_b = client.post("/api/tf/guardrails/evaluate", json={"conversation_id": conv_id}, headers=_auth(tok_b))
    assert res_b.status_code == 404, res_b.text


def test_b_cannot_instantiate_module_in_a_conv(client, two_users_with_conv):
    """Regresión: /api/tf/modules/{name}/instantiate era el único endpoint de TF
    sin check de ownership — B podía escribir main.tf y correr terraform en el
    work dir de la conversación de A."""
    tok_a, tok_b, conv_id = two_users_with_conv
    client.post("/api/auth/login", json={
        "access_key": "HPUAB1234", "secret_key": "SK_B", "region": "la-south-2",
    }, headers=_auth(tok_b))
    res_b = client.post(
        "/api/tf/modules/vpc/instantiate",
        json={"conversation_id": conv_id, "params": {}},
        headers=_auth(tok_b),
    )
    assert res_b.status_code == 404, res_b.text


def test_nonexistent_conv_404(client, two_users_with_conv):
    tok_a, _, _ = two_users_with_conv
    body = {"conversation_id": 999999, "files": [{"filename": "main.tf", "content": "# x"}]}
    res = client.post("/api/tf/write", json=body, headers=_auth(tok_a))
    assert res.status_code == 404


def test_tf_endpoints_require_auth(client):
    """Sin JWT → 401 (no bypass por falta de current_user)."""
    body = {"conversation_id": 1, "files": [{"filename": "main.tf", "content": "# x"}]}
    assert client.post("/api/tf/write", json=body).status_code == 401
    assert client.post("/api/tf/run", json={"conversation_id": 1, "command": "validate"}).status_code == 401
    assert client.post("/api/tf/pipeline", json={"conversation_id": 1, "command": "pipeline"}).status_code == 401
