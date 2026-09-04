"""Fixtures compartidas para los tests de Huawei IaC Studio."""
import sys
from pathlib import Path

# Hace importable el paquete `app` desde la raíz del repo.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pytest

from app import credentials


@pytest.fixture(autouse=True)
def logged_in():
    """Cada test arranca con una sesión AK/SK válida (la-mock-region)."""
    credentials.set_credentials("HPUATEST1234", "secret-test-key", "la-south-2")
    yield
    credentials.clear()
