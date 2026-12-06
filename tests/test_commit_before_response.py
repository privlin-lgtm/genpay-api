"""
Regression for validation finding 1 (6 Dec 2026): get_db() committed *after*
the response was sent, because a yield dependency's exit code defaults to
FastAPI's "request" scope. A commit that failed (dropped connection,
serialization error) still left the client holding a 200 and a receipt for a
purchase that was never saved. With scope="function" the commit runs before
the response goes out, so a failed commit becomes a 500 instead.
"""

from collections.abc import Iterator

from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.database.db import get_db
from app.main import app
from tests.helpers import record_and_researcher


class CommitFails(Exception):
    pass




def test_failed_commit_on_purchase_is_not_reported_as_success(client):
    record, researcher = record_and_researcher(client)
    real_override = app.dependency_overrides[get_db]

    # The override mirrors get_db's try/commit/except/rollback shape so the
    # failure surfaces from the commit itself.
    def override() -> Iterator[Session]:
        gen = real_override()
        db = next(gen)
        try:
            yield db
            raise CommitFails("simulated commit failure")
        except Exception:
            db.rollback()
            raise
        finally:
            gen.close()

    app.dependency_overrides[get_db] = override
    try:
        with TestClient(app, raise_server_exceptions=False) as failing:
            resp = failing.post(
                "/purchase",
                json={"research_record_id": record["id"], "user_id": researcher["id"]},
                headers={**client.headers, "Idempotency-Key": "commit-fails-key"},
            )
    finally:
        app.dependency_overrides[get_db] = real_override

    assert resp.status_code == 500, f"a purchase that wasn't saved was answered {resp.status_code}: {resp.text}"

    # And nothing was saved: the same key now starts a fresh purchase.
    retry = client.post(
        "/purchase",
        json={"research_record_id": record["id"], "user_id": researcher["id"]},
        headers={"Idempotency-Key": "commit-fails-key"},
    )
    assert retry.status_code == 200


def _get_db_dependants(dependant: Dependant) -> Iterator[Dependant]:
    for sub in dependant.dependencies:
        if sub.call is get_db:
            yield sub
        yield from _get_db_dependants(sub)


def _api_routes(routes: list) -> Iterator[APIRoute]:
    # FastAPI 0.141 wraps each included router; walk into the original.
    for route in routes:
        if isinstance(route, APIRoute):
            yield route
        elif (inner := getattr(route, "original_router", None)) is not None:
            yield from _api_routes(inner.routes)


def test_every_route_commits_before_the_response():
    """Every Depends(get_db) must be scope="function"; one left at the default
    would also split the request into two sessions (the cache key includes scope)."""
    checked = 0
    for route in _api_routes(app.routes):
        for dep in _get_db_dependants(route.dependant):
            checked += 1
            assert dep.scope == "function", (
                f"{route.path}: take the session as db: DbSession (app/api/deps.py) so the "
                "commit happens before the response is sent (validation finding 1)"
            )
    assert checked > 0
