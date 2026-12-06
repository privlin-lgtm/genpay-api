from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request
from sqlalchemy.orm import Session

from app.database.db import get_db
from app.models.api_client import ApiClient
from app.services import auth_service

__all__ = ["DbSession", "get_db", "require_api_key"]

# The request's session. Every route takes it as `db: DbSession`, never a bare
# Depends(get_db): scope="function" makes get_db commit *before* the response is
# sent, so a failed commit is a 500, not a 200 receipt for unsaved work
# (validation finding 1; tests/test_commit_before_response.py checks every route).
DbSession = Annotated[Session, Depends(get_db, scope="function")]


SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def require_api_key(request: Request, db: DbSession, x_api_key: str | None = Header(default=None)) -> ApiClient:
    """
    Gates internal/financial routes (accounts, ledger, purchases, and every
    write endpoint) behind a per-caller API key, looked up by its hash rather
    than compared against one shared secret. This is intentionally still the
    minimum viable gate — a real deployment wants role scoping too (a
    researcher shouldn't be able to list every other researcher's balance) —
    but distinguishing *which* caller made a request is what makes actor
    attribution on ledger-affecting rows (Authorization.created_by_client_id)
    possible at all; a single shared key can't answer "who did this."

    Returns the resolved ApiClient so routes that need to stamp an actor can
    consume it directly; routes that only need the gate can use this as a
    router-level `dependencies=[Depends(require_api_key)]` and ignore the
    return value — FastAPI caches the dependency per request either way, so
    declaring it both ways in the same request doesn't run the lookup twice.

    The header is optional at the parameter level and checked manually so a
    missing key returns 401 like a wrong one, rather than FastAPI's default 422
    for a missing required header — 422 means "your request is malformed," 401
    means "you're not authenticated," and a missing key is the latter.

    Looking the key up by its hash (rather than comparing candidate keys one at
    a time) means there's no loop whose iteration count could leak which key
    matched, and the hash itself removes the "compare secrets character by
    character" timing concern hmac.compare_digest existed to prevent here.
    """
    if x_api_key is None:
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key")

    client = auth_service.authenticate(db, x_api_key)
    if client is None:
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key")

    # Restricted clients are stopped here, at the API, not just by which tools
    # the MCP server registers: mcp-agent may only read, and mcp-agent-writer
    # may only call its two allowlisted routes, and only with ENABLE_MCP_WRITES
    # on. 403, not 401, because the key is valid, it just isn't allowed to do this.
    if request.method not in SAFE_METHODS:
        route = request.scope.get("route")
        denial = auth_service.write_denial(client, request.method, getattr(route, "path", None))
        if denial is not None:
            raise HTTPException(status_code=403, detail=denial)

    return client
