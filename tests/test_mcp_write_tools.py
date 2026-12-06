"""
The MCP write tools (prepare_purchase, confirm_purchase, refund_purchase),
driven through the MCP SDK's own client against the real API routes, auth and
database, like test_mcp_server.py. ENABLE_MCP_WRITES is turned on at the API
for these tests (it is off by default; see test_mcp_writer_client.py).
"""

import asyncio
from typing import Any

import pytest
from mcp.client import Client
from mcp.types import CallToolResult
from sqlalchemy import text

from app.config import settings
from app.constants import MCP_AGENT_WRITER_CLIENT_NAME
from app.repositories import idempotency_key_repository
from app.schemas.purchase import PurchaseRequest
from app.services import idempotency_service
from mcp_server import confirm_token as tokens
from mcp_server.client import GenPayClient
from mcp_server.config import ConfigError, load_config
from mcp_server.server import WriteAccess, build_server
from tests.helpers import (
    ON_SQLITE,
    POSTGRES_ONLY_REASON,
    Recorder,
    call,
    client_id,
    db_session,
    hold_until_both_arrive,
    list_tools,
    record_and_researcher,
    row_counts,
    run_twice_concurrently,
)

SECRET = "test-token-secret-that-is-long-enough-0123456789"
WRITE_TOOLS = {"prepare_purchase", "confirm_purchase", "refund_purchase"}
TABLES = ("authorizations", "settlements", "transactions", "idempotency_keys")


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture()
def clock() -> Clock:
    return Clock()


@pytest.fixture()
def server(writes_on, clock):
    reader = GenPayClient(writes_on, settings.mcp_agent_api_key)
    writer = GenPayClient(writes_on, settings.mcp_agent_writer_api_key, key_env_var="GENPAY_MCP_WRITER_API_KEY")
    return build_server(reader, WriteAccess(client=writer, token_secret=SECRET, clock=clock))


@pytest.fixture()
def recorder(writes_on):
    return Recorder(writes_on)


def ok(result: CallToolResult) -> dict:
    assert not result.is_error, result.content
    assert result.structured_content is not None
    return result.structured_content


def error_text(result: CallToolResult) -> str:
    assert result.is_error, result.structured_content
    return " ".join(getattr(c, "text", "") for c in result.content)


def ids(client) -> tuple[str, str]:
    """(user_id, record_id) for prepare_purchase."""
    record, researcher = record_and_researcher(client)
    return researcher["id"], record["id"]


def counts() -> dict[str, int]:
    return row_counts(*TABLES)


def set_price(record_id: str, cents: int) -> None:
    with db_session() as db:
        db.execute(text("UPDATE research_records SET price_cents = :p WHERE id = :id"), {"p": cents, "id": record_id})
        db.commit()


def prepare(server, client) -> dict:
    user_id, record_id = ids(client)
    return ok(call(server, "prepare_purchase", {"user_id": user_id, "record_id": record_id}))


def assert_reconciles(client) -> None:
    assert client.get("/reconciliation").json()["discrepancies"] == []


# --- flag and config ------------------------------------------------------------


def test_write_tools_are_absent_without_write_access(client):
    names = {t.name for t in list_tools(build_server(GenPayClient(client, settings.mcp_agent_api_key)))}
    assert not names & WRITE_TOOLS


def test_write_tools_are_registered_with_their_annotations(server):
    tools = {t.name: t for t in list_tools(server)}
    assert set(tools) >= WRITE_TOOLS

    prepare_ann = tools["prepare_purchase"].annotations
    assert prepare_ann is not None and prepare_ann.read_only_hint is True
    for name in ("confirm_purchase", "refund_purchase"):
        ann = tools[name].annotations
        assert ann is not None, name
        assert ann.read_only_hint is False, name
        assert ann.destructive_hint is True, name
        assert ann.idempotent_hint is True, name
        assert ann.open_world_hint is False, name
    for name in WRITE_TOOLS:
        assert tools[name].output_schema is not None, name
        # No tool lets the model name an amount.
        props = set(tools[name].input_schema.get("properties", {}))
        assert not {p for p in props if "amount" in p or "price" in p or "cents" in p}, (name, props)
    for name in ("confirm_purchase", "refund_purchase"):
        assert "user" in tools[name].description.lower(), name


