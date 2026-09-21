"""Alembic env para Huawei IaC Studio.

Resuelve la URL de DB desde `DATABASE_URL` (env) — el mismo que usa la app.
Importa `Base.metadata` de `app.models` como target de autogenerate.

Soporta:
- dev: sqlite:///./agent_huawei_cloud.db
- prod: postgresql://... (docker-compose.prod.yml)
"""
from __future__ import annotations

import os
import sys
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import engine_from_config, pool

# Hace importable el paquete `app` desde la raíz del repo.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.database import Base  # noqa: E402
import app.models  # noqa: E402,F401  # registra todos los modelos en Base.metadata

config = context.config

# El logging de alembic.ini es para la CLI. Corriendo dentro de la app
# (`app.migrate.upgrade_head`) el logging ya lo configuró main.py, y pisarlo
# deshabilita los loggers existentes.
if config.config_file_name is not None and not config.attributes.get("en_la_app"):
    fileConfig(config.config_file_name)

# Override la URL de sqlalchemy con DATABASE_URL del env (app + alembic misma fuente).
db_url = os.getenv("DATABASE_URL", "sqlite:///./agent_huawei_cloud.db")
config.set_main_option("sqlalchemy.url", db_url)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            render_as_batch=db_url.startswith("sqlite"),  # ALTER table batch para sqlite
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
