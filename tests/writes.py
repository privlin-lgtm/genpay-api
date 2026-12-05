"""Shared helpers for tests that turn ENABLE_MCP_WRITES on."""

from app.config import settings
from app.database.db import get_db
from app.database.seed_data import seed
from app.main import app


def reseed() -> None:
    """Run startup seeding again on the test database (it commits for itself)."""
    gen = app.dependency_overrides[get_db]()
    db = next(gen)
    try:
        seed(db)
    finally:
        gen.close()


def enable_writes(monkeypatch) -> None:
    monkeypatch.setattr(settings, "enable_mcp_writes", True)
    reseed()


WRITER = {"X-API-Key": settings.mcp_agent_writer_api_key}
READER = {"X-API-Key": settings.mcp_agent_api_key}
