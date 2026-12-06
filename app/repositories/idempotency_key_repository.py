from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.idempotency_key import IdempotencyKey


def get(db: Session, client_id: str, key: str) -> IdempotencyKey | None:
    """
    The row for this caller's key, or None if this caller hasn't used it. A row
    whose response_body is still None is a claim whose request is in flight.
    """
    return db.get(IdempotencyKey, (client_id, key))


def try_claim(db: Session, client_id: str, key: str, request_hash: str) -> bool:
    """
    Atomically claim `key` for `client_id` before the request is processed (not
    after — claiming after processing leaves a window where two concurrent
    requests under the same key both pass a pre-check and both execute the real
    side effects, which is exactly what an idempotency key exists to prevent).

    The insert runs inside db.begin_nested() (a SAVEPOINT), so losing the claim
    rolls back only this insert, not whatever the request already wrote. The
    claim itself still commits or rolls back with the rest of the request via
    get_db(), so a failed attempt doesn't burn the key. (This needs the pysqlite
    BEGIN fix in app/database/db.py on SQLite; see incident 3.)
    """
    try:
        with db.begin_nested():
            db.add(IdempotencyKey(client_id=client_id, key=key, request_hash=request_hash, response_body=None))
        return True
    except IntegrityError:
        return False


def store_result(db: Session, client_id: str, key: str, response_body: str) -> None:
    record = db.get(IdempotencyKey, (client_id, key))
    if record is None:
        raise ValueError(f"No claim exists for idempotency key: {key}")
    record.response_body = response_body
    db.flush()
