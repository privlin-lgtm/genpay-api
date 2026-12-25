import logging
import uuid

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import PUBLIC_DEFAULT_SECRETS, settings
from app.constants import (
    MCP_AGENT_WRITER_CLIENT_NAME,
    PROCESSOR_WEBHOOK_CLIENT_NAME,
    UNSET_KEY_HASH_PREFIX,
)
from app.models.api_client import ApiClient
from app.models.user import UserRole
from app.repositories import api_client_repository, ledger_account_repository
from app.repositories.api_client_repository import hash_key
from app.schemas.historical_archive import HistoricalArchiveCreate
from app.schemas.research_record import ResearchRecordCreate
from app.schemas.user import UserCreate
from app.services import archive_service, record_service, user_service

logger = logging.getLogger("genpay.seed")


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
    _sync_clients(db)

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


def _sync_clients(db: Session) -> None:
    """
    Bring the system ApiClients in line with settings, on every startup and
    whatever else the database holds. So a database upgraded from before
    api_clients existed gets them, and changing INTERNAL_API_KEY or an MCP key
    retires the old key (no grace period). An operator's deactivation of
    internal-admin or mcp-agent sticks.

    All in one transaction, so a failed startup changes no key. A concurrent
    cold start that got there first is fine; any other key that couldn't be
    stored fails startup, because carrying on would leave the old one valid
    while the new setting looks applied.
    """
    keys = settings.api_keys_in_use()
    clients = {name: api_client_repository.get_by_name(db, name) for name in keys}
    # The outgoing keys, by client name.
    changed = {
        name: client
        for name, client in clients.items()
        if client is not None and client.api_key_hash != hash_key(keys[name][1])
    }
    _refuse_public_default_over_a_real_key(changed)
    try:
        # Give up every outgoing key first: hashes are unique, and one client's
        # new key may be another's old one.
        for client in changed.values():
            api_client_repository.set_key(db, client, str(uuid.uuid4()))
        _sync_writer_active(db)
        for name, (_, key) in keys.items():
            if name in changed:
                api_client_repository.set_key(db, changed[name], key)
            elif clients[name] is None:
                api_client_repository.create(db, name, key)
        # A system actor to attribute webhook-originated authorizations to.
        # Never authenticated via require_api_key (webhooks use their own HMAC
        # signature instead), so its key is a random value nobody is given.
        if api_client_repository.get_by_name(db, PROCESSOR_WEBHOOK_CLIENT_NAME) is None:
            api_client_repository.create(db, PROCESSOR_WEBHOOK_CLIENT_NAME, str(uuid.uuid4()))
        db.commit()
    except IntegrityError:
        db.rollback()
        not_applied = []
        for name, (setting, key) in keys.items():
            stored = api_client_repository.get_by_name(db, name)
            if stored is None or stored.api_key_hash != hash_key(key):
                not_applied.append(setting.upper())
        if not_applied:
            raise RuntimeError(
                f"Could not apply {', '.join(not_applied)}: another API client already uses one of "
                "these keys. Set a new value."
            ) from None
        return
    for name in changed:
        logger.warning("API key of client %s changed to match settings; its old key no longer works", name)


def _refuse_public_default_over_a_real_key(changed: dict[str, ApiClient]) -> None:
    """
    One start with a key left unset, in any environment, would otherwise open a
    shared database to anyone who has read this repo. Inactive clients don't
    count: nothing authenticates as them, and turning MCP writes back on in
    development gives a retired writer its default key again.
    """
    keys = settings.api_keys_in_use()
    public_hashes = {hash_key(default) for default in PUBLIC_DEFAULT_SECRETS}
    refused = [
        keys[name][0].upper()
        for name, client in changed.items()
        if keys[name][1] in PUBLIC_DEFAULT_SECRETS
        and client.is_active
        and client.api_key_hash not in public_hashes
        and not client.api_key_hash.startswith(UNSET_KEY_HASH_PREFIX)
    ]
    if refused:
        raise RuntimeError(
            f"Refusing to replace this database's {', '.join(refused)} with a public default. "
            "Set the key in use, or a new one."
        )


def _sync_writer_active(db: Session) -> None:
    """
    mcp-agent-writer is active only while ENABLE_MCP_WRITES is on. require_api_key
    also checks the flag at request time, so this is the second layer, not the
    only one. Turning it off also replaces its key: the old hash would otherwise
    stay in the unique index and block giving that key to another client.
    """
    writer = api_client_repository.get_by_name(db, MCP_AGENT_WRITER_CLIENT_NAME)
    if writer is None or writer.is_active == settings.enable_mcp_writes:
        return
    if not settings.enable_mcp_writes:
        api_client_repository.set_key(db, writer, str(uuid.uuid4()))
    api_client_repository.set_active(db, writer, settings.enable_mcp_writes)
