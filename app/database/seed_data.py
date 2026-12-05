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
    Populate demo data: two ApiClients, a platform account, an archive, a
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

    if ledger_account_repository.get_platform_account(db) is not None:
        return

    try:
        # The dev-default X-API-Key everywhere in the docs/tests/curl examples
        # ("change-me") becomes this client's key, so nothing else has to change.
        api_client_repository.create(db, INTERNAL_ADMIN_CLIENT_NAME, settings.internal_api_key)
        # A system actor to attribute webhook-originated authorizations to.
        # Never authenticated via require_api_key (webhooks use their own HMAC
        # signature instead) — its key is just a random value nobody is given.
        api_client_repository.create(db, PROCESSOR_WEBHOOK_CLIENT_NAME, str(uuid.uuid4()))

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


def _ensure_mcp_agent(db: Session) -> None:
    """
    The mcp-agent client is checked on its own, before the "already seeded"
    early return above, so a dev database seeded before the MCP server existed
    still gets it on the next startup. Its stored key also follows
    MCP_AGENT_API_KEY: rotating the setting retires the old key (including the
    public dev default) on the next startup instead of leaving it valid. Same
    race handling as seed(): a concurrent cold start that got there first is fine.
    """
    existing = api_client_repository.get_by_name(db, MCP_AGENT_CLIENT_NAME)
    wanted = api_client_repository.hash_key(settings.mcp_agent_api_key)
    if existing is not None and existing.api_key_hash == wanted:
        return
    try:
        if existing is None:
            api_client_repository.create(db, MCP_AGENT_CLIENT_NAME, settings.mcp_agent_api_key)
        else:
            api_client_repository.set_key(db, existing, settings.mcp_agent_api_key)
        db.commit()
    except IntegrityError:
        db.rollback()


def _ensure_mcp_writer(db: Session) -> None:
    """
    mcp-agent-writer exists only while ENABLE_MCP_WRITES is on. On: create it,
    or reactivate it and bring its key in line with MCP_AGENT_WRITER_API_KEY.
    Off: never create it, and deactivate one left over from when the flag was
    on, so its key stops authenticating at all (require_api_key also refuses
    its writes while the flag is off, so this is belt and braces).
    """
    existing = api_client_repository.get_by_name(db, MCP_AGENT_WRITER_CLIENT_NAME)
    try:
        if not settings.enable_mcp_writes:
            if existing is not None and existing.is_active:
                api_client_repository.set_active(db, existing, False)
                db.commit()
            return
        if existing is None:
            api_client_repository.create(db, MCP_AGENT_WRITER_CLIENT_NAME, settings.mcp_agent_writer_api_key)
        else:
            wanted = api_client_repository.hash_key(settings.mcp_agent_writer_api_key)
            if existing.api_key_hash == wanted and existing.is_active:
                return
            api_client_repository.set_key(db, existing, settings.mcp_agent_writer_api_key)
            api_client_repository.set_active(db, existing, True)
        db.commit()
    except IntegrityError:
        db.rollback()
