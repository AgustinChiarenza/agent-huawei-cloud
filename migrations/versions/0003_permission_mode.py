"""conversations.permission_mode — modo de permisos del agente por conversación

Revision ID: 0003_permission_mode
Revises: 0002_multi_credential

El arnés de permisos necesita saber, por conversación, cuánto se le permite al
agente. "plan" como default preserva el comportamiento que ya tenía la app: el
pipeline planifica solo y el apply lo pide el usuario.

Nota para quien agregue la próxima: los defaults booleanos van como true/false,
nunca 1/0 — PostgreSQL rechaza `BOOLEAN DEFAULT 1` (ver tests/test_migrations.py).
"""
from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

revision: str = "0003_permission_mode"
down_revision: Union[str, Sequence[str], None] = "0002_multi_credential"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "conversations" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("conversations")}
    if "permission_mode" not in cols:
        op.add_column(
            "conversations",
            sa.Column("permission_mode", sa.String(16), nullable=False,
                      server_default="plan"),
        )


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "conversations" in insp.get_table_names():
        cols = {c["name"] for c in insp.get_columns("conversations")}
        if "permission_mode" in cols:
            op.drop_column("conversations", "permission_mode")
