from sqlalchemy.orm import Session

from app.config import settings
from app.constants import MCP_AGENT_WRITER_CLIENT_NAME, MCP_WRITER_ALLOWED_ROUTES, READ_ONLY_CLIENT_NAMES
from app.models.api_client import ApiClient
from app.repositories import api_client_repository


def authenticate(db: Session, raw_key: str) -> ApiClient | None:
    """Return the active ApiClient whose key hash matches raw_key, or None."""
    client = api_client_repository.get_by_key(db, raw_key)
    if client is None or not client.is_active:
        return None
    return client


def is_read_only(client: ApiClient) -> bool:
    """True for clients that may only read (see READ_ONLY_CLIENT_NAMES)."""
    return client.name in READ_ONLY_CLIENT_NAMES


def write_denial(client: ApiClient, method: str, route_path: str | None) -> str | None:
    """
    Why `client` may not make this non-GET request, or None if it may.

    route_path is the matched route's template ("/purchases/{authorization_id}/refund"),
    not the raw URL, so an id can't be used to sneak a different route past the
    allowlist. mcp-agent-writer is checked against ENABLE_MCP_WRITES at request
    time, not just at seed time, so turning the flag off stops it at once even
    if its row is still active.
    """
    if is_read_only(client):
        return "This API key is read-only"
    if client.name == MCP_AGENT_WRITER_CLIENT_NAME:
        if not settings.enable_mcp_writes:
            return "MCP writes are disabled on this API (ENABLE_MCP_WRITES is off)"
        if (method, route_path) not in MCP_WRITER_ALLOWED_ROUTES:
            return "This API key may only call POST /purchase and POST /purchases/{id}/refund"
    return None
