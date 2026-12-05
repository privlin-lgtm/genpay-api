from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.processed_webhook_event import ProcessedWebhookEvent


def try_claim(db: Session, event_id: str, event_type: str) -> bool:
    """
    Atomically claim an event_id for processing. Returns True if this call won
    the claim, False if another delivery (concurrent, or a prior one already
    committed) already holds it.

    Attempts the insert directly rather than a separate has_processed() SELECT
    followed by an insert: a pre-check has a race window between the two calls
    that two concurrent deliveries of the same event_id could both pass before
    either commits. Making the insert itself the synchronization point closes
    that window — the database's own unique constraint is authoritative.

    The insert runs inside db.begin_nested() (a SAVEPOINT): a collision rolls
    back only this insert and leaves the session usable, without discarding
    anything else the request already wrote. (Incident 3 removed the SAVEPOINT
    and fell back to a full db.rollback(), safe only as the first write; the
    real cause was pysqlite never sending BEGIN before a SAVEPOINT, now fixed
    in app/database/db.py, so the SAVEPOINT is back.)

    The rest of the request's writes still commit or roll back together via
    get_db(): if the handler fails after a successful claim here, that failure's
    rollback undoes this insert too, so the event_id isn't burned.
    """
    try:
        with db.begin_nested():
            db.add(ProcessedWebhookEvent(event_id=event_id, event_type=event_type))
        return True
    except IntegrityError:
        return False


def get_response(db: Session, event_id: str) -> str | None:
    """The stored response for a completed event, or None (unknown, or still in flight)."""
    row = db.get(ProcessedWebhookEvent, event_id)
    return row.response_body if row else None


def store_response(db: Session, event_id: str, response_body: str) -> None:
    row = db.get(ProcessedWebhookEvent, event_id)
    if row is None:
        raise ValueError(f"No claim exists for webhook event: {event_id}")
    row.response_body = response_body
    db.flush()
