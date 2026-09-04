"""multi_credential: HuaweiCredential N:N user (alias + is_active, drop unique user_id)

Revision ID: 0002_multi_credential
Revises: 0001_baseline
Create Date: 2026-09-04 00:01:00
"""
from __future__ import annotations

from typing import Union
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0002_multi_credential"
down_revision: Union[str, Sequence[str], None] = "0001_baseline"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    cols = {c["name"] for c in insp.get_columns("huawei_credentials")}
    if "alias" not in cols:
        op.add_column("huawei_credentials", sa.Column("alias", sa.String(64), nullable=True))
    if "is_active" not in cols:
        # server_default "true" (no "1"): PostgreSQL rechaza DEFAULT 1 para BOOLEAN
        # (DatatypeMismatch). "true" es válido en PG y en SQLite ≥ 3.23.
        op.add_column(
            "huawei_credentials",
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        )

    # Drop unique constraint/index on user_id (N:N). Names vary por dialect.
    for ux in insp.get_unique_constraints("huawei_credentials"):
        if ux.get("column_names") == ["user_id"]:
            try:
                op.drop_constraint(ux["name"], "huawei_credentials", type_="unique")
            except Exception:  # noqa: BLE001
                pass
    for ix in insp.get_indexes("huawei_credentials"):
        if ix.get("column_names") == ["user_id"] and ix.get("unique"):
            try:
                op.drop_index(ix["name"], table_name="huawei_credentials")
            except Exception:  # noqa: BLE001
                pass

    # Data migration: marcar is_active=true en todas las existentes (cada user tenía 1).
    # "true" (no 1): PostgreSQL no admite asignar integer a BOOLEAN.
    op.execute("UPDATE huawei_credentials SET is_active = true WHERE is_active IS NULL")


def downgrade() -> None:
    # Vuelve a 1:1 — deja sólo la cred activa por user y reconstruye unique.
    op.execute(
        "DELETE FROM huawei_credentials WHERE id NOT IN ("
        "  SELECT MIN(id) FROM huawei_credentials WHERE is_active = 1 GROUP BY user_id"
        ")"
    )
    op.create_index(
        "ix_huawei_credentials_user_id",
        "huawei_credentials",
        ["user_id"],
        unique=True,
    )
    op.drop_column("huawei_credentials", "is_active")
    op.drop_column("huawei_credentials", "alias")
