"""quotes — cotizaciones guardadas

Revision ID: 0006_quotes
Revises: 0005_agent_runs

Una cotización es un snapshot: los precios de Huawei cambian y la que ya se
mandó tiene que seguir diciendo lo que decía. Se guarda el pedido (para poder
reabrir y recotizar) y el resultado (para poder exportar lo cotizado entonces).
"""
from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

revision: str = "0006_quotes"
down_revision: Union[str, Sequence[str], None] = "0005_agent_runs"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "quotes" in insp.get_table_names():
        return
    op.create_table(
        "quotes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("region", sa.String(64), nullable=False),
        sa.Column("billing_mode", sa.String(16), nullable=False, server_default="on_demand"),
        sa.Column("period_type", sa.Integer(), nullable=True),
        sa.Column("period_num", sa.Integer(), nullable=True),
        sa.Column("request_json", sa.Text(), nullable=False),
        sa.Column("lines_json", sa.Text(), nullable=False),
        sa.Column("totals_json", sa.Text(), nullable=False),
        sa.Column("currency", sa.String(16), nullable=True),
        sa.Column("source", sa.String(16), nullable=False, server_default="bss"),
        sa.Column("created_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_quotes_user_id", "quotes", ["user_id"])
    op.create_index("ix_quotes_created_at", "quotes", ["created_at"])


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "quotes" in insp.get_table_names():
        op.drop_table("quotes")
