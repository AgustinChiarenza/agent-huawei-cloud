"""Runner de migraciones Alembic desde código (lifespan / CLI).

`upgrade_head()` ejecuta `alembic upgrade head` contra la DB de `DATABASE_URL`.
Equivalente a correr `alembic upgrade head` en shell, pero sin subprocess.
Usado por el lifespan cuando `HWC_AUTO_MIGRATE=1` (prod). En dev se sigue usando
`Base.metadata.create_all` (ver main.lifespan).
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

_ALEMBIC_INI = Path(__file__).resolve().parent.parent / "alembic.ini"


def upgrade_head() -> str:
    """Corre `alembic upgrade head`. Devuelve el target revision. Lanza si falla."""
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(_ALEMBIC_INI))
    # env.py lee DATABASE_URL del env; no hace falta setear sqlalchemy.url acá.
    # Y NO tiene que aplicar el logging de alembic.ini: `fileConfig` deshabilita
    # todos los loggers ya creados (los `app.*` importados antes del lifespan)
    # y baja el root a WARN. En prod eso dejaba a la app casi muda: sólo se
    # veían los loggers creados después, y sin request_id.
    cfg.attributes["en_la_app"] = True
    command.upgrade(cfg, "head")
    from alembic.runtime.migration import MigrationContext

    from app.database import engine
    with engine.connect() as conn:
        mc = MigrationContext.configure(conn)
        return mc.get_current_revision() or ""


def is_enabled() -> bool:
    return os.getenv("HWC_AUTO_MIGRATE", "0") == "1"
