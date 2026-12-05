from sqlalchemy.orm import Session

from app.constants import CARD_AUTH_EVENT_KEY_PREFIX, PROCESSOR_WEBHOOK_CLIENT_NAME
from app.models.user import UserRole
from app.repositories import api_client_repository, research_record_repository, user_repository
from app.schemas.purchase import PurchaseResult
from app.schemas.webhook import CardAuthorizationEvent
from app.services.payment_service import purchase_record


def card_auth_event_key(event_id: str) -> str:
    """
    The processed_webhook_events key for a card-auth event. Prefixed so a
    card-auth event_id can't collide with a /processor-events one in the shared
    table; ProcessorEventEnvelope refuses ids carrying the prefix.
    """
    return f"{CARD_AUTH_EVENT_KEY_PREFIX}{event_id}"


def handle_card_authorization(db: Session, event: CardAuthorizationEvent) -> PurchaseResult:
    """Simulate a downstream card processor notifying us that a charge cleared."""
    if event.event_type != "card_authorization":
        raise ValueError(f"Unsupported event_type: {event.event_type}")

    record = research_record_repository.get_by_reference(db, event.record_id)
    if record is None:
        raise ValueError(f"Unknown record_id: {event.record_id}")

    user_id = event.user_id
    if user_id is None:
        researchers = [u for u in user_repository.list_all(db) if u.role == UserRole.researcher]
        if not researchers:
            raise ValueError("No researcher account available to settle against")
        user_id = researchers[0].id

    processor_client = api_client_repository.get_by_name(db, PROCESSOR_WEBHOOK_CLIENT_NAME)
    # No amount from the event: purchase_record charges the record's price.
    return purchase_record(
        db,
        research_record_id=record.id,
        user_id=user_id,
        created_by_client_id=processor_client.id if processor_client else None,
    )
