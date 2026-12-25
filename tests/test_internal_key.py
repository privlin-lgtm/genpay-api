"""
The internal-admin client's key follows INTERNAL_API_KEY on every startup, and
the system clients exist whatever state the database was in. Startup used to
create internal-admin only together with the demo data, so once a platform
account existed:

- changing INTERNAL_API_KEY did nothing: the old key (possibly the public
  "change-me") stayed valid and the new one got 401;
- a database upgraded from before api_clients existed never got the client, so
  every key-protected route answered 401.
"""

from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from alembic import command
from app.config import settings
from app.constants import INTERNAL_ADMIN_CLIENT_NAME, PROCESSOR_WEBHOOK_CLIENT_NAME
from app.database.db import create_db_engine
from app.database.seed_data import seed
from app.repositories import api_client_repository
from app.services import auth_service
from tests.helpers import client_id, db_session, reseed

REVISION_BEFORE_API_CLIENTS = "ed054bd95378"


def status(client, key: str) -> int:
    return client.get("/accounts", headers={"X-API-Key": key}).status_code


def test_rotating_the_internal_key_retires_the_old_one(client, monkeypatch):
    old_key, admin_id = settings.internal_api_key, client_id(INTERNAL_ADMIN_CLIENT_NAME)
    monkeypatch.setattr(settings, "internal_api_key", "rotated-internal-key")

    reseed()

    assert status(client, "rotated-internal-key") == 200
    assert status(client, old_key) == 401
    # Same row, so everything already attributed to internal-admin still is.
    assert client_id(INTERNAL_ADMIN_CLIENT_NAME) == admin_id


def test_restart_does_not_reactivate_a_deactivated_internal_admin(client, monkeypatch):
    with db_session() as db:
        admin = api_client_repository.get_by_name(db, INTERNAL_ADMIN_CLIENT_NAME)
        api_client_repository.set_active(db, admin, False)
        db.commit()
    monkeypatch.setattr(settings, "internal_api_key", "rotated-internal-key")

    reseed()

    assert status(client, "rotated-internal-key") == 401


def test_restart_leaves_the_processor_webhook_key_alone(client):
    def stored_hash():
        with db_session() as db:
            return api_client_repository.get_by_name(db, PROCESSOR_WEBHOOK_CLIENT_NAME).api_key_hash

    before = stored_hash()
    reseed()
    assert stored_hash() == before


def test_internal_key_can_take_over_a_key_mcp_agent_just_gave_up(client, monkeypatch):
    old_mcp_key = settings.mcp_agent_api_key
    monkeypatch.setattr(settings, "mcp_agent_api_key", "rotated-mcp-key")
    monkeypatch.setattr(settings, "internal_api_key", old_mcp_key)

    reseed()

    with db_session() as db:
        assert auth_service.authenticate(db, old_mcp_key).name == INTERNAL_ADMIN_CLIENT_NAME


def test_startup_fails_when_the_new_internal_key_belongs_to_another_client(client, monkeypatch):
    """Otherwise the rotation would fail silently and leave the old key valid."""
    with db_session() as db:
        api_client_repository.create(db, "partner", "partner-key")
        db.commit()
    monkeypatch.setattr(settings, "internal_api_key", "partner-key")

    with pytest.raises(RuntimeError, match="INTERNAL_API_KEY"):
        reseed()


def test_database_upgraded_from_before_api_clients_gets_its_clients(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'old.db'}"
    monkeypatch.setattr(settings, "database_url", url)  # alembic/env.py reads it
    config = Config()  # no ini file, so env.py doesn't reconfigure logging mid-suite
    config.set_main_option("script_location", str(Path(__file__).parent.parent / "alembic"))
    engine = create_db_engine(url)
    try:
        command.upgrade(config, REVISION_BEFORE_API_CLIENTS)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO ledger_accounts (id, owner_type, balance_cents, currency, status) "
                    "VALUES ('platform', 'platform', 0, 'USD', 'active')"
                )
            )
        command.upgrade(config, "head")

        with sessionmaker(bind=engine)() as db:
            seed(db)
            admin = auth_service.authenticate(db, settings.internal_api_key)
            assert admin is not None and admin.name == INTERNAL_ADMIN_CLIENT_NAME
            assert api_client_repository.get_by_name(db, PROCESSOR_WEBHOOK_CLIENT_NAME) is not None
    finally:
        engine.dispose()
