from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.models.authorization import AuthorizationStatus
from app.models.settlement import SettlementStatus
from app.schemas.transaction import TransactionRead


class PurchaseRequest(BaseModel):
    research_record_id: str
    user_id: str
    # Optional guard, not an amount: the charge is always the record's price.
    # When set and the price differs, the purchase is refused (400).
    expected_price_cents: int | None = Field(default=None, ge=0)


class PurchaseQuote(BaseModel):
    """GET /records/{id}/quote: the price and the split settlement would post. Nothing is written."""

    record_id: str
    record_reference: str
    title: str
    price_cents: int
    archive_cents: int
    transcriptionist_cents: int
    platform_cents: int


class PurchaseResult(BaseModel):
    authorization_id: str
    settlement_id: str
    authorization_status: AuthorizationStatus
    settlement_status: SettlementStatus
    record_id: str
    total_cents: int
    archive_cents: int
    transcriptionist_cents: int
    platform_cents: int
    created_by_client_id: str | None = None
    transactions: list[TransactionRead]


class PurchaseDetail(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    research_record_id: str
    user_id: str
    amount_cents: int
    external_reference: str
    status: AuthorizationStatus
    created_by_client_id: str | None
    created_at: datetime
