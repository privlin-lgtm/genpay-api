from fastapi import APIRouter, Depends, HTTPException, Query

from app.api.deps import DbSession, require_api_key
from app.models.ledger_account import LedgerAccount
from app.schemas.ledger_account import LedgerAccountRead
from app.services import account_service

router = APIRouter(prefix="/accounts", tags=["accounts"], dependencies=[Depends(require_api_key)])


@router.get("", response_model=list[LedgerAccountRead])
def list_accounts(
    db: DbSession,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> list[LedgerAccount]:
    return account_service.list_accounts(db, limit=limit, offset=offset)


@router.get("/{account_id}", response_model=LedgerAccountRead)
def get_account(account_id: str, db: DbSession) -> LedgerAccount:
    account = account_service.get_account(db, account_id)
    if not account:
        raise HTTPException(status_code=404, detail="Account not found")
    return account