def test_config_writes_are_off_by_default():
    config = load_config({"GENPAY_MCP_API_KEY": "k"})
    assert config.enable_writes is False and config.writer_api_key is None and config.token_secret is None


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({}, "GENPAY_MCP_WRITER_API_KEY"),
        ({"GENPAY_MCP_WRITER_API_KEY": "w"}, "GENPAY_MCP_TOKEN_SECRET"),
        ({"GENPAY_MCP_WRITER_API_KEY": "w", "GENPAY_MCP_TOKEN_SECRET": "short"}, "GENPAY_MCP_TOKEN_SECRET"),
        ({"GENPAY_MCP_WRITER_API_KEY": "k", "GENPAY_MCP_TOKEN_SECRET": SECRET}, "must differ"),
    ],
)
def test_config_with_writes_on_fails_fast_without_its_secrets(env, message):
    with pytest.raises(ConfigError, match=message):
        load_config({"GENPAY_MCP_API_KEY": "k", "GENPAY_MCP_ENABLE_WRITES": "true", **env})


def test_config_with_writes_on_and_its_secrets():
    config = load_config(
        {
            "GENPAY_MCP_API_KEY": "k",
            "GENPAY_MCP_ENABLE_WRITES": "true",
            "GENPAY_MCP_WRITER_API_KEY": "w",
            "GENPAY_MCP_TOKEN_SECRET": SECRET,
        }
    )
    assert (config.enable_writes, config.writer_api_key, config.token_secret) == (True, "w", SECRET)


def test_config_rejects_a_flag_value_it_does_not_understand():
    with pytest.raises(ConfigError, match="GENPAY_MCP_ENABLE_WRITES"):
        load_config({"GENPAY_MCP_API_KEY": "k", "GENPAY_MCP_ENABLE_WRITES": "maybe"})


# --- prepare_purchase -------------------------------------------------------------


def test_prepare_quotes_the_record_and_writes_nothing(server, writes_on, recorder):
    before = counts()
    proposal = prepare(server, writes_on)
    assert counts() == before
    assert all(r.method == "GET" for r in recorder.requests)

    record = writes_on.get(f"/records/{proposal['record_id']}").json()
    assert proposal["price_cents"] == record["price_cents"]
    assert proposal["archive_cents"] + proposal["transcriptionist_cents"] + proposal["platform_cents"] == (
        record["price_cents"]
    )


def test_two_prepares_give_two_idempotency_keys(server, writes_on, clock):
    first = tokens.verify(SECRET, prepare(server, writes_on)["confirm_token"], now=clock.now)
    second = tokens.verify(SECRET, prepare(server, writes_on)["confirm_token"], now=clock.now)
    assert first.idempotency_key != second.idempotency_key


def test_prepare_for_an_unknown_user_is_a_tool_error(server, writes_on):
    _, record_id = ids(writes_on)
    assert call(server, "prepare_purchase", {"user_id": "no-such-user", "record_id": record_id}).is_error


# --- confirm_purchase ---------------------------------------------------------------


def test_confirm_twice_with_one_token_buys_once(server, writes_on):
    before = counts()
    accounts_before = {a["id"]: a["balance_cents"] for a in writes_on.get("/accounts").json()}
    token = prepare(server, writes_on)["confirm_token"]

    first = ok(call(server, "confirm_purchase", {"confirm_token": token}))
    second = ok(call(server, "confirm_purchase", {"confirm_token": token}))

    assert first["authorization_id"] == second["authorization_id"]
    after = counts()
    assert after["authorizations"] == before["authorizations"] + 1
    assert after["settlements"] == before["settlements"] + 1
    moved = {
        a["id"]: a["balance_cents"] - accounts_before.get(a["id"], 0) for a in writes_on.get("/accounts").json()
    }
    assert sum(abs(v) for v in moved.values()) == 2 * first["total_cents"]  # one debit, credits that sum to it
    assert_reconciles(writes_on)


