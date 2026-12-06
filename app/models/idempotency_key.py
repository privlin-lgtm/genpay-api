from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database.db import Base


class IdempotencyKey(Base):
    """
    One row per (caller, Idempotency-Key) seen on POST /purchase. A retried
    request with the same key returns the stored response instead of re-running
    the purchase — without this, a client retry after a timed-out request (the
    client can never be sure whether the first attempt actually landed) creates
    a second Authorization + Settlement + real ledger postings for the same
    purchase.

    A key belongs to the client that sent it (client_id is part of the primary
    key), so one client can neither read nor block another's purchase by
    reusing its key. request_hash fingerprints the request body: the same key
    with a different body is refused (422) instead of silently returning the
    first purchase (validation finding 3, 6 Dec 2026).
    """

    __tablename__ = "idempotency_keys"

    client_id: Mapped[str] = mapped_column(String, ForeignKey("api_clients.id"), primary_key=True)
    key: Mapped[str] = mapped_column(String, primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # Null between the claim (before the purchase runs) and the result being
    # stored (after it completes) — see idempotency_key_repository.try_claim.
    response_body: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
