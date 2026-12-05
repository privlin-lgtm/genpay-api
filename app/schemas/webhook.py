from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class CardAuthorizationEvent(BaseModel):
    """
    Payload for the legacy synchronous /webhooks/card-auth demo endpoint.

    There is no amount: the charge is always the stored record's price_cents,
    never a number the caller sends. extra="forbid" makes a body that still
    carries `amount` a 422, so a caller learns the field is gone instead of
    believing it was honoured.
    """

    model_config = ConfigDict(extra="forbid")

    # The processor's unique id for this delivery. Claimed before the purchase
    # runs, so a retry or a replay inside the signature window charges once.
    event_id: str = Field(min_length=1, max_length=200)
    event_type: str
    record_id: str
    user_id: str | None = None


ProcessorEventType = Literal[
    "authorization.created",
    "authorization.approved",
    "authorization.declined",
    "settlement.completed",
]


class ProcessorEventEnvelope(BaseModel):
    """
    Generic envelope for every processor -> GenPay webhook. `data` is validated
    against the event-specific schema below once event_type is known, mirroring
    how real processors (Stripe, Marqeta, Adyen) shape their webhook payloads.
    """

    event_id: str
    event_type: ProcessorEventType
    occurred_at: datetime
    data: dict


class MerchantReference(BaseModel):
    """Echoes back the GenPay-domain identifiers we supplied when initiating the authorization."""

    research_record_id: str
    user_id: str


class AuthorizationCreatedData(BaseModel):
    authorization_id: str
    merchant_reference: MerchantReference
    amount_cents: int
    currency: str = "USD"
    card_last4: str
    card_network: str


class AuthorizationApprovedData(BaseModel):
    authorization_id: str
    hold_expires_at: datetime


class AuthorizationDeclinedData(BaseModel):
    authorization_id: str
    decline_reason: str


class SettlementCompletedData(BaseModel):
    settlement_batch_id: str
    authorization_ids: list[str]
    total_amount_cents: int
