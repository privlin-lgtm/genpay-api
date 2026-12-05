"""
/webhooks/card-auth is idempotent per event_id: a signed body delivered twice
(a processor retry, or a captured request replayed inside the 5-minute
signature window) charges once and returns the original result.

Red on 293e07b (the PR head before this fix): the replay passed the signature
check again and created a second Authorization and Settlement.
"""

import uuid

import pytest

from app.services import processor_event_service
from tests.helpers import (
    ON_SQLITE,
    POSTGRES_ONLY_REASON,
    hold_until_both_arrive,
    record_and_researcher,
    row_counts,
    run_twice_concurrently,
)
from tests.signing import CARD_AUTH, post_card_auth, post_signed, signed

WRITES = ("authorizations", "settlements", "transactions")


def new_event() -> dict:
    return {"event_id": f"evt_{uuid.uuid4().hex[:12]}", **CARD_AUTH}


def authorizations() -> int:
    return row_counts("authorizations")["authorizations"]


def test_replayed_card_auth_charges_once_and_returns_the_original(client):
    body = new_event()
    before = row_counts(*WRITES)

    first = post_card_auth(client, body)
    replay = post_card_auth(client, body)  # same body, freshly signed: still inside the window

    assert first.status_code == 200, first.text
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()
    after = row_counts(*WRITES)
    assert after["authorizations"] == before["authorizations"] + 1
    assert after["settlements"] == before["settlements"] + 1
    assert after["transactions"] == before["transactions"] + 4
    assert client.get("/reconciliation").json()["discrepancies"] == []


def test_replay_of_the_exact_captured_request_charges_once(client):
    """Byte-for-byte replay: same body, same signature header."""
    raw, headers = signed(new_event())
    before = authorizations()
    first = client.post("/webhooks/card-auth", content=raw, headers=headers)
    replay = client.post("/webhooks/card-auth", content=raw, headers=headers)
    assert first.status_code == replay.status_code == 200
    assert replay.json()["authorization_id"] == first.json()["authorization_id"]
    assert authorizations() == before + 1


def test_two_different_events_are_two_purchases(client):
    before = authorizations()
    assert post_card_auth(client, new_event()).status_code == 200
    assert post_card_auth(client, new_event()).status_code == 200
    assert authorizations() == before + 2


def test_card_auth_requires_an_event_id(client):
    before = authorizations()
    assert post_signed(client, "/webhooks/card-auth", CARD_AUTH).status_code == 422
    assert authorizations() == before


def test_a_failed_event_does_not_burn_its_event_id(client):
    body = {**new_event(), "record_id": "NOPE-0000"}
    assert post_card_auth(client, body).status_code == 400
    assert post_card_auth(client, {**body, "record_id": "CENSUS-1880-004"}).status_code == 200


def test_card_auth_and_processor_event_ids_do_not_collide(client):
    """Same id on both webhooks: each is claimed in its own namespace."""
    shared = f"evt_{uuid.uuid4().hex[:12]}"
    assert post_card_auth(client, {**CARD_AUTH, "event_id": shared}).status_code == 200
    record, researcher = record_and_researcher(client)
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


@pytest.mark.skipif(ON_SQLITE, reason=POSTGRES_ONLY_REASON)
def test_concurrent_deliveries_of_one_event_charge_once(client, monkeypatch):
    body = new_event()
    before = authorizations()
    hold_until_both_arrive(monkeypatch, processor_event_service, "claim_event")

    statuses = run_twice_concurrently(lambda: post_card_auth(client, body).status_code)

    # One charges; the other either saw the stored result (200) or the claim in flight (409).
    assert 200 in statuses and set(statuses) <= {200, 409}, statuses
    assert authorizations() == before + 1


def test_processor_event_ids_cannot_enter_the_card_auth_namespace(client):
    """Otherwise a processor event 'card-auth:evt_1' would block card-auth event 'evt_1' forever."""
    envelope = {
        "event_id": "card-auth:evt_squat",
        "event_type": "authorization.declined",
        "occurred_at": "2026-12-05T18:00:00+00:00",
        "data": {"authorization_id": "auth_x", "decline_reason": "x"},
    }
    response = post_signed(client, "/webhooks/processor-events", envelope)
    assert response.status_code == 400
    assert response.json()["detail"]["error"]["code"] == "malformed_payload"  # refused before any claim
    assert row_counts("processed_webhook_events")["processed_webhook_events"] == 0
    assert post_card_auth(client, {**CARD_AUTH, "event_id": "evt_squat"}).status_code == 200
