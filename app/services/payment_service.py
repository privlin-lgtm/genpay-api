from dataclasses import replace

from sqlalchemy.orm import Session

from app.models.authorization import Authorization, AuthorizationStatus
from app.models.ledger_account import LedgerAccount
from app.models.research_record import ResearchRecord
from app.models.settlement import SettlementStatus
from app.models.transaction import TransactionType
from app.repositories import (
    authorization_repository,
    ledger_account_repository,
    research_record_repository,
    settlement_repository,
    transaction_repository,
    user_repository,
)
from app.schemas.purchase import PurchaseQuote, PurchaseResult
from app.schemas.refund import RefundResult
from app.schemas.transaction import TransactionRead
from app.services.ledger_service import LedgerEntry, post_entries
from app.services.revenue_split import RevenueSplitConfig, RevenueSplitResult, split_amount


def purchase_record(
    db: Session,
    research_record_id: str,
    user_id: str,
    created_by_client_id: str | None = None,
    expected_price_cents: int | None = None,
) -> PurchaseResult:
    """
    Synchronous demo path: authorize and immediately settle a researcher's purchase
    of a research record in one call. Used by POST /purchase and the legacy
    POST /webhooks/card-auth endpoint, which don't model a separate approval step.

    The amount is always the record's stored price_cents; no caller can supply
    one. expected_price_cents is only a guard: when given (the MCP
    confirm_purchase tool sends the price it quoted), a record whose price has
    changed since is refused rather than charged at a price nobody confirmed.
    """
    record = research_record_repository.get(db, research_record_id)
    if record is None:
        raise ValueError(f"Research record not found: {research_record_id}")
    if expected_price_cents is not None and expected_price_cents != record.price_cents:
        raise ValueError(
            f"Price changed: record {research_record_id} now costs {record.price_cents} cents, "
            f"not the {expected_price_cents} cents expected"
        )

    researcher = user_repository.get(db, user_id)
    if researcher is None:
        raise ValueError(f"User not found: {user_id}")

    authorization = authorization_repository.create(
        db, research_record_id, user_id, record.price_cents, created_by_client_id=created_by_client_id
    )
    return settle_authorization(db, authorization.id)


def settle_authorization(
    db: Session,
    authorization_id: str,
    split_config: RevenueSplitConfig | None = None,
) -> PurchaseResult:
    """
    Settle an already-authorized hold: compute the revenue split and post a
    balanced ledger entry set. Used both by purchase_record() above and by the
    async processor-events webhook's settlement.completed handler.

    split_config overrides the configured default split (see app/config.py /
    app/services/revenue_split.py) for this call only — mainly for tests.
    """
    authorization = authorization_repository.get(db, authorization_id)
    if authorization is None:
        raise ValueError(f"Authorization not found: {authorization_id}")
    if authorization.status != AuthorizationStatus.authorized:
        raise ValueError(
            f"Cannot settle authorization {authorization_id} in status '{authorization.status.value}'"
        )
    if settlement_repository.get_by_authorization(db, authorization_id) is not None:
        raise ValueError(f"Authorization {authorization_id} has already been settled")

    record = research_record_repository.get(db, authorization.research_record_id)
    if record is None:
        raise ValueError(f"Research record not found: {authorization.research_record_id}")

    # Council rule 2: the charge is the record's price. Both paths store it on the
    # authorization; this also stops one stored at another amount (e.g. by an event
    # accepted before authorization.created checked it) from ever settling.
    if authorization.amount_cents != record.price_cents:
        raise ValueError(
            f"Authorization amount {authorization.amount_cents} does not match the record price {record.price_cents}"
        )
    total_cents = authorization.amount_cents

    researcher_account = ledger_account_repository.get_by_owner_user(db, authorization.user_id)
    archive_account = ledger_account_repository.get_by_owner_archive(db, record.archive_id)
    platform_account = ledger_account_repository.get_platform_account(db)
    if not researcher_account or not archive_account or not platform_account:
        raise ValueError("Required ledger accounts are missing (researcher, archive, or platform)")

    split, transcriptionist_account = _split_for_record(db, record, total_cents, split_config)
    archive_cents = split.archive_cents
    transcriptionist_cents = split.transcriptionist_cents
    platform_cents = split.platform_cents

    settlement = settlement_repository.create(db, authorization.id, total_cents)

    entries = [LedgerEntry(researcher_account.id, TransactionType.debit, total_cents)]
    if archive_cents:
        entries.append(LedgerEntry(archive_account.id, TransactionType.credit, archive_cents))
    if transcriptionist_account and transcriptionist_cents:
        entries.append(LedgerEntry(transcriptionist_account.id, TransactionType.credit, transcriptionist_cents))
    if platform_cents:
        entries.append(LedgerEntry(platform_account.id, TransactionType.credit, platform_cents))

    transactions = post_entries(db, settlement.id, entries)

    return PurchaseResult(
        authorization_id=authorization.id,
        settlement_id=settlement.id,
        authorization_status=authorization.status,
        settlement_status=settlement.status,
        record_id=record.id,
        total_cents=total_cents,
        archive_cents=archive_cents,
        transcriptionist_cents=transcriptionist_cents,
        platform_cents=platform_cents,
        created_by_client_id=authorization.created_by_client_id,
        transactions=[TransactionRead.model_validate(t) for t in transactions],
    )


