from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel

from app.api.deps import DbSession, require_api_key
from app.models.api_client import ApiClient
from app.models.authorization import Authorization
from app.schemas.purchase import PurchaseDetail, PurchaseRequest, PurchaseResult
from app.schemas.refund import RefundResult
from app.services import idempotency_service
from app.services.payment_service import get_authorization, purchase_record, refund_settlement

router = APIRouter(tags=["payments"], dependencies=[Depends(require_api_key)])


@router.post("/purchase", response_model=PurchaseResult)
def purchase(
    db: DbSession,
    data: PurchaseRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    replay_only: bool = Header(default=False, alias="Idempotency-Replay-Only"),
    client: ApiClient = Depends(require_api_key),
) -> PurchaseResult:
    """
    Idempotency-Key is required: without it, a client retry after a timed-out
    request (the client can never be sure whether the first attempt landed)
    creates a second real purchase — a second Authorization, Settlement, and set
    of ledger postings for what the client believes is one purchase.

    A retry with the same body gets the stored result before anything else is
    checked (price, record), so it always gets the original purchase. `Idempotency-Replay-Only: true` asks
    only for that: with no completed purchase under the key it is 404 (409 if
    one is in flight) and nothing is charged. The MCP confirm_purchase tool uses
    it for a token that has expired, so a late retry can still learn about a
    purchase that went through without being able to start a new one.

    A key belongs to the caller that sent it and to the request it was first
    used for: the same key with a different body is 422, not the old purchase.
    See idempotency_service.begin.
    """
    try:
        outcome = idempotency_service.begin(
            db, client.id, idempotency_key, idempotency_service.fingerprint(data), replay_only=replay_only
        )
    except idempotency_service.IdempotencyKeyReused as exc:
        raise HTTPException(
            status_code=422,
            detail="This Idempotency-Key was already used for a different request. Use a new key for a new purchase.",
        ) from exc
    if isinstance(outcome, str):  # the stored result of the original request
        return PurchaseResult.model_validate_json(outcome)
    if outcome is idempotency_service.Outcome.IN_FLIGHT:
        raise HTTPException(status_code=409, detail="A request with this Idempotency-Key is already in progress")
    if outcome is idempotency_service.Outcome.UNUSED:
        raise HTTPException(status_code=404, detail="No completed purchase for this Idempotency-Key")

    try:
        result = purchase_record(
            db,
            research_record_id=data.research_record_id,
            user_id=data.user_id,
            created_by_client_id=client.id,
            expected_price_cents=data.expected_price_cents,
        )
    except ValueError as exc:
        # get_db() rolls back this whole request on the exception, including the
        # claim above — the key isn't burned, so a corrected retry can reuse it.
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    idempotency_service.store_result(db, client.id, idempotency_key, result.model_dump_json())
    return result


@router.get("/purchases/{authorization_id}", response_model=PurchaseDetail)
def get_purchase(authorization_id: str, db: DbSession) -> Authorization:
    authorization = get_authorization(db, authorization_id)
    if not authorization:
        raise HTTPException(status_code=404, detail="Purchase not found")
    return authorization


class RefundRequest(BaseModel):
    reason: str | None = None


@router.post("/purchases/{authorization_id}/refund", response_model=RefundResult)
def refund_purchase(
    db: DbSession,
    authorization_id: str,
    data: RefundRequest | None = None,
    client: ApiClient = Depends(require_api_key),
) -> RefundResult:
    """
    No Idempotency-Key here, unlike POST /purchase: a refund's own state machine
    (settled -> reversed) already makes a retry safe without one — a second call
    finds the settlement no longer `settled` and returns 400 rather than
    double-refunding, so there's no window where retrying silently repeats the
    side effect the way an unprotected POST /purchase would. Two refunds that
    arrive at the same moment are serialised by a row lock and a conditional
    update (see payment_service.refund_settlement): one wins, the other is 400.
    """
    reason = data.reason if data else None
    try:
        return refund_settlement(db, authorization_id, reason=reason, reversed_by_client_id=client.id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
