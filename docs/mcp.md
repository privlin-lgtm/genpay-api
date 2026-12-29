# MCP server

`mcp_server/` exposes GenPay to Claude and other MCP clients as eight
read-only tools, plus three write tools that are off by default (see
[Write tools](#write-tools)). It is a thin HTTP client of the running API: each tool is one
`GET` against a route the API already has, sent with the `mcp-agent` API key.
It never imports `app`, so it can't bypass auth, the
api → services → repositories layering, or `get_db()`'s one-commit-per-request
rule. `tests/test_architecture.py::test_http_only_packages_never_import_app`
fails the build if that ever changes.

Built on the official Python SDK, `mcp==2.3.0` (`MCPServer`, stateless
streamable HTTP).

## Tools

| Tool | Route | Inputs |
|---|---|---|
| `list_records` | `GET /records` | `limit` 1-200 (default 50), `offset` |
| `get_record` | `GET /records/{record_id}` | `record_id` |
| `list_archives` | `GET /archives` | `limit`, `offset` |
| `list_accounts` | `GET /accounts` | `limit`, `offset` |
| `get_account` | `GET /accounts/{account_id}` | `account_id` |
| `list_ledger_transactions` | `GET /ledger` | optional `account_id`, `limit`, `offset` |
| `get_purchase` | `GET /purchases/{authorization_id}` | `authorization_id` |
| `run_reconciliation` | `GET /reconciliation` | none |

Every tool carries `readOnlyHint=true`, `destructiveHint=false`,
`idempotentHint=true`, `openWorldHint=false`, and publishes an output schema.
Money is integer cents, exactly as the API returns it. Inputs are validated
before any HTTP call (`limit=201` never reaches the API).

Not exposed, on purpose: the webhook routes (`/webhooks/*`, the processor's
signed path, not a client action), and every write route other than the two
the write tools use.

## Running it

```bash
uvicorn app.main:app                                   # the API, on :8000
GENPAY_MCP_API_KEY=change-me-mcp python -m mcp_server  # MCP over HTTP on 127.0.0.1:8001/mcp
GENPAY_MCP_API_KEY=change-me-mcp python -m mcp_server --stdio   # or over stdio
```

| Env var | Default | |
|---|---|---|
| `GENPAY_MCP_API_KEY` | (required) | The `mcp-agent` client's key; the server refuses to start without it |
| `GENPAY_API_URL` | `http://127.0.0.1:8000` | Where the API runs |
| `GENPAY_MCP_TIMEOUT_SECONDS` | `10` | Per-request timeout to the API |

Add it to Claude Code:

```bash
claude mcp add --transport http genpay http://127.0.0.1:8001/mcp
```

The HTTP transport is stateless (no session kept between requests, so any
instance can serve any call) and keeps the SDK's DNS-rebinding protection: a
request whose `Host` header isn't the server's own is refused with 421.

The MCP endpoint has no authentication of its own yet, so it binds to
127.0.0.1 by default and refuses a non-loopback `--host` unless you pass
`--allow-remote`, which only makes sense behind your own auth proxy.

## Auth

The API seeds a dedicated `mcp-agent` `ApiClient`, keyed by `MCP_AGENT_API_KEY`
(dev default `change-me-mcp`; startup refuses it unless `ENV` is `development`, or unset on SQLite). The
server never holds the `internal-admin` key. A database seeded before this
client existed gets it on the next API startup.

Read-only is enforced twice. The server only registers GET tools, and the API
itself refuses the `mcp-agent` key on any non-GET request with 403
(`CLIENT_WRITE_ALLOWLISTS` in `app/constants.py`, checked in `require_api_key`).
So a leaked `mcp-agent` key can read the ledger but never write to it.

Rotating `MCP_AGENT_API_KEY` takes effect on the next API startup: the stored
hash is updated and the old key stops working. Startup also refuses to run if
`MCP_AGENT_API_KEY` equals `INTERNAL_API_KEY`.

## Write tools

Off unless **both** flags are on. Either one alone does nothing useful:

| Side | Flag (default `false`) | What it does |
|---|---|---|
| API | `ENABLE_MCP_WRITES` | Seeds the `mcp-agent-writer` client with key `MCP_AGENT_WRITER_API_KEY` (dev default `change-me-mcp-writer`, refused unless `ENV` is `development`, or unset on SQLite, while the flag is on, and must differ from the other two keys). Off: the client is never seeded, a leftover one is deactivated on the next startup, and `require_api_key` refuses its writes at request time anyway. |
| MCP server | `GENPAY_MCP_ENABLE_WRITES` | Registers the three tools below. Off: they aren't registered, so they don't appear in `list_tools`. On: `GENPAY_MCP_WRITER_API_KEY` and a `GENPAY_MCP_TOKEN_SECRET` of 32+ characters are required, or the server refuses to start. |

`mcp-agent-writer` may read, plus exactly `POST /purchase` and
`POST /purchases/{authorization_id}/refund` (matched by route template, in
`MCP_WRITER_ALLOWED_ROUTES`, `app/constants.py`). Every other write, including
`POST /users`, `/records` and `/archives`, is `403`. It has no way into
`/webhooks/*`, which take a signature, not an API key. `mcp-agent` stays
read-only, unchanged. Purchases and refunds made by the tools are stamped
`created_by_client_id` / `reversed_by_client_id` = `mcp-agent-writer`.

| Tool | Does | Annotations |
|---|---|---|
| `prepare_purchase(user_id, record_id)` | Reads the user and `GET /records/{id}/quote`; returns the price, the 70/20/10 split settlement would post, and a `confirm_token`. Writes nothing. | `readOnlyHint` |
| `confirm_purchase(confirm_token)` | Verifies the token's signature, then `POST /purchase` with the token's user, record, `Idempotency-Key` and `expected_price_cents`. The API returns a purchase already made with that key first, so a retry always gets the original, even after the price changed or the token expired; otherwise it refuses a changed price (400, nothing charged). An expired token is sent with `Idempotency-Replay-Only: true`, so it can only fetch an earlier purchase, never start one. | `destructiveHint`, `idempotentHint` |
| `refund_purchase(authorization_id, reason?)` | `POST /purchases/{id}/refund`. A second refund is a tool error from the API's 400. | `destructiveHint`, `idempotentHint` |

No tool takes an amount: the API always charges the record's stored price.
Each write tool's description tells the model to get the user's explicit yes
first.

**The confirm token.** `v1.<base64url JSON>.<base64url HMAC-SHA256>`, signed
with `GENPAY_MCP_TOKEN_SECRET`, over the user, the record, the quoted price, a
fresh `Idempotency-Key` and an expiry 15 minutes out
(`mcp_server/confirm_token.py`). The signature is checked in constant time
before the payload is parsed. A tampered or foreign token is refused before any
`POST` is sent; an expired one only gets a replay-only lookup. Reusing a token
reuses its key, so a retried confirm returns the original purchase; if the first
confirm is still in flight the API answers 409 and the tool says "call
confirm_purchase again with the same confirm_token". The token secret lives only in the MCP server; the API never
sees it.

Running with writes on (dev defaults):

```bash
ENABLE_MCP_WRITES=true uvicorn app.main:app
GENPAY_MCP_API_KEY=change-me-mcp \
GENPAY_MCP_ENABLE_WRITES=true \
GENPAY_MCP_WRITER_API_KEY=change-me-mcp-writer \
GENPAY_MCP_TOKEN_SECRET="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')" \
python -m mcp_server
```

## Errors

Failures come back to the model as tool errors it can act on: "Record not
found", "GenPay rejected the MCP server's API key; check GENPAY_MCP_API_KEY",
"Could not reach the GenPay API". The API key never appears in an error.

## Tests

`tests/test_mcp_server.py` drives the server through the SDK's own `Client`,
with the suite's `TestClient` as the server's HTTP client, so every call goes
through the real routes, auth and database (SQLite and Postgres in CI). It
covers the tool surface and annotations, each tool's route and parameters,
an end-to-end purchase-to-reconciliation story, the stateless HTTP transport,
error handling, the `mcp-agent` identity, config, seeding and the production
guard. `tests/test_mcp_write_tools.py` does the same for the write tools: flag
off/on, annotations, no amount inputs, prepare writing nothing, a double confirm
buying once, tampered/foreign tokens refused with no `POST /purchase` sent,
expired and price-changed confirms charging nothing, a retry after a lost answer
returning the original even once the price changed or the token expired, an
in-flight confirm, concurrent confirms (Postgres), a
double refund, and an end-to-end prepare, confirm, refund, reconcile.
`tests/test_mcp_writer_client.py` covers the API side: the flag, seeding and the
writer's allowlist.
