"""
The API side of the MCP write tools: the ENABLE_MCP_WRITES flag and the
mcp-agent-writer client's two-route allowlist. The MCP tools themselves are
tested in test_mcp_write_tools.py.
"""

import pytest

from app.config import settings
from app.constants import MCP_AGENT_WRITER_CLIENT_NAME
from app.repositories import api_client_repository
from tests.helpers import READER, WRITER, db_session, record_and_researcher, reseed, use_real_secrets
from tests.signing import CARD_AUTH, post_card_auth


def writer_row():
    with db_session() as db:
        row = api_client_repository.get_by_name(db, MCP_AGENT_WRITER_CLIENT_NAME)
        return None if row is None else (row.id, row.is_active)


def buy(client, headers, key="writer-purchase"):
    record, researcher = record_and_researcher(client)
    return client.post(
        "/purchase",
        json={"research_record_id": record["id"], "user_id": researcher["id"]},
        headers={**headers, "Idempotency-Key": key},
    )


# --- flag off (the default) -------------------------------------------------


def test_flag_is_off_by_default():
    assert settings.enable_mcp_writes is False


def test_flag_off_seeds_no_writer_client(client):
    assert writer_row() is None


def test_flag_off_no_mcp_key_can_purchase(client):
    assert buy(client, READER).status_code == 403
    # Not seeded, so the writer's key doesn't even authenticate.
    assert buy(client, WRITER).status_code == 401


# --- flag on ------------------------------------------------------------------


def test_flag_on_seeds_an_active_writer(writes_on):
    row = writer_row()
    assert row is not None and row[1] is True


def test_writer_can_purchase_and_refund_and_is_the_recorded_actor(writes_on):
    writer_id = writer_row()[0]
    bought = buy(writes_on, WRITER)
    assert bought.status_code == 200, bought.text
    assert bought.json()["created_by_client_id"] == writer_id

    refund = writes_on.post(f"/purchases/{bought.json()['authorization_id']}/refund", json={}, headers=WRITER)
    assert refund.status_code == 200, refund.text
    assert refund.json()["reversed_by_client_id"] == writer_id


def test_writer_can_read(writes_on):
    assert writes_on.get("/accounts", headers=WRITER).status_code == 200
    assert writes_on.get("/users", headers=WRITER).status_code == 200


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/users", {"name": "X", "email": "x@example.com", "role": "researcher"}),
        ("/records", {"archive_id": "a", "record_reference": "R-1", "title": "t", "price_cents": 1}),
        ("/archives", {"name": "Some archive"}),
    ],
)
def test_writer_is_refused_every_other_write_route(writes_on, path, body):
    response = writes_on.post(path, json=body, headers=WRITER)
    assert response.status_code == 403
    assert "may only call" in response.json()["detail"]


def test_writer_key_does_not_open_the_signed_webhooks(writes_on):
    # The webhooks don't take API keys at all: without a valid signature the
    # writer's key gets the same 401 as no key.
    for path in ("/webhooks/card-auth", "/webhooks/processor-events"):
        response = writes_on.post(path, json={"event_type": "card_authorization"}, headers=WRITER)
        assert response.status_code == 401, path


def test_reader_stays_read_only_with_writes_on(writes_on):
    assert buy(writes_on, READER, key="reader-try").status_code == 403


def test_turning_the_flag_off_stops_the_writer_at_once_and_deactivates_it(writes_on, monkeypatch):
    monkeypatch.setattr(settings, "enable_mcp_writes", False)
    # Request-time check: refused before any re-seed.
    assert buy(writes_on, WRITER, key="after-off-1").status_code == 403
    reseed()
    assert writer_row()[1] is False
    assert buy(writes_on, WRITER, key="after-off-2").status_code == 401


def test_deactivating_the_writer_retires_its_key_so_another_client_can_take_it(writes_on, monkeypatch):
    """The old hash would otherwise sit in the unique index and silently block the rotation."""
    monkeypatch.setattr(settings, "enable_mcp_writes", False)
    reseed()
    monkeypatch.setattr(settings, "mcp_agent_api_key", settings.mcp_agent_writer_api_key)
    reseed()
    assert writes_on.get("/accounts", headers={"X-API-Key": settings.mcp_agent_writer_api_key}).status_code == 200
    # That key now belongs to the read-only mcp-agent, not the retired writer.
    assert buy(writes_on, {"X-API-Key": settings.mcp_agent_writer_api_key}, key="rotated").status_code == 403
    with db_session() as db:
        row = api_client_repository.get_by_name(db, MCP_AGENT_WRITER_CLIENT_NAME)
        assert row is not None and row.is_active is False
        assert row.api_key_hash != api_client_repository.hash_key(settings.mcp_agent_writer_api_key)


def test_card_auth_still_works_for_the_processor_with_writes_on(writes_on):
    response = post_card_auth(writes_on, CARD_AUTH)
    assert response.status_code == 200


# --- startup guards -------------------------------------------------------------


def test_production_refuses_the_default_writer_key_when_writes_are_on(monkeypatch):
    from app import main

    monkeypatch.setattr(main.settings, "env", "production")
    use_real_secrets(monkeypatch)
    monkeypatch.setattr(main.settings, "enable_mcp_writes", False)
    main._check_secrets_are_not_defaults()  # off: the unused default is fine

    monkeypatch.setattr(main.settings, "enable_mcp_writes", True)
    with pytest.raises(RuntimeError, match="mcp_agent_writer_api_key"):
        main._check_secrets_are_not_defaults()


def test_startup_refuses_a_writer_key_shared_with_another_client(monkeypatch):
    from app import main

    monkeypatch.setattr(main.settings, "enable_mcp_writes", True)
    monkeypatch.setattr(main.settings, "mcp_agent_writer_api_key", main.settings.mcp_agent_api_key)
    with pytest.raises(RuntimeError, match="MCP_AGENT_WRITER_API_KEY must differ"):
        main._check_api_keys_are_distinct()
