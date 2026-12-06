"""
Regression tests for the four rules central planning set on 4 Nov 2026 (after
the LLM Council's advice) before any MCP write tool may sit on top of the API:

1. Unsigned or badly signed calls can't change state.
2. Amounts come from the stored record, never from the caller.
3. Two refunds at once can't together exceed the payment.
4. The SAVEPOINT safety check removed after incident 3 is back.

Each test here failed against master 4350581 and passes on this branch; the
red/green output is in the PR. They deliberately use only what master's test
fixtures already offer (the `client` fixture and the get_db override), so the
same file runs against both versions of the app.

Row counts use raw SQL, not the ORM: incident 3 is the reminder that the
identity map can make a rolled-back write look present, or a real one absent.
"""

import contextlib
import json
import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import settings
from app.constants import INTERNAL_ADMIN_CLIENT_NAME
from app.database.db import get_db
from app.main import app
from app.models.idempotency_key import IdempotencyKey
from app.models.processed_webhook_event import ProcessedWebhookEvent
from app.repositories import api_client_repository, idempotency_key_repository, settlement_repository
from app.security.webhook_signature import SIGNATURE_HEADER, sign_payload
from app.services import payment_service, processor_event_service
from app.services.reconciliation_service import reconcile_all

ON_SQLITE = os.environ.get("TEST_DATABASE_URL", "sqlite:///:memory:").startswith("sqlite")
WRITE_TABLES = ("authorizations", "settlements", "transactions")


@contextmanager
def db_session() -> Iterator[Session]:
    """A session on the test database, from the same factory the requests use. Not committed unless the caller commits."""
    gen = app.dependency_overrides[get_db]()
    db = next(gen)
    try:
        yield db
    finally:
        gen.close()


def row_counts() -> dict[str, int]:
    with db_session() as db:
        return {t: db.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar_one() for t in WRITE_TABLES}


def post_card_auth(client, body: dict, *, signature: str | None = None, sign: bool = True):
    # A fresh event_id: required since the replay fix, ignored by master's schema.
    if "event_id" not in body:
        body = {"event_id": f"evt_{time.monotonic_ns()}", **body}
    raw = json.dumps(body).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if signature is not None:
        headers[SIGNATURE_HEADER] = signature
    elif sign:
        headers[SIGNATURE_HEADER] = sign_payload(settings.webhook_signing_secret, raw)
    return client.post("/webhooks/card-auth", content=raw, headers=headers)


def purchase(client) -> dict:
    record = client.get("/records").json()[0]
    researcher = next(u for u in client.get("/users").json() if u["role"] == "researcher")
    response = client.post(
        "/purchase",
        json={"research_record_id": record["id"], "user_id": researcher["id"]},
        headers={"Idempotency-Key": f"council-{time.monotonic_ns()}"},
    )
    assert response.status_code == 200, response.text
    return response.json()


# --- Rule 1: unsigned or badly signed calls can't change state ---------------

CARD_AUTH = {"event_type": "card_authorization", "record_id": "CENSUS-1880-004"}


def test_card_auth_unsigned_is_rejected_and_writes_nothing(client):
    before = row_counts()
    # The amount is there so master's schema accepts the body: the only thing
    # wrong with this request is the missing signature.
    response = post_card_auth(client, {**CARD_AUTH, "amount": 5.99}, sign=False)
    assert response.status_code == 401
    assert row_counts() == before


def test_card_auth_tampered_signature_is_rejected(client):
    before = row_counts()
    signed_for = json.dumps({**CARD_AUTH, "record_id": "SOMETHING-ELSE", "amount": 5.99}).encode()
    signature = sign_payload(settings.webhook_signing_secret, signed_for)
    response = post_card_auth(client, {**CARD_AUTH, "amount": 5.99}, signature=signature)
    assert response.status_code == 401
    assert row_counts() == before


def test_card_auth_stale_signature_is_rejected(client):
    before = row_counts()
    body = {"event_id": "evt_stale", **CARD_AUTH, "amount": 5.99}
    raw = json.dumps(body).encode("utf-8")
    stale = sign_payload(settings.webhook_signing_secret, raw, timestamp=int(time.time()) - 301)
    response = post_card_auth(client, body, signature=stale)
    assert response.status_code == 401
    assert row_counts() == before


# --- Rule 2: amounts come from the stored record ------------------------------


def test_card_auth_charges_record_price_not_caller_amount(client):
    archive_id = client.get("/archives").json()[0]["id"]
    created = client.post(
        "/records",
        json={
            "archive_id": archive_id,
            "record_reference": "CENSUS-1880-007",
            "title": "1880 Census, District 7",
            "price_cents": 799,
        },
    )
    assert created.status_code in (200, 201), created.text

    response = post_card_auth(client, {**CARD_AUTH, "record_id": "CENSUS-1880-007"})
    assert response.status_code == 200, response.text
    assert response.json()["total_cents"] == 799


