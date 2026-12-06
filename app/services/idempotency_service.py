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

# request_hash of rows carried over by migration d4e9a7c1f2b8, stored before
# requests were fingerprinted. Such a row replays for its client whatever the
# body, as every key did before, so a retry across the deploy isn't charged twice.
LEGACY_REQUEST_HASH = "legacy"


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
    if row is None and replay_only:
        return Outcome.UNUSED
    # Two attempts: if the request that beat us to the key then rolled back, the
    # key is free again, so claim it rather than answer "in progress".
    for _ in range(2):
        if row is not None:
            return _existing(row, request_hash)
        if idempotency_key_repository.try_claim(db, client_id, key, request_hash):
            return Outcome.CLAIMED
        # Lost the claim. On Postgres the insert waited for the winner to commit,
        # so its row (and maybe its result) is visible now.
        row = idempotency_key_repository.get(db, client_id, key)
    return _existing(row, request_hash) if row is not None else Outcome.IN_FLIGHT


def _existing(row: IdempotencyKey, request_hash: str) -> Outcome | str:
    if row.request_hash not in (request_hash, LEGACY_REQUEST_HASH):
        raise IdempotencyKeyReused(row.key)
    if row.response_body is None:
        return Outcome.IN_FLIGHT
    return row.response_body


def store_result(db: Session, client_id: str, key: str, response_body: str) -> None:
    idempotency_key_repository.store_result(db, client_id, key, response_body)
