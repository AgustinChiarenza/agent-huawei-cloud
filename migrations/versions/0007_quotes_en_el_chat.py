"""quotes — de qué conversación y de qué respuesta salió cada cotización

Revision ID: 0007_quotes_en_el_chat
Revises: 0006_quotes

Una cotización hecha desde el chat sólo existía en el evento SSE del turno: al
salir y volver a la conversación, el botón de descarga desaparecía y el Excel
quedaba sólo en la vista del cotizador. Con `conversation_id` y `message_id`
la conversación puede volver a mostrar la tarjeta al recargarse.
"""
from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

revision: str = "0007_quotes_en_el_chat"
down_revision: Union[str, Sequence[str], None] = "0006_quotes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "quotes" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("quotes")}
    # batch_alter_table: en Postgres es un ALTER TABLE común; en SQLite (dev)
    # copia y mueve la tabla, porque SQLite no sabe agregar una FK con ALTER.
    with op.batch_alter_table("quotes") as b:
        if "conversation_id" not in cols:
            b.add_column(sa.Column("conversation_id", sa.Integer(), nullable=True))
            b.create_foreign_key("fk_quotes_conversation_id", "conversations",
                                 ["conversation_id"], ["id"])
            b.create_index("ix_quotes_conversation_id", ["conversation_id"])
        if "message_id" not in cols:
            b.add_column(sa.Column("message_id", sa.Integer(), nullable=True))
            b.create_foreign_key("fk_quotes_message_id", "messages", ["message_id"], ["id"])


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "quotes" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("quotes")}
    with op.batch_alter_table("quotes") as b:
        if "message_id" in cols:
            b.drop_constraint("fk_quotes_message_id", type_="foreignkey")
            b.drop_column("message_id")
        if "conversation_id" in cols:
            b.drop_index("ix_quotes_conversation_id")
            b.drop_constraint("fk_quotes_conversation_id", type_="foreignkey")
            b.drop_column("conversation_id")
