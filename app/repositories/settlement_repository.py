from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.models.settlement import Settlement, SettlementStatus


def create(db: Session, authorization_id: str, settled_amount_cents: int) -> Settlement:
    settlement = Settlement(
        authorization_id=authorization_id,
        settled_amount_cents=settled_amount_cents,
        status=SettlementStatus.settled,
    )
    db.add(settlement)
    db.flush()
    db.refresh(settlement)
    return settlement


def get(db: Session, settlement_id: str) -> Settlement | None:
    return db.get(Settlement, settlement_id)


def get_by_authorization(db: Session, authorization_id: str) -> Settlement | None:
    return db.scalar(select(Settlement).where(Settlement.authorization_id == authorization_id))


def get_by_authorization_for_update(db: Session, authorization_id: str) -> Settlement | None:
    """
    Same as get_by_authorization, but locks the row (SELECT ... FOR UPDATE) until
    the transaction ends, so a concurrent refund of the same settlement waits
    here instead of reading `settled` too. populate_existing makes the read
    replace any stale copy already in the identity map. SQLite ignores FOR
    UPDATE; its single writer can't interleave two refunds anyway.
    """
    return db.scalar(
        select(Settlement)
        .where(Settlement.authorization_id == authorization_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def mark_reversed(db: Session, settlement: Settlement, reversed_by_client_id: str | None = None) -> Settlement:
    """
    Moves settled -> reversed with one conditional UPDATE ... WHERE status =
    'settled'. If no row matched, another writer reversed it after the caller
    read it (the caller's in-memory status is stale), so this raises rather than
    let a second reversal be posted. The database decides, not the read before.
    """
    result = db.execute(
        update(Settlement)
        .where(Settlement.id == settlement.id, Settlement.status == SettlementStatus.settled)
        .values(status=SettlementStatus.reversed, reversed_by_client_id=reversed_by_client_id)
        .execution_options(synchronize_session=False)
    )
    if getattr(result, "rowcount", 0) != 1:
        raise ValueError(f"Settlement {settlement.id} is no longer settled; it was already refunded")
    db.refresh(settlement)  # the bulk UPDATE bypassed the ORM, so the identity map is stale
    return settlement
