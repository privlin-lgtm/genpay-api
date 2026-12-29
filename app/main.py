import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api import accounts, archives, ledger, payments, reconciliation, records, users, webhooks
from app.config import PUBLIC_DEFAULT_SECRETS, settings
from app.database.db import Base, SessionLocal, engine
from app.database.seed_data import seed

# Import models so they register on Base.metadata before create_all runs.
from app.models import (  # noqa: F401
    api_client,
    authorization,
    historical_archive,
    idempotency_key,
    ledger_account,
    processed_webhook_event,
    research_record,
    settlement,
    transaction,
    user,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

def _default_secrets() -> dict[str, str]:
    return {
        "secret_key": settings.secret_key,
        "webhook_signing_secret": settings.webhook_signing_secret,
        **dict(settings.api_keys_in_use().values()),
    }


def _check_api_keys_are_distinct() -> None:
    """
    API keys are looked up by hash, so no two clients can share one. Fail
    startup with the setting's name, in every environment.
    """
    if settings.mcp_agent_api_key == settings.internal_api_key:
        raise RuntimeError("MCP_AGENT_API_KEY must differ from INTERNAL_API_KEY.")
    if settings.enable_mcp_writes and settings.mcp_agent_writer_api_key in (
        settings.internal_api_key,
        settings.mcp_agent_api_key,
    ):
        raise RuntimeError("MCP_AGENT_WRITER_API_KEY must differ from INTERNAL_API_KEY and MCP_AGENT_API_KEY.")


def _check_api_keys_are_usable() -> None:
    """
    A blank key (an unresolved secret reference, say) would let an empty
    X-API-Key header in. One with a space or newline around it could never match,
    because HTTP servers strip header values, and would lock every caller out.
    """
    unusable = [
        setting.upper() for setting, key in settings.api_keys_in_use().values() if not key or key != key.strip()
    ]
    if unusable:
        raise RuntimeError(
            f"Refusing to start: {', '.join(unusable)} is blank or has whitespace around it."
        )


def _is_development() -> bool:
    """
    ENV=development, or ENV left unset on SQLite so that `uvicorn app.main:app`
    works with zero setup. Unset on any other database is more likely a
    deployment that forgot it, so it doesn't count.
    """
    if "env" not in settings.model_fields_set:
        return settings.database_url.startswith("sqlite")
    return settings.env.strip().lower() == "development"


def _check_secrets_are_not_defaults() -> None:
    """
    Fails startup rather than silently running with a secret that's public
    knowledge (it's literally the default in this repo's source). A webhook
    signature or API key check is worthless if the secret it's checked against
    is "change-me" (or another change-me-* default) for everyone who ever cloned this project.
    A blank one is no better: anyone can sign a webhook with an empty key.
    Only development is exempt, so a misspelled ENV is checked, not skipped.
    """
    if not _is_development():
        unsafe = [name for name, value in _default_secrets().items() if value.strip() in PUBLIC_DEFAULT_SECRETS | {""}]
        if unsafe:
            env = f"ENV={settings.env!r}" if "env" in settings.model_fields_set else "ENV unset"
            raise RuntimeError(
                f"Refusing to start with {env} and blank or default secret(s): {', '.join(unsafe)}. "
                "Set them via environment variables."
            )


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    _check_secrets_are_not_defaults()
    _check_api_keys_are_usable()
    _check_api_keys_are_distinct()
    # create_all is a dev convenience so `uvicorn app.main:app` works with zero
    # setup — it's a no-op against a DB already at the current schema. Real
    # deployments should run `alembic upgrade head` as an explicit deploy step
    # instead of relying on this: create_all can't express a column rename, a
    # backfill, or a constraint change, only "table doesn't exist yet? create it."
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    try:
        seed(db)
    finally:
        db.close()
    yield


app = FastAPI(title="GenPay API", version="0.1.0", lifespan=lifespan)

app.include_router(users.router)
app.include_router(archives.router)
app.include_router(records.router)
app.include_router(accounts.router)
app.include_router(ledger.router)
app.include_router(payments.router)
app.include_router(webhooks.router)
app.include_router(reconciliation.router)


@app.get("/health", tags=["health"])
def health() -> dict[str, str]:
    return {"status": "ok"}
