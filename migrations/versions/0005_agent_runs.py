"""agent_runs — corridas del agente que sobreviven al turno

Revision ID: 0005_agent_runs
Revises: 0004_conversation_summary

Un pedido largo no puede dejar el HTTP colgado varios minutos. El run corre en
background y deja acá su estado y sus pasos, que es además la traza que necesita
el panel para poder ver al agente trabajar.
"""
from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

revision: str = "0005_agent_runs"
down_revision: Union[str, Sequence[str], None] = "0004_conversation_summary"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "agent_runs" in insp.get_table_names():
        return
    op.create_table(
        "agent_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("conversation_id", sa.Integer(), sa.ForeignKey("conversations.id"), nullable=True),
        sa.Column("goal", sa.Text(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="running"),
        sa.Column("steps_json", sa.Text(), nullable=True),
        sa.Column("result", sa.Text(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_agent_runs_user_id", "agent_runs", ["user_id"])
    op.create_index("ix_agent_runs_status", "agent_runs", ["status"])


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "agent_runs" in insp.get_table_names():
        op.drop_table("agent_runs")