def _split_for_record(
    db: Session, record: ResearchRecord, total_cents: int, split_config: RevenueSplitConfig | None = None
) -> tuple[RevenueSplitResult, LedgerAccount | None]:
    """
    The split a purchase of `record` posts, and the transcriptionist's ledger
    account. No assigned transcriptionist (or their ledger account is missing):
    their share rolls into the platform account rather than being lost. Shared
    by settlement and quotes, so a quote shows exactly what settlement posts.
    """
    split = split_amount(total_cents, split_config)
    transcriptionist_account = None
    if record.transcriptionist_user_id:
        transcriptionist_account = ledger_account_repository.get_by_owner_user(
            db, record.transcriptionist_user_id
        )
    if transcriptionist_account is None:
        split = replace(
            split,
            platform_cents=split.platform_cents + split.transcriptionist_cents,
            transcriptionist_cents=0,
        )
    return split, transcriptionist_account


def quote_record(db: Session, record_id: str) -> PurchaseQuote:
    """What buying `record_id` would charge and how it would split. Writes nothing."""
    record = research_record_repository.get(db, record_id)
    if record is None:
        raise LookupError(f"Research record not found: {record_id}")
    split, _ = _split_for_record(db, record, record.price_cents)
    return PurchaseQuote(
        record_id=record.id,
        record_reference=record.record_reference,
        title=record.title,
        price_cents=record.price_cents,
        archive_cents=split.archive_cents,
        transcriptionist_cents=split.transcriptionist_cents,
        platform_cents=split.platform_cents,
    )


def get_authorization(db: Session, authorization_id: str) -> Authorization | None:
    return authorization_repository.get(db, authorization_id)


def refund_settlement(
    db: Session,
    authorization_id: str,
    reason: str | None = None,
    reversed_by_client_id: str | None = None,
) -> RefundResult:
    """
    Fully reverses a settled purchase: posts a new set of transactions with each
    original entry's type flipped (debit<->credit, same account, same amount),
    which nets every affected balance back to where it was before the purchase.
    The original transactions are never mutated — only flagged `reversed` for
    display — and the settlement itself moves settled -> reversed. The audit
    trail is additive: every row that was ever posted stays exactly as posted.

    Two refunds of the same purchase at once must not both post a reversal.
    The settlement row is read with SELECT ... FOR UPDATE (Postgres makes the
    second refund wait for the first to commit), and the move to `reversed` is
    a conditional UPDATE ... WHERE status = 'settled' done *before* any entry is
    posted, so even without the lock only one refund can win; the loser raises
    ValueError (400) and its transaction rolls back.
    """
    authorization = authorization_repository.get(db, authorization_id)
    if authorization is None:
        raise ValueError(f"Authorization not found: {authorization_id}")

    settlement = settlement_repository.get_by_authorization_for_update(db, authorization_id)
    if settlement is None:
        raise ValueError(f"Authorization {authorization_id} has not been settled; nothing to refund")
    if settlement.status != SettlementStatus.settled:
        raise ValueError(f"Cannot refund a settlement in status '{settlement.status.value}'")

    settlement = settlement_repository.mark_reversed(db, settlement, reversed_by_client_id=reversed_by_client_id)

    original_transactions = transaction_repository.list_for_settlement(db, settlement.id)

    entries = [
        LedgerEntry(txn.ledger_account_id, _opposite(txn.type), txn.amount_cents)
        for txn in original_transactions
    ]
    reversal_transactions = post_entries(db, settlement.id, entries)

    for txn in original_transactions:
        transaction_repository.mark_reversed(db, txn.id)

    return RefundResult(
        authorization_id=authorization.id,
        settlement_id=settlement.id,
        settlement_status=settlement.status,
        refunded_cents=settlement.settled_amount_cents,
        reason=reason,
        reversed_by_client_id=settlement.reversed_by_client_id,
        transactions=[TransactionRead.model_validate(t) for t in reversal_transactions],
    )


def _opposite(transaction_type: TransactionType) -> TransactionType:
    return TransactionType.debit if transaction_type == TransactionType.credit else TransactionType.credit