def test_confirm_is_attributed_to_the_writer_client(server, writes_on):
    token = prepare(server, writes_on)["confirm_token"]
    receipt = ok(call(server, "confirm_purchase", {"confirm_token": token}))
    admin = writes_on.post(
        "/purchase",
        json={"research_record_id": receipt["record_id"], "user_id": ids(writes_on)[0]},
        headers={"Idempotency-Key": "admin-buy"},
    ).json()
    # The test client's own key is internal-admin: the MCP purchase must carry a different actor.
    assert receipt["created_by_client_id"] not in (None, admin["created_by_client_id"])


def tamper(token: str) -> str:
    version, body, sig = token.split(".")
    flipped = body[:-2] + ("A" if body[-2] != "A" else "B") + body[-1]
    return f"{version}.{flipped}.{sig}"


@pytest.mark.parametrize(
    "forge",
    [
        pytest.param(lambda token, record_id: tamper(token), id="tampered"),
        pytest.param(
            lambda token, record_id: tokens.issue("some-other-secret-that-is-also-long-enough", "u", record_id, 599)[0],
            id="foreign-secret",
        ),
    ],
)
def test_forged_confirm_is_refused_before_any_purchase_is_sent(server, writes_on, recorder, forge):
    proposal = prepare(server, writes_on)
    token = forge(proposal["confirm_token"], proposal["record_id"])
    before = counts()
    recorder.requests.clear()

    message = error_text(call(server, "confirm_purchase", {"confirm_token": token}))

    assert recorder.posts("/purchase") == []
    assert counts() == before
    assert "prepare_purchase" in message


def test_expired_unused_token_charges_nothing(server, writes_on, recorder, clock):
    proposal = prepare(server, writes_on)
    clock.now += tokens.TOKEN_TTL_SECONDS
    before = counts()
    recorder.requests.clear()

    message = error_text(call(server, "confirm_purchase", {"confirm_token": proposal["confirm_token"]}))

    # One replay-only lookup, which can't start a purchase.
    [sent] = recorder.posts("/purchase")
    assert sent.headers["Idempotency-Replay-Only"] == "true"
    assert counts() == before
    assert "expired" in message and "prepare_purchase" in message


def test_price_change_before_confirm_charges_nothing(server, writes_on, recorder):
    proposal = prepare(server, writes_on)
    set_price(proposal["record_id"], 1)
    before = counts()

    message = error_text(call(server, "confirm_purchase", {"confirm_token": proposal["confirm_token"]}))

    assert counts() == before
    assert "Price changed" in message and "Nothing was charged" in message and "prepare_purchase" in message


@pytest.mark.parametrize(
    "later",
    [
        pytest.param(lambda clock, record_id: set_price(record_id, 1), id="price-changed-since"),
        pytest.param(lambda clock, record_id: setattr(clock, "now", clock.now + tokens.TOKEN_TTL_SECONDS), id="expired-since"),
    ],
)
def test_retry_after_a_successful_confirm_returns_the_original(server, writes_on, clock, later):
    """The first confirm's answer was lost; the retry must report that purchase, not refuse or buy again."""
    proposal = prepare(server, writes_on)
    first = ok(call(server, "confirm_purchase", {"confirm_token": proposal["confirm_token"]}))
    later(clock, proposal["record_id"])
    before = counts()

    retry = ok(call(server, "confirm_purchase", {"confirm_token": proposal["confirm_token"]}))

    assert retry["authorization_id"] == first["authorization_id"]
    assert counts() == before


def test_in_flight_confirm_says_call_again_and_the_retry_completes(server, writes_on, clock):
    proposal = prepare(server, writes_on)
    intent = tokens.verify(SECRET, proposal["confirm_token"], now=clock.now)
    key = intent.idempotency_key
    # The same request confirm_purchase sends, so the claim matches its fingerprint.
    request_hash = idempotency_service.fingerprint(
        PurchaseRequest(
            research_record_id=intent.record_id, user_id=intent.user_id, expected_price_cents=intent.price_cents
        )
    )

    writer_id = client_id(MCP_AGENT_WRITER_CLIENT_NAME)

    # Another confirm with this token holds the claim but hasn't finished.
    with db_session() as db:
        assert idempotency_key_repository.try_claim(db, writer_id, key, request_hash)
        db.commit()
        message = error_text(call(server, "confirm_purchase", {"confirm_token": proposal["confirm_token"]}))
        assert "Call confirm_purchase again" in message
        # That other attempt fails and rolls back, freeing the key.
        db.execute(text("DELETE FROM idempotency_keys WHERE key = :k"), {"k": key})
        db.commit()

    receipt = ok(call(server, "confirm_purchase", {"confirm_token": proposal["confirm_token"]}))
    assert receipt["total_cents"] == proposal["price_cents"]


