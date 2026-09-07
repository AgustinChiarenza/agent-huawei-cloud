"""Las migraciones tienen que correr contra una base limpia.

`0001_baseline` declaraba los defaults booleanos como 1/0. PostgreSQL los rechaza
(DatatypeMismatch: "column is_active is of type boolean but default expression is
of type integer"), así que la migración moría y la app NUNCA podía arrancar contra
una base Postgres nueva. Con una base ya existente no se notaba: el baseline no
vuelve a correr. Ya había pasado en 0002 y se arregló ahí sólo.
"""
import re
from pathlib import Path

import pytest

VERSIONS = Path(__file__).resolve().parent.parent / "migrations" / "versions"


def _archivos():
    return sorted(VERSIONS.glob("*.py"))


def test_hay_migraciones():
    assert _archivos(), "no se encontraron migraciones"


@pytest.mark.parametrize("path", _archivos(), ids=lambda p: p.name)
def test_sin_defaults_enteros_en_columnas_boolean(path):
    """Busca `sa.Boolean()` con server_default numérico en la misma llamada."""
    texto = path.read_text()
    ofensores = re.findall(
        r"sa\.Boolean\(\)[^)]*server_default=sa\.text\(\s*[\"'](\d+)[\"']\s*\)", texto
    )
    assert not ofensores, (
        f"{path.name}: default entero {ofensores} en una columna BOOLEAN. "
        "PostgreSQL lo rechaza — usar sa.text('true') / sa.text('false')."
    )
