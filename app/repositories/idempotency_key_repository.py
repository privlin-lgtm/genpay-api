from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.idempotency_key import IdempotencyKey


def get(db: Session, key: str) -> str | None:
    """
    Returns the stored response for a completed request under this key, or None
    if either no request has used this key yet, or one is still in flight (its
    claim row exists but response_body hasn't been filled in). Both of those
    cases are handled correctly by the caller: falling through to try_claim(),
    which only succeeds for the genuinely-unclaimed case.
    """
    record = db.get(IdempotencyKey, key)
    return record.response_body if record else None


def exists(db: Session, key: str) -> bool:
    return db.get(IdempotencyKey, key) is not None


def try_claim(db: Session, key: str) -> bool:
    """
    Atomically claim `key` before the request is processed (not after — claiming
    after processing leaves a window where two concurrent requests under the
    same key both pass a pre-check and both execute the real side effects, which
    is exactly what an idempotency key exists to prevent).

    The insert runs inside db.begin_nested() (a SAVEPOINT), so losing the claim
    rolls back only this insert, not whatever the request already wrote. The
    claim itself still commits or rolls back with the rest of the request via
    get_db(), so a failed attempt doesn't burn the key. (This needs the pysqlite
    BEGIN fix in app/database/db.py on SQLite; see incident 3.)
    """
    try:
        with db.begin_nested():
            db.add(IdempotencyKey(key=key, response_body=None))
        return True
    except IntegrityError:
        return False


def store_result(db: Session, key: str, response_body: str) -> None:
    record = db.get(IdempotencyKey, key)
    if record is None:
        raise ValueError(f"No claim exists for idempotency key: {key}")
    record.response_body = response_body
    db.flush()
