"""Tests de tf_backend: config del backend OBS + generación de HCL + bucket ensure."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")

import pytest

from app import tf_backend


def test_is_enabled_false_by_default(monkeypatch):
    monkeypatch.setattr(tf_backend, "TF_STATE_BUCKET", "")
    assert tf_backend.is_enabled() is False


def test_is_enabled_true_when_bucket_set(monkeypatch):
    monkeypatch.setattr(tf_backend, "TF_STATE_BUCKET", "my-state-bucket")
    assert tf_backend.is_enabled() is True


def test_endpoint_for_region():
    assert tf_backend.endpoint_for("la-south-2") == "obs.la-south-2.myhuaweicloud.com"
    assert tf_backend.endpoint_for("cn-north-4") == "obs.cn-north-4.myhuaweicloud.com"


def test_endpoint_explicit_override(monkeypatch):
    monkeypatch.setattr(tf_backend, "TF_STATE_ENDPOINT", "obs.custom.example.com")
    assert tf_backend.endpoint_for("la-south-2") == "obs.custom.example.com"


def test_state_key_uses_prefix(monkeypatch):
    monkeypatch.setattr(tf_backend, "TF_STATE_PREFIX", "iac")
    assert tf_backend.state_key(123) == "iac/123.tfstate"
    monkeypatch.setattr(tf_backend, "TF_STATE_PREFIX", "prod/tf")
    assert tf_backend.state_key(7) == "prod/tf/7.tfstate"


def test_backend_block_has_fields_no_secrets(monkeypatch):
    monkeypatch.setattr(tf_backend, "TF_STATE_BUCKET", "bkt")
    monkeypatch.setattr(tf_backend, "TF_STATE_REGION", "la-south-2")
    monkeypatch.setattr(tf_backend, "TF_STATE_PREFIX", "iac")
    monkeypatch.setattr(tf_backend, "TF_STATE_ENDPOINT", "")
    block = tf_backend.backend_block(42)
    assert 'backend "obs"' in block
    assert 'bucket   = "bkt"' in block
    assert 'key      = "iac/42.tfstate"' in block
    assert 'region   = "la-south-2"' in block
    assert 'endpoint = "obs.la-south-2.myhuaweicloud.com"' in block
    # CRÍTICO: nunca inline AK/SK en el backend block.
    assert "access_key" not in block
    assert "secret_key" not in block
    assert "AWS_ACCESS_KEY_ID" not in block


def test_ensure_state_bucket_disabled(monkeypatch):
    monkeypatch.setattr(tf_backend, "TF_STATE_BUCKET", "")
    res = tf_backend.ensure_state_bucket()
    assert res["ok"] is False
    assert "TF_STATE_BUCKET" in res["error"]


def test_ensure_state_bucket_no_sdk(monkeypatch):
    """Si huaweicloudsdkobs no se puede importar, degrada graceful."""
    monkeypatch.setattr(tf_backend, "TF_STATE_BUCKET", "bkt")
    # Forzar fallo del import simulando que el módulo no existe.
    import builtins
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name.startswith("huaweicloudsdkobs"):
            raise ImportError("no instalado")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    res = tf_backend.ensure_state_bucket()
    assert res["ok"] is False
    assert "huaweicloudsdkobs" in res["error"] or "instalado" in res["error"]
