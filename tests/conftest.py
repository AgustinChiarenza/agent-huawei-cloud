"""Fixtures compartidas para los tests de Huawei IaC Studio."""
import sys
from pathlib import Path

# Hace importable el paquete `app` desde la raíz del repo.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import os

import pytest

# Los tests corren con secretos de juguete a propósito: la validación de arranque
# (app/config_check.py) rechazaría un JWT_SECRET corto o de ejemplo. conftest se
# importa antes que cualquier módulo de test, así que alcanza con setearlo acá.
os.environ.setdefault("HWC_ALLOW_INSECURE_SECRETS", "1")

from app import credentials


@pytest.fixture(autouse=True)
def logged_in():
    """Cada test arranca con una sesión AK/SK válida (la-mock-region)."""
    credentials.set_credentials("HPUATEST1234", "secret-test-key", "la-south-2")
    yield
    credentials.clear()
