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


def test_migrar_desde_la_app_no_apaga_los_loggers(tmp_path, monkeypatch):
    """`fileConfig(alembic.ini)` deshabilita todos los loggers ya creados y baja
    el root a WARN. Al correr `upgrade_head` en el lifespan, los `app.*` ya
    importados quedaban mudos: en prod no se veía ni "región X no responde" ni
    "listers fallados por región", sólo lo que loggeaba un módulo importado
    después. La CLI de alembic sí tiene que seguir aplicando su logging."""
    import logging

    from app import migrate

    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'mig.db'}")
    from sqlalchemy import create_engine

    import app.database as database
    monkeypatch.setattr(database, "engine", create_engine(f"sqlite:///{tmp_path / 'mig.db'}"))

    testigo = logging.getLogger("app.observability_service")
    testigo.disabled = False
    nivel_root = logging.root.level

    assert migrate.upgrade_head()

    assert testigo.disabled is False, "fileConfig apagó un logger de la app"
    assert logging.root.level == nivel_root
