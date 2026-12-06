import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.api.deps import get_db
from app.config import settings
from app.schemas.purchase import PurchaseResult
from app.schemas.webhook import CardAuthorizationEvent, ProcessorEventEnvelope
from app.security.webhook_signature import verify_webhook_signature
from app.services import processor_event_service
from app.services.settlement_service import card_auth_event_key, handle_card_authorization

logger = logging.getLogger("genpay.webhooks")

router = APIRouter(prefix="/webhooks", tags=["webhooks"])

require_valid_signature = verify_webhook_signature(settings.webhook_signing_secret)


@router.post("/card-auth", response_model=PurchaseResult)
def card_authorization(
    db: Session = Depends(get_db, scope="function"),
    raw_body: bytes = Depends(require_valid_signature),
) -> PurchaseResult:
    """
    Legacy synchronous demo path — authorizes and settles a purchase in one call.

    Requires the same X-GenPay-Signature as /processor-events: an unsigned,
    tampered or stale request is a 401 before anything is read or written. The
    amount charged is the record's stored price; a body carrying `amount` is a
    422 (see CardAuthorizationEvent).

    Idempotent per event_id, with the same claim-before-handler pattern as
    /processor-events: a duplicate delivery (a retry, or a signed request
    replayed inside the 5-minute window) gets the original response and charges
    nothing; one that arrives while the first is still in flight gets 409. The
    claim lives in the request's transaction, so a failed attempt (400) doesn't
    burn the event_id.
    """
    try:
        event = CardAuthorizationEvent.model_validate_json(raw_body)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    key = card_auth_event_key(event.event_id)
    # Claim first: almost every delivery is new, so a read before the claim
    # would be wasted. Only a lost claim looks for the stored response.
    if not processor_event_service.claim_event(db, key, event.event_type):
        cached = processor_event_service.get_stored_response(db, key)
        if cached is None:
            raise HTTPException(
                status_code=409, detail=f"Event {event.event_id} is already being processed; retry shortly"
            )
        logger.info("webhook.card_auth.replayed", extra={"event_id": event.event_id})
        return PurchaseResult.model_validate_json(cached)

    try:
        result = handle_card_authorization(db, event)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    processor_event_service.store_response(db, key, result.model_dump_json())
    return result


@router.post("/processor-events")
def processor_events(
    db: Session = Depends(get_db, scope="function"),
    raw_body: bytes = Depends(require_valid_signature),
) -> dict:
    """
    Receives the simulated issuer processor's event stream:
    authorization.created, authorization.approved, authorization.declined,
    settlement.completed. Requires a valid X-GenPay-Signature header (see
    app/security/webhook_signature.py) and is idempotent per event_id.
    """
    try:
        envelope = ProcessorEventEnvelope.model_validate_json(raw_body)
    except ValidationError as exc:
        logger.warning("webhook.malformed_payload", extra={"error": str(exc)})
        raise HTTPException(
            status_code=400,
            detail={"error": {"code": "malformed_payload", "message": "Could not parse webhook payload"}},
        ) from exc

    logger.info(
        "webhook.received", extra={"event_id": envelope.event_id, "event_type": envelope.event_type}
    )

    if not processor_event_service.claim_event(db, envelope.event_id, envelope.event_type):
        logger.info("webhook.duplicate_ignored", extra={"event_id": envelope.event_id})
        return {"status": "ignored", "reason": "already_processed", "event_id": envelope.event_id}

    try:
        result = processor_event_service.handle_event(db, envelope)
    except ValueError as exc:
        logger.error(
            "webhook.processing_failed",
            extra={"event_id": envelope.event_id, "event_type": envelope.event_type, "error": str(exc)},
        )
        # get_db() rolls back the whole request on this exception, including the
        # claim row above — the event_id is not burned, a corrected retry can
        # still succeed.
        raise HTTPException(
            status_code=400,
            detail={"error": {"code": "event_processing_failed", "message": str(exc)}},
        ) from exc

    logger.info(
        "webhook.processed", extra={"event_id": envelope.event_id, "event_type": envelope.event_type}
    )
    return {"status": "processed", "event_id": envelope.event_id, "result": result}