@pytest.mark.skipif(ON_SQLITE, reason=POSTGRES_ONLY_REASON)
def test_concurrent_confirms_with_one_token_buy_once(server, writes_on, monkeypatch):
    proposal = prepare(server, writes_on)
    before = counts()
    real_claim = idempotency_key_repository.try_claim
    # Both requests get past the "already done?" read before either claims.
    hold_until_both_arrive(monkeypatch, idempotency_key_repository, "try_claim")

    results = run_twice_concurrently(
        lambda: call(server, "confirm_purchase", {"confirm_token": proposal["confirm_token"]})
    )

    # The loser's claim waited for the winner to commit, then lost: it returns the
    # winner's stored result rather than a 409.
    receipts = [ok(r) for r in results]
    assert len(receipts) == 2
    assert receipts[0]["authorization_id"] == receipts[1]["authorization_id"]

    monkeypatch.setattr(idempotency_key_repository, "try_claim", real_claim)
    retry = ok(call(server, "confirm_purchase", {"confirm_token": proposal["confirm_token"]}))
    assert retry["authorization_id"] == receipts[0]["authorization_id"]
    assert counts()["authorizations"] == before["authorizations"] + 1
    assert_reconciles(writes_on)


def test_confirm_with_writes_off_at_the_api_is_refused(server, writes_on, monkeypatch):
    token = prepare(server, writes_on)["confirm_token"]
    monkeypatch.setattr(settings, "enable_mcp_writes", False)
    message = error_text(call(server, "confirm_purchase", {"confirm_token": token}))
    assert "ENABLE_MCP_WRITES" in message


# --- refund_purchase ---------------------------------------------------------------


def test_refund_twice_refunds_once(server, writes_on):
    token = prepare(server, writes_on)["confirm_token"]
    receipt = ok(call(server, "confirm_purchase", {"confirm_token": token}))

    refund = ok(call(server, "refund_purchase", {"authorization_id": receipt["authorization_id"], "reason": "test"}))
    assert refund["settlement_status"] == "reversed"
    assert refund["refunded_cents"] == receipt["total_cents"]
    assert refund["reversed_by_client_id"] == receipt["created_by_client_id"]

    again = call(server, "refund_purchase", {"authorization_id": receipt["authorization_id"]})
    assert "already" in error_text(again) or "status 'reversed'" in error_text(again)
    assert_reconciles(writes_on)


# --- end to end -------------------------------------------------------------------


def test_end_to_end_prepare_confirm_refund_reconcile(server, writes_on):
    accounts_before = {a["id"]: a["balance_cents"] for a in writes_on.get("/accounts").json()}
    user_id, record_id = ids(writes_on)

    async def run() -> dict[str, Any]:
        async with Client(server) as mcp:
            proposal = (await mcp.call_tool("prepare_purchase", {"user_id": user_id, "record_id": record_id}))
            token = proposal.structured_content["confirm_token"]
            receipt = await mcp.call_tool("confirm_purchase", {"confirm_token": token})
            auth_id = receipt.structured_content["authorization_id"]
            refund = await mcp.call_tool("refund_purchase", {"authorization_id": auth_id})
            report = await mcp.call_tool("run_reconciliation", {})
            return {"receipt": receipt, "refund": refund, "report": report}

    out = asyncio.run(run())
    assert not out["receipt"].is_error and not out["refund"].is_error
    assert out["report"].structured_content["is_clean"] is True
    accounts_after = {a["id"]: a["balance_cents"] for a in writes_on.get("/accounts").json()}
    assert accounts_after == accounts_before