def test_card_auth_refuses_a_caller_supplied_amount(client):
    before = row_counts()
    response = post_card_auth(client, {**CARD_AUTH, "amount": 0.01})
    assert response.status_code == 422
    assert row_counts() == before


# --- Rule 3: concurrent refunds can't exceed the payment ----------------------


def test_refund_refuses_a_settlement_reversed_since_it_was_read(client):
    """
    The single-threaded shape of the race: this session read the settlement
    while it was `settled`, then another writer reversed it. Marking it
    reversed again must fail instead of trusting the stale in-memory status.
    """
    result = purchase(client)
    with db_session() as db:
        settlement = settlement_repository.get_by_authorization(db, result["authorization_id"])
        assert settlement is not None
        db.execute(
            text("UPDATE settlements SET status = 'reversed' WHERE id = :id"), {"id": settlement.id}
        )
        with pytest.raises(ValueError):
            settlement_repository.mark_reversed(db, settlement)


@pytest.mark.skipif(ON_SQLITE, reason="SQLite has a single writer, so two refunds can't overlap; runs on Postgres")
def test_concurrent_refunds_reverse_once(client, monkeypatch):
    result = purchase(client)
    authorization_id = result["authorization_id"]

    # Hold each refund just after it has decided the settlement is refundable,
    # until the other one gets there too (or 2 s pass). On master both get
    # there; with the row lock the second one is still waiting on the lock, so
    # the first one times out of the barrier and carries on alone.
    barrier = threading.Barrier(2)
    original_list = payment_service.transaction_repository.list_for_settlement

    def list_after_barrier(db, settlement_id):
        with contextlib.suppress(threading.BrokenBarrierError):
            barrier.wait(timeout=2)
        return original_list(db, settlement_id)

    monkeypatch.setattr(payment_service.transaction_repository, "list_for_settlement", list_after_barrier)

    outcomes: list[str] = []
    lock = threading.Lock()

    def refund() -> None:
        with db_session() as db:
            try:
                payment_service.refund_settlement(db, authorization_id, reason="race")
                db.commit()
                outcome = "ok"
            except ValueError:
                db.rollback()
                outcome = "refused"
        with lock:
            outcomes.append(outcome)

    threads = [threading.Thread(target=refund) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert sorted(outcomes) == ["ok", "refused"]
    with db_session() as db:
        settlement_id = db.execute(
            text("SELECT id FROM settlements WHERE authorization_id = :a"), {"a": authorization_id}
        ).scalar_one()
        rows = db.execute(
            text("SELECT type, amount_cents FROM transactions WHERE settlement_id = :s"), {"s": settlement_id}
        ).all()
        # 4 original entries + exactly one set of 4 reversing entries.
        assert len(rows) == 8
        report = reconcile_all(db)
        assert report.discrepancies == []


# --- Rule 4: SAVEPOINTs work, so a lost claim keeps the rest of the request ---


def test_released_savepoint_is_undone_by_outer_rollback(client):
    with db_session() as db:
        with db.begin_nested():
            db.add(ProcessedWebhookEvent(event_id="evt_savepoint_probe", event_type="probe"))
        db.rollback()

    with db_session() as db:
        count = db.execute(
            text("SELECT COUNT(*) FROM processed_webhook_events WHERE event_id = 'evt_savepoint_probe'")
        ).scalar_one()
    assert count == 0


def _admin_client_id(db: Session) -> str:
    return api_client_repository.get_by_name(db, INTERNAL_ADMIN_CLIENT_NAME).id


CLAIMS = [
    pytest.param(
        lambda db, key: idempotency_key_repository.try_claim(db, _admin_client_id(db), key, "request-hash"),
        id="idempotency-key",
    ),
    pytest.param(lambda db, key: processor_event_service.claim_event(db, key, "probe"), id="webhook-event"),
]


@pytest.mark.parametrize("claim", CLAIMS)
def test_lost_claim_keeps_earlier_writes_in_the_request(client, claim):
    with db_session() as db:
        assert claim(db, "contended-key") is True
        db.commit()

    with db_session() as db:
        # An earlier write in the same request, then a claim that loses.
        db.add(
            IdempotencyKey(
                client_id=_admin_client_id(db), key="earlier-write", request_hash="request-hash", response_body="{}"
            )
        )
        db.flush()
        assert claim(db, "contended-key") is False
        db.commit()

    with db_session() as db:
        survived = db.execute(
            text("SELECT COUNT(*) FROM idempotency_keys WHERE key = 'earlier-write'")
        ).scalar_one()
    assert survived == 1
