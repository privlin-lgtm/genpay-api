def _purchase(client, idempotency_key: str | None = None, **overrides):
    researcher = next(u for u in client.get("/users").json() if u["role"] == "researcher")
    record = client.get("/records").json()[0]
    payload = {"research_record_id": record["id"], "user_id": researcher["id"], **overrides}
    headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
    return client.post("/purchase", json=payload, headers=headers), record


def test_purchase_without_idempotency_key_header_is_rejected(client):
    client.headers.pop("Idempotency-Key", None)
    researcher = next(u for u in client.get("/users").json() if u["role"] == "researcher")
    record = client.get("/records").json()[0]
    response = client.post(
        "/purchase", json={"research_record_id": record["id"], "user_id": researcher["id"]}
    )
    assert response.status_code == 422  # FastAPI's required-header validation


def test_retrying_the_same_idempotency_key_returns_the_original_result_not_a_second_purchase(client):
    first, record = _purchase(client, idempotency_key="retry-key-1")
    assert first.status_code == 200
    first_result = first.json()

    second, _ = _purchase(client, idempotency_key="retry-key-1")
    assert second.status_code == 200
    assert second.json() == first_result  # byte-for-byte the cached response

    # Only one purchase actually happened: exactly 4 ledger transactions exist,
    # not 8.
    ledger = client.get("/ledger").json()
    assert len(ledger) == 4


def test_different_idempotency_keys_allow_separate_purchases(client):
    researcher = next(u for u in client.get("/users").json() if u["role"] == "researcher")
    archive = client.get("/archives").json()[0]
    record_1 = client.post(
        "/records",
        json={
            "archive_id": archive["id"],
            "record_reference": "REC-A",
            "title": "Record A",
            "price_cents": 500,
        },
    ).json()
    record_2 = client.post(
        "/records",
        json={
            "archive_id": archive["id"],
            "record_reference": "REC-B",
            "title": "Record B",
            "price_cents": 700,
        },
    ).json()

    first = client.post(
        "/purchase",
        json={"research_record_id": record_1["id"], "user_id": researcher["id"]},
        headers={"Idempotency-Key": "key-a"},
    )
    second = client.post(
        "/purchase",
        json={"research_record_id": record_2["id"], "user_id": researcher["id"]},
        headers={"Idempotency-Key": "key-b"},
    )

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["total_cents"] == 500
    assert second.json()["total_cents"] == 700

    ledger = client.get("/ledger").json()
    # 3 postings each (debit researcher, credit archive, credit platform) since
    # neither record has a transcriptionist assigned.
    assert len(ledger) == 6


def test_reusing_a_key_for_a_failed_request_lets_a_corrected_retry_succeed(client):
    researcher = next(u for u in client.get("/users").json() if u["role"] == "researcher")
    record = client.get("/records").json()[0]

    failed = client.post(
        "/purchase",
        json={"research_record_id": "does-not-exist", "user_id": researcher["id"]},
        headers={"Idempotency-Key": "recoverable-key"},
    )
    assert failed.status_code == 400

    # The failed attempt's claim rolled back with the rest of that transaction,
    # so the same key can be reused for a request that actually succeeds.
    retried = client.post(
        "/purchase",
        json={"research_record_id": record["id"], "user_id": researcher["id"]},
        headers={"Idempotency-Key": "recoverable-key"},
    )
    assert retried.status_code == 200


def _purchase_body(client) -> dict:
    from tests.helpers import record_and_researcher

    record, researcher = record_and_researcher(client)
    return {"research_record_id": record["id"], "user_id": researcher["id"]}


def test_replay_only_returns_a_completed_purchase(client):
    body = _purchase_body(client)
    first = client.post("/purchase", json=body, headers={"Idempotency-Key": "replay-me"})
    replay = client.post(
        "/purchase", json=body, headers={"Idempotency-Key": "replay-me", "Idempotency-Replay-Only": "true"}
    )
    assert replay.status_code == 200
    assert replay.json() == first.json()


def test_replay_only_never_starts_a_purchase(client):
    from tests.helpers import row_counts

    before = row_counts("authorizations", "idempotency_keys")
    response = client.post(
        "/purchase",
        json=_purchase_body(client),
        headers={"Idempotency-Key": "never-used", "Idempotency-Replay-Only": "true"},
    )
    assert response.status_code == 404
    assert row_counts("authorizations", "idempotency_keys") == before


