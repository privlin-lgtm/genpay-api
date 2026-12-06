"""
Regression for validation finding 5 (6 Dec 2026): the `client` fixture runs
the app's lifespan, which ran create_all and seed against settings.database_url,
the developer's real database. `pytest` then `alembic upgrade head` on that URL
failed with "table idempotency_keys already exists". The fixture now points the
lifespan at the test engine, so the suite never opens the configured database.
"""

from collections.abc import Iterator

import pytest
from sqlalchemy import event

from app.database import db as app_db


@pytest.fixture()
def configured_db_checkouts() -> Iterator[list[str]]:
    """Every connection checked out from the app's configured (non-test) engine."""
    checkouts: list[str] = []

    def record(*_args: object) -> None:
        checkouts.append(str(app_db.engine.url))

    event.listen(app_db.engine, "checkout", record)
    try:
        yield checkouts
    finally:
        event.remove(app_db.engine, "checkout", record)


# configured_db_checkouts comes first so it is listening before `client` starts the app.
def test_the_suite_never_opens_the_configured_database(configured_db_checkouts, client):
    assert client.get("/health").status_code == 200
    assert client.get("/accounts").status_code == 200
    assert configured_db_checkouts == [], f"tests opened the real database: {configured_db_checkouts[0]}"
