def test_protected_endpoint_rejects_missing_api_key(client):
    client.headers.pop("X-API-Key", None)
    response = client.get("/accounts")
    assert response.status_code == 401


def test_protected_endpoint_rejects_wrong_api_key(client):
    client.headers["X-API-Key"] = "not-the-right-key"
    response = client.get("/accounts")
    assert response.status_code == 401


def test_protected_endpoint_accepts_correct_api_key(client):
    response = client.get("/accounts")
    assert response.status_code == 200


def test_user_creation_requires_api_key(client):
    client.headers.pop("X-API-Key", None)
    response = client.post("/users", json={"name": "X", "email": "x@example.com", "role": "researcher"})
    assert response.status_code == 401


def test_record_catalog_browsing_is_public_no_api_key_needed(client):
    client.headers.pop("X-API-Key", None)
    response = client.get("/records")
    assert response.status_code == 200


def test_archive_creation_requires_api_key_even_though_listing_is_public(client):
    client.headers.pop("X-API-Key", None)
    get_response = client.get("/archives")
    assert get_response.status_code == 200

    post_response = client.post("/archives", json={"name": "New Archive"})
    assert post_response.status_code == 401


# --- validation finding 4 (6 Dec 2026): write access is deny-by-default ---


def test_a_client_missing_from_the_write_allowlists_is_read_only(client):
    """A new client nobody gave write access to can read but not write."""
    from app.repositories import api_client_repository
    from tests.helpers import db_session

    with db_session() as db:
        api_client_repository.create(db, "new-partner", "new-partner-raw-key")
        db.commit()
    partner = {"X-API-Key": "new-partner-raw-key"}

    assert client.get("/users", headers=partner).status_code == 200
    created = client.post(
        "/users", json={"name": "Mallory", "email": "m@example.com", "role": "researcher"}, headers=partner
    )
    assert created.status_code == 403, created.text


def test_internal_admin_is_still_unrestricted(client):
    created = client.post("/users", json={"name": "Ada", "email": "ada@example.com", "role": "researcher"})
    assert created.status_code in (200, 201), created.text
