"""conversations.summary — resumen de los turnos que salieron del contexto

Revision ID: 0004_conversation_summary
Revises: 0003_permission_mode

El contexto se armaba con los últimos 50 mensajes y punto: en una sesión larga
se caía lo primero que pidió el usuario. Ahora los turnos viejos se resumen y el
resumen vive acá, para calcularlo una vez y no en cada turno.
"""
from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

revision: str = "0004_conversation_summary"
down_revision: Union[str, Sequence[str], None] = "0003_permission_mode"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "conversations" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("conversations")}
    if "summary" not in cols:
        op.add_column("conversations", sa.Column("summary", sa.Text(), nullable=True))
    if "summary_upto_id" not in cols:
        op.add_column("conversations", sa.Column("summary_upto_id", sa.Integer(), nullable=True))


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "conversations" in insp.get_table_names():
        cols = {c["name"] for c in insp.get_columns("conversations")}
        for col in ("summary_upto_id", "summary"):
            if col in cols:
                op.drop_column("conversations", col)
