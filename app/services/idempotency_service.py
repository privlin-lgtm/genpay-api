"""
Idempotency-Key handling for POST /purchase.

The claim semantics (claim *before* processing; the claim lives in the
request's transaction, so a failed attempt rolls it back and the key isn't
burned) are documented in idempotency_key_repository.

A key is scoped to the client that sent it, and bound to a fingerprint of the
request body taken when it was first claimed. Reusing a key for a different
request raises IdempotencyKeyReused (the API answers 422), as the usual
practice for idempotency keys expects, instead of quietly returning the first
request's result (validation finding 3, 6 Dec 2026).
"""

import hashlib

from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.repositories import idempotency_key_repository


class IdempotencyKeyReused(Exception):
    """This caller already used the key for a request with a different body."""


def fingerprint(request: BaseModel) -> str:
    """SHA-256 of the validated request, so formatting and key order don't matter."""
    return hashlib.sha256(request.model_dump_json().encode()).hexdigest()


def get_cached_result(db: Session, client_id: str, key: str, request_hash: str) -> str | None:
    """
    The stored response for this caller's completed request under `key`, or
    None if the key is unused or its request is still in flight. Raises
    IdempotencyKeyReused if the key was claimed for a different request.
    """
    record = idempotency_key_repository.get(db, client_id, key)
    if record is None:
        return None
    if record.request_hash != request_hash:
        raise IdempotencyKeyReused(key)
    return record.response_body


def is_claimed(db: Session, client_id: str, key: str) -> bool:
    """True once this caller has claimed `key`, finished or not."""
    return idempotency_key_repository.get(db, client_id, key) is not None


def try_claim(db: Session, client_id: str, key: str, request_hash: str) -> bool:
    return idempotency_key_repository.try_claim(db, client_id, key, request_hash)


def store_result(db: Session, client_id: str, key: str, response_body: str) -> None:
    idempotency_key_repository.store_result(db, client_id, key, response_body)
