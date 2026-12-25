"""scope idempotency keys to the calling client and the request body

Revision ID: d4e9a7c1f2b8
Revises: c3d8f1a2b6e4
Create Date: 2026-12-06 09:00:00.000000

Validation finding 3 (6 Dec 2026): an Idempotency-Key was one global primary
key, so reusing a key for a different purchase quietly returned the first
purchase. The key now belongs to (client_id, key), and request_hash
fingerprints the body so a mismatch is refused (422).

Existing rows are kept, so a purchase retried across this migration is
replayed, not charged twice. Each is given to the client its stored result
names (created_by_client_id, else internal-admin) with request_hash 'legacy',
which replays for that client whatever the body (as every key did before).
A database from before api_clients has no internal-admin yet, so it is created
here without a usable key (startup sets it) if there are rows to carry.
A row whose client can't be found is dropped; committed rows always have a
result, since the claim and the result commit together.
"""

import json
import uuid
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d4e9a7c1f2b8"
down_revision: str | Sequence[str] | None = "c3d8f1a2b6e4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LEGACY_REQUEST_HASH = "legacy"  # app.services.idempotency_service.LEGACY_REQUEST_HASH
UNSET_KEY_HASH_PREFIX = "unset-"  # app.constants.UNSET_KEY_HASH_PREFIX


def _create_scoped_table() -> None:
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


def _create_global_table() -> None:
    op.create_table(
        "idempotency_keys",
        sa.Column("key", sa.String(), nullable=False),
        sa.Column("response_body", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False),
        sa.PrimaryKeyConstraint("key"),
    )


def upgrade() -> None:
    bind = op.get_bind()
    old_rows = bind.execute(sa.text("SELECT key, response_body, created_at FROM idempotency_keys")).all()
    client_ids = {row[0] for row in bind.execute(sa.text("SELECT id FROM api_clients"))}
    admin_id = bind.execute(sa.text("SELECT id FROM api_clients WHERE name = 'internal-admin'")).scalar()

    if admin_id is None and old_rows:
        admin_id = str(uuid.uuid4())
        clients = sa.table(
            "api_clients", sa.column("id"), sa.column("name"), sa.column("api_key_hash"), sa.column("is_active", sa.Boolean)
        )
        unset = f"{UNSET_KEY_HASH_PREFIX}{admin_id}"
        op.bulk_insert(clients, [{"id": admin_id, "name": "internal-admin", "api_key_hash": unset, "is_active": True}])
        client_ids.add(admin_id)

    op.drop_table("idempotency_keys")
    _create_scoped_table()

    carried = []
    for key, response_body, created_at in old_rows:
        if response_body is None:
            continue
        owner = json.loads(response_body).get("created_by_client_id") or admin_id
        if owner in client_ids:
            carried.append(
                {
                    "client_id": owner,
                    "key": key,
                    "request_hash": LEGACY_REQUEST_HASH,
                    "response_body": response_body,
                    "created_at": created_at,
                }
            )
    if carried:
        table = sa.table(
            "idempotency_keys",
            sa.column("client_id"),
            sa.column("key"),
            sa.column("request_hash"),
            sa.column("response_body"),
            sa.column("created_at"),
        )
        op.bulk_insert(table, carried)


def downgrade() -> None:
    """Back to one global key per row. Where two clients used the same key, the earliest row is kept."""
    bind = op.get_bind()
    rows = bind.execute(
        sa.text("SELECT key, response_body, created_at FROM idempotency_keys ORDER BY created_at")
    ).all()
    op.drop_table("idempotency_keys")
    _create_global_table()
    seen: dict[str, dict] = {}
    for key, response_body, created_at in rows:
        seen.setdefault(key, {"key": key, "response_body": response_body, "created_at": created_at})
    if seen:
        table = sa.table("idempotency_keys", sa.column("key"), sa.column("response_body"), sa.column("created_at"))
        op.bulk_insert(table, list(seen.values()))
