"""Validación de secretos al arrancar.

El caso que importa: `cp .env.example .env` + deploy dejaba el server firmando
JWT con una clave publicada en el repo, y la única validación que había
("JWT_SECRET no vacío") la dejaba pasar.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pytest

from app import config_check

_JWT_OK = "3QpVn3rTq2wZ8sK5xL9mR4tY7uI0oP1aS2dF3gH4jK5l"
_FERNET_OK = "Y2ktZmFrZS1tYXN0ZXIta2V5LW5vdC1mb3ItcHJvZCE="


def _entorno(monkeypatch, jwt: str, fernet: str):
    monkeypatch.setenv("JWT_SECRET", jwt)
    monkeypatch.setenv("HWC_CRED_MASTER_KEY", fernet)


def test_config_valida_no_tiene_problemas(monkeypatch):
    _entorno(monkeypatch, _JWT_OK, _FERNET_OK)
    assert config_check.revisar_secretos() == []


def test_rechaza_el_jwt_secret_de_ejemplo(monkeypatch):
    """El valor exacto que traía .env.example."""
    _entorno(monkeypatch, "cambiar-en-produccion-usar-secrets-token-urlsafe-48", _FERNET_OK)
    problemas = config_check.revisar_secretos()
    assert len(problemas) == 1
    assert "publicado en el repo" in problemas[0]


def test_rechaza_jwt_secret_corto(monkeypatch):
    _entorno(monkeypatch, "corto", _FERNET_OK)
    assert "mínimo" in config_check.revisar_secretos()[0]


def test_rechaza_jwt_secret_vacio(monkeypatch):
    _entorno(monkeypatch, "", _FERNET_OK)
    assert "vacío" in config_check.revisar_secretos()[0]


def test_rechaza_master_key_de_ejemplo(monkeypatch):
    _entorno(monkeypatch, _JWT_OK, "cambiar-en-produccion-fernet-key")
    problemas = config_check.revisar_secretos()
    assert len(problemas) == 1
    assert "clave pública" in problemas[0]


def test_rechaza_master_key_que_no_es_fernet(monkeypatch):
    """La clave del CI decodificaba a 40 bytes: Fernet necesita 32 exactos."""
    _entorno(monkeypatch, _JWT_OK, "ZmFrZS1tYXN0ZXIta2V5LWNpLW5vdC1mb3ItcHJvZC0zMi1ieXRlcw==")
    assert "no es una clave Fernet válida" in config_check.revisar_secretos()[0]


def test_junta_todos_los_problemas(monkeypatch):
    _entorno(monkeypatch, "", "")
    assert len(config_check.revisar_secretos()) == 2


def test_arranque_corta_con_config_insegura(monkeypatch):
    _entorno(monkeypatch, "cambiar-en-produccion-usar-secrets-token-urlsafe-48", _FERNET_OK)
    monkeypatch.setattr(config_check, "ALLOW_INSECURE", False)
    with pytest.raises(config_check.InsecureConfig) as exc:
        config_check.validar_al_arrancar()
    assert "No se puede arrancar" in str(exc.value)


def test_el_escape_hatch_deja_arrancar(monkeypatch, caplog):
    _entorno(monkeypatch, "", "")
    monkeypatch.setattr(config_check, "ALLOW_INSECURE", True)
    config_check.validar_al_arrancar()  # no lanza
    assert "Configuración insegura" in caplog.text
