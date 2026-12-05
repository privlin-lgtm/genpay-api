"""add processed_webhook_events.response_body

Revision ID: c3d8f1a2b6e4
Revises: b7c1e2d4f9a0
Create Date: 2026-12-05 19:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c3d8f1a2b6e4"
down_revision: str | Sequence[str] | None = "b7c1e2d4f9a0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Store /webhooks/card-auth's response so a replayed event returns it (nullable)."""
    with op.batch_alter_table("processed_webhook_events") as batch_op:
        batch_op.add_column(sa.Column("response_body", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("processed_webhook_events") as batch_op:
        batch_op.drop_column("response_body")
