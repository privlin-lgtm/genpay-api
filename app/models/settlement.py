import enum
import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import DateTime, ForeignKey, Integer, String, func
from sqlalchemy import Enum as SAEnum
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.db import Base

if TYPE_CHECKING:
    from app.models.authorization import Authorization
    from app.models.transaction import Transaction


class SettlementStatus(enum.StrEnum):
    settled = "settled"
    failed = "failed"
    reversed = "reversed"


class Settlement(Base):
    __tablename__ = "settlements"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    authorization_id: Mapped[str] = mapped_column(
        String, ForeignKey("authorizations.id"), unique=True, nullable=False
    )
    settled_amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[SettlementStatus] = mapped_column(
        SAEnum(SettlementStatus), nullable=False, default=SettlementStatus.settled
    )
    # Which ApiClient refunded it (None until reversed, and for refunds made
    # before this column existed). Mirrors Authorization.created_by_client_id.
    reversed_by_client_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("api_clients.id"), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    authorization: Mapped["Authorization"] = relationship(back_populates="settlement")
    transactions: Mapped[list["Transaction"]] = relationship(back_populates="settlement")
