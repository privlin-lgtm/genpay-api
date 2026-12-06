"""scope idempotency keys to the calling client and the request body

Revision ID: d4e9a7c1f2b8
Revises: c3d8f1a2b6e4
Create Date: 2026-12-06 09:00:00.000000

Validation finding 3 (6 Dec 2026): an Idempotency-Key was one global primary
key, so reusing a key for a different purchase quietly returned the first
purchase, and any client could read another's result by its key. The key now
belongs to (client_id, key), and request_hash fingerprints the body so a
mismatch is refused (422).

Existing rows are discarded, not migrated: they record neither the client nor
the request, so no caller could ever match them again. The table only holds
the retry window for POST /purchase. A client retrying a purchase across this
migration would start a new purchase, so apply it with no purchases in flight.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d4e9a7c1f2b8"
down_revision: str | Sequence[str] | None = "c3d8f1a2b6e4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_table("idempotency_keys")
    op.create_table(
        "idempotency_keys",
        sa.Column("client_id", sa.String(), nullable=False),
        sa.Column("key", sa.String(), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("response_body", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False),
        sa.ForeignKeyConstraint(["client_id"], ["api_clients.id"]),
        sa.PrimaryKeyConstraint("client_id", "key"),
    )


def downgrade() -> None:
    op.drop_table("idempotency_keys")
    op.create_table(
        "idempotency_keys",
        sa.Column("key", sa.String(), nullable=False),
        sa.Column("response_body", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False),
        sa.PrimaryKeyConstraint("key"),
    )