def test_replay_only_on_an_in_flight_key_is_409(client):
    from app.constants import INTERNAL_ADMIN_CLIENT_NAME
    from app.repositories import idempotency_key_repository
    from app.schemas.purchase import PurchaseRequest
    from app.services.idempotency_service import fingerprint
    from tests.helpers import client_id, db_session

    body = _purchase_body(client)
    admin_id = client_id(INTERNAL_ADMIN_CLIENT_NAME)
    with db_session() as db:
        assert idempotency_key_repository.try_claim(db, admin_id, "in-flight", fingerprint(PurchaseRequest(**body)))
        db.commit()
    response = client.post(
        "/purchase",
        json=body,
        headers={"Idempotency-Key": "in-flight", "Idempotency-Replay-Only": "true"},
    )
    assert response.status_code == 409


# --- validation finding 3 (6 Dec 2026): a key belongs to one caller and one request ---


def _second_record(client) -> dict:
    archive = client.get("/archives").json()[0]
    return client.post(
        "/records",
        json={"archive_id": archive["id"], "record_reference": "REC-OTHER", "title": "Other", "price_cents": 700},
    ).json()


def test_reusing_a_key_for_a_different_purchase_is_422_not_the_first_purchase(client):
    first, record = _purchase(client, idempotency_key="reused-key")
    assert first.status_code == 200
    other = _second_record(client)

    second, _ = _purchase(client, idempotency_key="reused-key", research_record_id=other["id"])

    assert second.status_code == 422, f"got {second.status_code}: {second.text}"
    assert "different request" in second.json()["detail"]
    assert len(client.get("/ledger").json()) == 4  # still only the first purchase


def test_changing_only_expected_price_under_the_same_key_is_also_a_different_request(client):
    first, record = _purchase(client, idempotency_key="price-key")
    assert first.status_code == 200
    second, _ = _purchase(client, idempotency_key="price-key", expected_price_cents=record["price_cents"] + 1)
    assert second.status_code == 422


def test_a_key_is_scoped_to_its_caller(client, monkeypatch):
    """Another client using the same key neither sees the first client's purchase nor is blocked by it."""
    from tests.helpers import WRITER, enable_writes

    enable_writes(monkeypatch)
    first, _ = _purchase(client, idempotency_key="shared-key")
    assert first.status_code == 200

    other = client.post(
        "/purchase",
        json=_purchase_body(client),
        headers={**WRITER, "Idempotency-Key": "shared-key"},
    )

    assert other.status_code == 200, other.text
    assert other.json()["authorization_id"] != first.json()["authorization_id"]
    assert len(client.get("/ledger").json()) == 8  # two real purchases


def test_a_lost_claim_whose_winner_rolled_back_retries_instead_of_409(client, monkeypatch):
    """If the request that beat us to the key rolled back, the key is free: claim it, don't answer 409."""
    from app.repositories import idempotency_key_repository

    real_claim = idempotency_key_repository.try_claim
    calls = []

    def lose_first(*args, **kwargs):
        calls.append(1)
        return False if len(calls) == 1 else real_claim(*args, **kwargs)

    monkeypatch.setattr(idempotency_key_repository, "try_claim", lose_first)
    response = client.post("/purchase", json=_purchase_body(client), headers={"Idempotency-Key": "winner-rolled-back"})

    assert response.status_code == 200, response.text
    assert len(calls) == 2


def test_a_key_stored_before_request_fingerprints_still_replays(client):
    """
    Rows carried over by migration d4e9a7c1f2b8 have no fingerprint (request_hash
    'legacy'). A retry of that purchase must still get its stored result, not a
    second charge, so a legacy row replays for its client whatever the body.
    """
    from app.constants import INTERNAL_ADMIN_CLIENT_NAME
    from app.models.idempotency_key import IdempotencyKey
    from app.services.idempotency_service import LEGACY_REQUEST_HASH
    from tests.helpers import client_id, db_session

    first = client.post("/purchase", json=_purchase_body(client), headers={"Idempotency-Key": "fresh"})
    admin_id = client_id(INTERNAL_ADMIN_CLIENT_NAME)
    with db_session() as db:
        db.add(
            IdempotencyKey(
                client_id=admin_id, key="from-before", request_hash=LEGACY_REQUEST_HASH, response_body=first.text
            )
        )
        db.commit()

    replay = client.post("/purchase", json=_purchase_body(client), headers={"Idempotency-Key": "from-before"})

    assert replay.status_code == 200
    assert replay.json() == first.json()
    assert len(client.get("/ledger").json()) == 4  # no second purchase
