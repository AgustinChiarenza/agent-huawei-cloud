"""Tests del credential_store (Fernet) y aislamiento por usuario."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")
_TEST_DB = Path("/tmp/hwc_iac_test_credstore.db")
if _TEST_DB.exists():
    _TEST_DB.unlink()
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_TEST_DB}")

import pytest

from app import credential_store
from app.auth import hash_password
from app.credentials import Credentials
from app.database import Base, SessionLocal, engine
from app.models import User


@pytest.fixture(autouse=True)
def fresh_db():
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)


def _make_user(db, email="alice@example.com"):
    u = User(email=email, password_hash=hash_password("password123"))
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def test_save_load_roundtrip():
    with SessionLocal() as db:
        u = _make_user(db)
        saved = credential_store.save_credentials(db, u.id, "HPUATEST1234", "secret-xyz", "la-south-2")
        assert isinstance(saved, Credentials)
        loaded = credential_store.load_credentials(db, u.id)
        assert loaded.access_key == "HPUATEST1234"
        assert loaded.secret_key == "secret-xyz"
        assert loaded.region == "la-south-2"


def test_stored_encrypted_not_plaintext():
    with SessionLocal() as db:
        u = _make_user(db)
        credential_store.save_credentials(db, u.id, "HPUATEST1234", "secret-xyz", "la-south-2")
        from app.models import HuaweiCredential
        row = db.query(HuaweiCredential).filter(HuaweiCredential.user_id == u.id).first()
        assert "HPUATEST1234" not in row.access_key_enc
        assert "secret-xyz" not in row.secret_key_enc


def test_user_isolation():
    with SessionLocal() as db:
        a = _make_user(db, "a@example.com")
        b = _make_user(db, "b@example.com")
        credential_store.save_credentials(db, a.id, "AK_AAAA", "SK_AAAA", "la-south-2")
        credential_store.save_credentials(db, b.id, "AK_BBBB", "SK_BBBB", "cn-north-4")
        ca = credential_store.load_credentials(db, a.id)
        cb = credential_store.load_credentials(db, b.id)
        assert ca.access_key == "AK_AAAA" and ca.region == "la-south-2"
        assert cb.access_key == "AK_BBBB" and cb.region == "cn-north-4"


def test_delete_and_status():
    with SessionLocal() as db:
        u = _make_user(db)
        assert credential_store.status(db, u.id)["configured"] is False
        credential_store.save_credentials(db, u.id, "AK", "SK", "la-south-2")
        st = credential_store.status(db, u.id)
        assert st["configured"] is True
        assert st["region"] == "la-south-2"
        assert "*" in st["access_key"]  # mascarada
        assert credential_store.delete_credentials(db, u.id) is True
        assert credential_store.delete_credentials(db, u.id) is False  # ya no existe
        assert credential_store.load_credentials(db, u.id) is None


def test_upsert_by_id_overwrites():
    """Multi-cuenta: save sin credential_id crea una nueva cred; con credential_id updatea."""
    with SessionLocal() as db:
        u = _make_user(db)
        credential_store.save_credentials(db, u.id, "AK1", "SK1", "la-south-2", alias="dev")
        cred_id = credential_store.list_credentials(db, u.id)[0]["id"]
        # Update por id → misma fila, nuevos valores.
        credential_store.save_credentials(db, u.id, "AK2", "SK2", "cn-north-4", credential_id=cred_id)
        assert len(credential_store.list_credentials(db, u.id)) == 1
        loaded = credential_store.load_credentials(db, u.id)
        assert loaded.access_key == "AK2" and loaded.region == "cn-north-4"


def test_multi_credential_list_and_active():
    with SessionLocal() as db:
        u = _make_user(db)
        credential_store.save_credentials(db, u.id, "AK1", "SK1", "la-south-2", alias="dev")
        credential_store.save_credentials(db, u.id, "AK2", "SK2", "cn-north-4", alias="prod", make_active=True)
        creds = credential_store.list_credentials(db, u.id)
        assert len(creds) == 2
        # La segunda quedó activa.
        active = [c for c in creds if c["is_active"]]
        assert len(active) == 1 and active[0]["alias"] == "prod"
        loaded = credential_store.load_credentials(db, u.id)
        assert loaded.access_key == "AK2" and loaded.region == "cn-north-4"


def test_set_active_credential():
    with SessionLocal() as db:
        u = _make_user(db)
        credential_store.save_credentials(db, u.id, "AK1", "SK1", "la-south-2", alias="dev")
        credential_store.save_credentials(db, u.id, "AK2", "SK2", "cn-north-4", alias="prod", make_active=True)
        creds = credential_store.list_credentials(db, u.id)
        dev_id = [c for c in creds if c["alias"] == "dev"][0]["id"]
        assert credential_store.set_active_credential(db, u.id, dev_id) is True
        loaded = credential_store.load_credentials(db, u.id)
        assert loaded.access_key == "AK1"
        # Sólo una activa.
        assert sum(c["is_active"] for c in credential_store.list_credentials(db, u.id)) == 1


def test_load_credential_by_id_respects_ownership():
    with SessionLocal() as db:
        a = _make_user(db, "a@example.com")
        b = _make_user(db, "b@example.com")
        credential_store.save_credentials(db, a.id, "AK_A", "SK_A", "la-south-2", alias="a")
        credential_store.save_credentials(db, b.id, "AK_B", "SK_B", "cn-north-4", alias="b")
        a_creds = credential_store.list_credentials(db, a.id)
        a_id = a_creds[0]["id"]
        # b no puede cargar la cred de a.
        assert credential_store.load_credential_by_id(db, b.id, a_id) is None
        assert credential_store.load_credential_by_id(db, a.id, a_id).access_key == "AK_A"


def test_delete_credential_by_id_promotes_active():
    with SessionLocal() as db:
        u = _make_user(db)
        credential_store.save_credentials(db, u.id, "AK1", "SK1", "la-south-2", alias="dev")
        credential_store.save_credentials(db, u.id, "AK2", "SK2", "cn-north-4", alias="prod", make_active=True)
        creds = credential_store.list_credentials(db, u.id)
        prod_id = [c for c in creds if c["alias"] == "prod"][0]["id"]
        # Borro la activa (prod) → dev queda activa.
        assert credential_store.delete_credential_by_id(db, u.id, prod_id) is True
        loaded = credential_store.load_credentials(db, u.id)
        assert loaded.access_key == "AK1"
        assert len(credential_store.list_credentials(db, u.id)) == 1


def test_status_includes_credentials_list():
    with SessionLocal() as db:
        u = _make_user(db)
        credential_store.save_credentials(db, u.id, "AK1", "SK1", "la-south-2", alias="dev")
        st = credential_store.status(db, u.id)
        assert st["configured"] is True
        assert "credentials" in st and len(st["credentials"]) == 1
