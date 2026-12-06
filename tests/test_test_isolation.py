"""
Regression for validation finding 5 (6 Dec 2026): the `client` fixture runs
the app's lifespan, which ran create_all and seed against settings.database_url,
the developer's real database. `pytest` then `alembic upgrade head` on that URL
failed with "table idempotency_keys already exists". conftest now points the
app at a throwaway in-memory database before the app is imported.
"""

from app.database import db as app_db


def test_the_app_engine_is_a_throwaway_in_memory_database(client):
    assert client.get("/health").status_code == 200
    assert str(app_db.engine.url) == "sqlite://", f"tests use the configured database: {app_db.engine.url}"
