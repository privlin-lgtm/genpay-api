"""add settlements.reversed_by_client_id

Revision ID: b7c1e2d4f9a0
Revises: 99434b40d6e5
Create Date: 2026-12-05 18:40:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b7c1e2d4f9a0"
down_revision: str | Sequence[str] | None = "99434b40d6e5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Record which ApiClient refunded a settlement (nullable: older refunds have no actor)."""
    # batch_alter_table for SQLite, which can't ADD CONSTRAINT in place; plain
    # ALTERs on Postgres. Same pattern as 99434b40d6e5.
    with op.batch_alter_table("settlements") as batch_op:
        batch_op.add_column(sa.Column("reversed_by_client_id", sa.String(), nullable=True))
        batch_op.create_index(
            op.f("ix_settlements_reversed_by_client_id"), ["reversed_by_client_id"], unique=False
        )
        batch_op.create_foreign_key(
            "fk_settlements_reversed_by_client_id_api_clients",
            "api_clients",
            ["reversed_by_client_id"],
            ["id"],
        )


def downgrade() -> None:
    with op.batch_alter_table("settlements") as batch_op:
        batch_op.drop_constraint("fk_settlements_reversed_by_client_id_api_clients", type_="foreignkey")
        batch_op.drop_index(op.f("ix_settlements_reversed_by_client_id"))
        batch_op.drop_column("reversed_by_client_id")
