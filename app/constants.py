"""Well-known ApiClient names, shared between seed_data.py (which creates them)
and the services that need to look one up (e.g. to attribute a webhook-originated
authorization to the "processor-webhook" system actor)."""

INTERNAL_ADMIN_CLIENT_NAME = "internal-admin"
PROCESSOR_WEBHOOK_CLIENT_NAME = "processor-webhook"
# api_key_hash of a client created by migration d4e9a7c1f2b8, which has no key
# yet: not a SHA-256, so nothing authenticates as it. Startup sets the real key.
UNSET_KEY_HASH_PREFIX = "unset-"
# The read-only MCP server (mcp_server/) calls the API with this client's key,
# so anything it does is attributed to it and never to internal-admin.
MCP_AGENT_CLIENT_NAME = "mcp-agent"


# The MCP server's write tools (prepare/confirm purchase, refund) call the API
# with this client's key, and only when ENABLE_MCP_WRITES is on. Kept separate
# from mcp-agent so the read-only client stays exactly as it was.
MCP_AGENT_WRITER_CLIENT_NAME = "mcp-agent-writer"

# The only non-GET routes mcp-agent-writer may call, as (method, route template).
MCP_WRITER_ALLOWED_ROUTES = frozenset(
    {
        ("POST", "/purchase"),
        ("POST", "/purchases/{authorization_id}/refund"),
    }
)

# Clients that may make any non-GET request. Write access is deny-by-default:
# a client in neither this set nor CLIENT_WRITE_ALLOWLISTS is read-only, so a
# new client nobody remembered to configure can't write (validation finding 4,
# 6 Dec 2026). processor-webhook is absent on purpose: it never authenticates
# with a key (webhooks use their HMAC signature).
UNRESTRICTED_WRITE_CLIENTS = frozenset({INTERNAL_ADMIN_CLIENT_NAME})

# Restricted clients and the non-GET routes each may call; enforced by
# require_api_key through auth_service.write_denial. An empty set means
# read-only, so a leaked mcp-agent key can read but never write, whatever tools
# the MCP server exposes.
CLIENT_WRITE_ALLOWLISTS: dict[str, frozenset[tuple[str, str]]] = {
    MCP_AGENT_CLIENT_NAME: frozenset(),
    MCP_AGENT_WRITER_CLIENT_NAME: MCP_WRITER_ALLOWED_ROUTES,
}

# /webhooks/card-auth claims "card-auth:<event_id>" in processed_webhook_events,
# the table /processor-events claims raw event_ids in. ProcessorEventEnvelope
# refuses event_ids with this prefix, so the two can never collide.
CARD_AUTH_EVENT_KEY_PREFIX = "card-auth:"
