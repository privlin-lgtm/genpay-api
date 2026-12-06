from sqlalchemy.orm import Session

from app.config import settings
from app.constants import CLIENT_WRITE_ALLOWLISTS, MCP_AGENT_WRITER_CLIENT_NAME, UNRESTRICTED_WRITE_CLIENTS
from app.models.api_client import ApiClient
from app.repositories import api_client_repository


def authenticate(db: Session, raw_key: str) -> ApiClient | None:
    """Return the active ApiClient whose key hash matches raw_key, or None."""
    client = api_client_repository.get_by_key(db, raw_key)
    if client is None or not client.is_active:
        return None
    return client


def write_denial(client: ApiClient, method: str, route_path: str | None) -> str | None:
    """
    Why `client` may not make this non-GET request, or None if it may.

    route_path is the matched route's template ("/purchases/{authorization_id}/refund"),
    not the raw URL, so an id can't be used to sneak a different route past an
    allowlist. mcp-agent-writer is also checked against ENABLE_MCP_WRITES here, at
    request time, so turning the flag off stops it at once; deactivating its row
    at the next startup (seed_data) is the second layer.
    """
    if client.name in UNRESTRICTED_WRITE_CLIENTS:
        return None
    # Deny by default: a client with no allowlist entry gets the empty set (read-only).
    allowed = CLIENT_WRITE_ALLOWLISTS.get(client.name, frozenset())
    if client.name == MCP_AGENT_WRITER_CLIENT_NAME and not settings.enable_mcp_writes:
        return "MCP writes are disabled on this API (ENABLE_MCP_WRITES is off)"
    if (method, route_path) in allowed:
        return None
    if not allowed:
        return "This API key is read-only"
    routes = " and ".join(f"{m} {p}" for m, p in sorted(allowed))
    return f"This API key may only call {routes}"
