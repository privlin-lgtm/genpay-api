"""
Shared test helpers: sessions on the test database, row counts, seeded ids,
the MCP client harness, and a two-thread race harness for Postgres-only tests.

(tests/test_council_rules.py keeps its own copies on purpose, so it can run
unchanged against master's app code for the red/green evidence.)
"""

import asyncio
import os
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from typing import Any

import httpx2
from fastapi.testclient import TestClient
from mcp.client import Client
from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import settings
from app.database.db import get_db
from app.database.seed_data import seed
from app.main import app

ON_SQLITE = os.environ.get("TEST_DATABASE_URL", "sqlite:///:memory:").startswith("sqlite")
POSTGRES_ONLY_REASON = "SQLite has a single writer, so two requests can't overlap; runs on Postgres"

WRITER = {"X-API-Key": settings.mcp_agent_writer_api_key}
READER = {"X-API-Key": settings.mcp_agent_api_key}


# --- database ---------------------------------------------------------------------


@contextmanager
def db_session() -> Iterator[Session]:
    """A session on the test database, from the factory requests use. Not committed unless the caller commits."""
    gen = app.dependency_overrides[get_db]()
    db = next(gen)
    try:
        yield db
    finally:
        gen.close()


def row_counts(*tables: str) -> dict[str, int]:
    """Raw-SQL row counts, so the ORM identity map can't mislead (incident 3)."""
    with db_session() as db:
        return {t: db.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar_one() for t in tables}


def client_id(name: str) -> str:
    """The id of the seeded ApiClient called `name` (see app/constants.py)."""
    from app.repositories import api_client_repository

    with db_session() as db:
        client = api_client_repository.get_by_name(db, name)
        assert client is not None, f"no seeded client {name!r}"
        return client.id


def reseed() -> None:
    """Run startup seeding again on the test database (it commits for itself)."""
    with db_session() as db:
        seed(db)


def enable_writes(monkeypatch) -> None:
    monkeypatch.setattr(settings, "enable_mcp_writes", True)
    reseed()


def use_real_secrets(monkeypatch) -> None:
    """Non-default values for every secret the production guard checks."""
    for name in ("secret_key", "webhook_signing_secret", "internal_api_key"):
        monkeypatch.setattr(settings, name, f"real-{name}")
    monkeypatch.setattr(settings, "mcp_agent_api_key", "real-mcp-key")


def record_and_researcher(client) -> tuple[dict, dict]:
    """The seeded record and researcher, as the API returns them."""
    record = client.get("/records").json()[0]
    researcher = next(u for u in client.get("/users").json() if u["role"] == "researcher")
    return record, researcher


# --- MCP ------------------------------------------------------------------------


class Recorder:
    """Records every request the TestClient sends, via an httpx2 event hook."""

    def __init__(self, http: TestClient) -> None:
        self.requests: list[httpx2.Request] = []
        http.event_hooks["request"].append(self.requests.append)

    def posts(self, path: str) -> list[httpx2.Request]:
        return [r for r in self.requests if r.method == "POST" and r.url.path == path]


def call(server: MCPServer, tool: str, args: dict[str, Any] | None = None) -> CallToolResult:
    async def run() -> CallToolResult:
        async with Client(server) as mcp:
            return await mcp.call_tool(tool, args or {})

    return asyncio.run(run())


def list_tools(server: MCPServer) -> list:
    async def run() -> list:
        async with Client(server) as mcp:
            return (await mcp.list_tools()).tools

    return asyncio.run(run())


# --- races ------------------------------------------------------------------------


def hold_until_both_arrive(monkeypatch, target: object, attr: str) -> None:
    """
    Wrap target.attr so the first two callers wait for each other (up to 2 s)
    before calling through. With the code under test serialising correctly, the
    second caller never gets there and the first times out and carries on alone.
    """
    barrier = threading.Barrier(2)
    real = getattr(target, attr)

    def held(*args: Any, **kwargs: Any) -> Any:
        with suppress(threading.BrokenBarrierError):
            barrier.wait(timeout=2)
        return real(*args, **kwargs)

    monkeypatch.setattr(target, attr, held)


def run_twice_concurrently(fn: Callable[[], Any]) -> list[Any]:
    results: list[Any] = []
    lock = threading.Lock()

    def run() -> None:
        result = fn()
        with lock:
            results.append(result)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    return results
