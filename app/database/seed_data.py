import uuid

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.constants import (
    INTERNAL_ADMIN_CLIENT_NAME,
    MCP_AGENT_CLIENT_NAME,
    MCP_AGENT_WRITER_CLIENT_NAME,
    PROCESSOR_WEBHOOK_CLIENT_NAME,
)
from app.models.user import UserRole
from app.repositories import api_client_repository, ledger_account_repository
from app.schemas.historical_archive import HistoricalArchiveCreate
from app.schemas.research_record import ResearchRecordCreate
from app.schemas.user import UserCreate
from app.services import archive_service, record_service, user_service


def seed(db: Session) -> None:
    """
    Bring the system ApiClients in line with settings (every startup), then
    populate demo data if there is none yet: a platform account, an archive, a
    transcriptionist, a researcher, and one purchasable census record — enough
    to exercise the full purchase flow out of the box.

    Runs outside any HTTP request, so unlike everything under app/api/ it must
    manage its own transaction (repositories only flush(); get_db()'s commit
    doesn't apply here). The check-then-act on get_platform_account() has a race
    window if two app instances cold-start at the same time — both could pass the
    check before either commits. Rather than trying to close that window, this
    just treats the resulting unique-constraint violation (on User.email) as
    "someone else already seeded it" and moves on.
    """
    _ensure_mcp_agent(db)
    _ensure_mcp_writer(db)
    _ensure_processor_webhook(db)
    # After the MCP clients, so INTERNAL_API_KEY may be set to a key one of them just gave up.
    _ensure_internal_admin(db)

    if ledger_account_repository.get_platform_account(db) is not None:
        return

    try:
        ledger_account_repository.create_platform_account(db)

        archive = archive_service.create_archive(
            db,
            HistoricalArchiveCreate(
                name="National Census Archive",
                description="Digitized census records for genealogy research.",
            ),
        )

        transcriptionist = user_service.create_user(
            db, UserCreate(name="Mark Reyes", email="mark@example.com", role=UserRole.transcriptionist)
        )

        user_service.create_user(
            db, UserCreate(name="Jane Ancestry", email="jane@example.com", role=UserRole.researcher)
        )

        record_service.create_record(
            db,
            ResearchRecordCreate(
                archive_id=archive.id,
                record_reference="CENSUS-1880-004",
                title="1880 Census, District 4",
                price_cents=599,
                transcriptionist_user_id=transcriptionist.id,
            ),
        )
        db.commit()
    except IntegrityError:
        db.rollback()


def _ensure_internal_admin(db: Session) -> None:
    """
    internal-admin's key follows INTERNAL_API_KEY on every startup, whatever
    else the database holds: changing the setting retires the old key at once
    (no grace period), and a database upgraded from before api_clients existed
    gets the client. The dev default is "change-me", the X-API-Key in every doc
    and curl example.

    Unlike the other clients, a key that could not be stored fails startup:
    carrying on would leave the old key valid while the new setting looks applied.
    """
    _ensure_client(db, INTERNAL_ADMIN_CLIENT_NAME, settings.internal_api_key, active=None)
    client = api_client_repository.get_by_name(db, INTERNAL_ADMIN_CLIENT_NAME)
    if client is None or client.api_key_hash != api_client_repository.hash_key(settings.internal_api_key):
        raise RuntimeError(
            "INTERNAL_API_KEY could not be applied: another API client already uses that key. "
            "Set INTERNAL_API_KEY to a new value."
        )


def _ensure_processor_webhook(db: Session) -> None:
    """
    A system actor to attribute webhook-originated authorizations to. Never
    authenticated via require_api_key (webhooks use their own HMAC signature
    instead), so its key is a random value nobody is given, set once.
    """
    if api_client_repository.get_by_name(db, PROCESSOR_WEBHOOK_CLIENT_NAME) is None:
        _ensure_client(db, PROCESSOR_WEBHOOK_CLIENT_NAME, str(uuid.uuid4()), active=None)


def _ensure_mcp_agent(db: Session) -> None:
    """
    The mcp-agent client is checked on its own, before the "already seeded"
    early return above, so a dev database seeded before the MCP server existed
    still gets it on the next startup. Its stored key also follows
    MCP_AGENT_API_KEY: rotating the setting retires the old key (including the
    public dev default) on the next startup instead of leaving it valid.
    """
    _ensure_client(db, MCP_AGENT_CLIENT_NAME, settings.mcp_agent_api_key, active=None)


def _ensure_mcp_writer(db: Session) -> None:
    """
    mcp-agent-writer exists only while ENABLE_MCP_WRITES is on: created (or
    reactivated, key synced to MCP_AGENT_WRITER_API_KEY) when on, never created
    and deactivated if left over when off. require_api_key also checks the flag
    at request time, so this is the second layer, not the only one.
    """
    if settings.enable_mcp_writes:
        _ensure_client(db, MCP_AGENT_WRITER_CLIENT_NAME, settings.mcp_agent_writer_api_key, active=True)
        return
    existing = api_client_repository.get_by_name(db, MCP_AGENT_WRITER_CLIENT_NAME)
    if existing is not None and existing.is_active:
        # Replace the key with a random one nobody holds as well as deactivating:
        # the old hash would otherwise stay in the unique index and could block
        # a later rotation of another client's key to that value.
        _ensure_client(db, MCP_AGENT_WRITER_CLIENT_NAME, f"retired-{uuid.uuid4()}", active=False)


def _ensure_client(db: Session, name: str, raw_key: str | None, active: bool | None) -> None:
    """
    Bring one system client in line with settings. A missing client is created
    with raw_key, unless active is False. An existing one gets its key hash
    synced to raw_key (None leaves the key alone) and is_active set to `active`
    (None leaves it alone, so an operator's deactivation of mcp-agent sticks).
    Same race handling as seed(): a concurrent cold start that got there first
    is fine.
    """
    existing = api_client_repository.get_by_name(db, name)
    try:
        if existing is None:
            if active is False or raw_key is None:
                return
            api_client_repository.create(db, name, raw_key)
        else:
            rekey = raw_key is not None and existing.api_key_hash != api_client_repository.hash_key(raw_key)
            reactivate = active is not None and existing.is_active != active
            if not rekey and not reactivate:
                return
            if rekey:
                assert raw_key is not None
                api_client_repository.set_key(db, existing, raw_key)
            if reactivate:
                assert active is not None
                api_client_repository.set_active(db, existing, active)
        db.commit()
    except IntegrityError:
        db.rollback()
