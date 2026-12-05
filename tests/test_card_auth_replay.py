"""
/webhooks/card-auth is idempotent per event_id: a signed body delivered twice
(a processor retry, or a captured request replayed inside the 5-minute
signature window) charges once and returns the original result.

Red on 293e07b (the PR head before this fix): the replay passed the signature
check again and created a second Authorization and Settlement.
"""

import json
import os
import threading
import uuid
from contextlib import suppress

import pytest
from sqlalchemy import text

from app.database.db import get_db
from app.main import app
from tests.signing import post_card_auth, post_signed

ON_SQLITE = os.environ.get("TEST_DATABASE_URL", "sqlite:///:memory:").startswith("sqlite")


def count(table: str) -> int:
    gen = app.dependency_overrides[get_db]()
    db = next(gen)
    try:
        return db.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar_one()
    finally:
        gen.close()


def event(event_id: str | None = None) -> dict:
    return {
        "event_id": event_id or f"evt_{uuid.uuid4().hex[:12]}",
        "event_type": "card_authorization",
        "record_id": "CENSUS-1880-004",
    }


def test_replayed_card_auth_charges_once_and_returns_the_original(client):
    body = event()
    before = {t: count(t) for t in ("authorizations", "settlements", "transactions")}

    first = post_card_auth(client, body)
    replay = post_card_auth(client, body)  # same body, freshly signed: still inside the window

    assert first.status_code == 200, first.text
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()
    assert count("authorizations") == before["authorizations"] + 1
    assert count("settlements") == before["settlements"] + 1
    assert count("transactions") == before["transactions"] + 4
    assert client.get("/reconciliation").json()["discrepancies"] == []


def test_replay_of_the_exact_captured_request_charges_once(client):
    """Byte-for-byte replay: same body, same signature header."""
    raw = json.dumps(event()).encode()
    from app.config import settings
    from app.security.webhook_signature import SIGNATURE_HEADER, sign_payload

    headers = {"Content-Type": "application/json", SIGNATURE_HEADER: sign_payload(settings.webhook_signing_secret, raw)}
    before = count("authorizations")
    first = client.post("/webhooks/card-auth", content=raw, headers=headers)
    replay = client.post("/webhooks/card-auth", content=raw, headers=headers)
    assert first.status_code == replay.status_code == 200
    assert replay.json()["authorization_id"] == first.json()["authorization_id"]
    assert count("authorizations") == before + 1


def test_two_different_events_are_two_purchases(client):
    before = count("authorizations")
    assert post_card_auth(client, event()).status_code == 200
    assert post_card_auth(client, event()).status_code == 200
    assert count("authorizations") == before + 2


def test_card_auth_requires_an_event_id(client):
    body = event()
    del body["event_id"]
    before = count("authorizations")
    assert post_card_auth(client, body, add_event_id=False).status_code == 422
    assert count("authorizations") == before


def test_a_failed_event_does_not_burn_its_event_id(client):
    body = {**event(), "record_id": "NOPE-0000"}
    assert post_card_auth(client, body).status_code == 400
    fixed = {**body, "record_id": "CENSUS-1880-004"}
    assert post_card_auth(client, fixed).status_code == 200


def test_card_auth_and_processor_event_ids_do_not_collide(client):
    """Same id on both webhooks: each is claimed in its own namespace."""
    shared = f"evt_{uuid.uuid4().hex[:12]}"
    assert post_card_auth(client, event(shared)).status_code == 200
    record = client.get("/records").json()[0]
    researcher = next(u for u in client.get("/users").json() if u["role"] == "researcher")
    envelope = {
        "event_id": shared,
        "event_type": "authorization.created",
        "occurred_at": "2026-12-05T18:00:00+00:00",
        "data": {
            "authorization_id": f"auth_{uuid.uuid4().hex[:10]}",
            "merchant_reference": {"research_record_id": record["id"], "user_id": researcher["id"]},
            "amount_cents": record["price_cents"],
            "card_last4": "4242",
            "card_network": "visa",
        },
    }
    response = post_signed(client, "/webhooks/processor-events", envelope)
    assert response.json()["status"] == "processed"


@pytest.mark.skipif(ON_SQLITE, reason="SQLite has a single writer, so two deliveries can't overlap; runs on Postgres")
def test_concurrent_deliveries_of_one_event_charge_once(client, monkeypatch):
    from app.services import processor_event_service

    body = event()
    before = count("authorizations")
    barrier = threading.Barrier(2)
    real_claim = processor_event_service.claim_event

    def claim_after_barrier(db, event_id, event_type):
        with suppress(threading.BrokenBarrierError):
            barrier.wait(timeout=2)
        return real_claim(db, event_id, event_type)

    monkeypatch.setattr(processor_event_service, "claim_event", claim_after_barrier)
    statuses: list[int] = []
    lock = threading.Lock()

    def deliver() -> None:
        response = post_card_auth(client, body)
        with lock:
            statuses.append(response.status_code)

    threads = [threading.Thread(target=deliver) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    # One charges; the other either saw the stored result (200) or the claim in flight (409).
    assert sorted(statuses)[0] == 200 and all(s in (200, 409) for s in statuses), statuses
    assert count("authorizations") == before + 1
