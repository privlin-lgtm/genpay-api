"""
Idempotency-Key handling for POST /purchase.

The claim semantics (claim *before* processing; the claim lives in the
request's transaction, so a failed attempt rolls it back and the key isn't
burned) are documented in idempotency_key_repository.

A key is scoped to the client that sent it and bound to a fingerprint of the
request it was first used for (validation finding 3, 6 Dec 2026).
"""

import enum
import hashlib

from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.models.idempotency_key import IdempotencyKey
from app.repositories import idempotency_key_repository


class IdempotencyKeyReused(Exception):
    """This caller already used the key for a request with a different body (the API answers 422)."""


class Outcome(enum.Enum):
    CLAIMED = "claimed"  # the key is ours: run the purchase, then store_result
    IN_FLIGHT = "in_flight"  # another request holds the key and hasn't finished
    UNUSED = "unused"  # replay_only, and nothing was ever done under the key


def fingerprint(request: BaseModel) -> str:
    """SHA-256 of the validated request, so formatting and key order don't matter."""
    return hashlib.sha256(request.model_dump_json().encode()).hexdigest()


def begin(
    db: Session, client_id: str, key: str, request_hash: str, *, replay_only: bool = False
) -> Outcome | str:
    """
    Everything POST /purchase does with the key before it may charge. Returns
    the stored response body of a completed request under the key, or an
    Outcome: CLAIMED (go ahead), IN_FLIGHT or UNUSED. replay_only never claims.
    Raises IdempotencyKeyReused when the key was used for a different request.
    """
    row = idempotency_key_repository.get(db, client_id, key)
    if row is None:
        if replay_only:
            return Outcome.UNUSED
        if idempotency_key_repository.try_claim(db, client_id, key, request_hash):
            return Outcome.CLAIMED
        # Lost the claim. On Postgres the insert waited for the winner to commit,
        # so its row (and maybe its result) is visible now.
        row = idempotency_key_repository.get(db, client_id, key)
        if row is None:  # the winner rolled back after we lost; it's free to retry
            return Outcome.IN_FLIGHT
    return _existing(row, request_hash)


def _existing(row: IdempotencyKey, request_hash: str) -> Outcome | str:
    if row.request_hash != request_hash:
        raise IdempotencyKeyReused(row.key)
    if row.response_body is None:
        return Outcome.IN_FLIGHT
    return row.response_body


def store_result(db: Session, client_id: str, key: str, response_body: str) -> None:
    idempotency_key_repository.store_result(db, client_id, key, response_body)
