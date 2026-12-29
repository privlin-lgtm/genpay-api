# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

GenPay-API is a FastAPI Banking-as-a-Service backend built around a genealogy
records marketplace (researchers buy access to digitized census records;
proceeds split between an archive, a transcriptionist, and the platform). The
scenario is a vehicle — the actual point is getting the hard parts of a real
payment system right: a double-entry ledger, an async multi-stage card-auth
state machine, signed/idempotent webhooks, and revenue-split math proven to
never lose a cent to rounding.

Background on why specific design decisions were made — including bugs found
along the way — is in [docs/incidents.md](docs/incidents.md),
[docs/architecture.md](docs/architecture.md), and
[docs/payment-flow.md](docs/payment-flow.md). Full endpoint reference:
[docs/api-spec.md](docs/api-spec.md).

## Commands

```bash
# Run the app (seeds demo data on startup)
uvicorn app.main:app --reload

# Tests
pytest                              # healthy: 250 passed, 3 skipped (Postgres-only concurrency tests), ~9s

# Lint / type-check / architecture contracts (all run in CI)
ruff check app/ tests/ alembic/ mcp_server/   # healthy: "All checks passed!"
mypy app/ mcp_server/                         # healthy: "Success: no issues found"
lint-imports                        # healthy: "Contracts: 3 kept, 0 broken."

# Migrations
alembic upgrade head                              # apply all migrations
alembic revision --autogenerate -m "description"  # generate one after model changes
alembic check                                      # CI gate. healthy: "No new upgrade operations detected."
# alembic check needs `upgrade head` on the same DATABASE_URL first, or it fails
# with "Target database is not up to date" (CI uses a fresh SQLite file for both).

# Test against real Postgres locally (CI also runs the full suite against Postgres 16)
docker compose up -d
TEST_DATABASE_URL=postgresql+psycopg://genpay:genpay@localhost:5433/genpay pytest
```

Every internal route requires `x-api-key: change-me` (dev default, resolved
via `app/api/deps.py::require_api_key`); `GET /records` and `GET /archives`
are the only public routes. Interactive docs at `/docs` once running.

## Limits

- Merging is Paul's call: never merge a pull request or turn on auto-merge.
- Never push to `master`. Merge commits only, no force-push or rebase.
- Never read `.env` files.

## Architecture

Strict layering: `app/api/` → `app/services/` → `app/repositories/` → DB.
`api` never imports `repositories` directly; `services` never construct raw
SQL; repositories are the only layer that touches a DB session. Enforced,
not just convention: `lint-imports` checks the import contracts in
`pyproject.toml` (`[tool.importlinter]`), and
`tests/test_architecture.py` checks what import-linter can't (no
`sqlalchemy.text`/`.execute()` in api or services, no `.commit()` outside
`get_db()` and startup seeding, and `mcp_server/` never imports `app.*`). When
one fails, its message states the rule and the reason: fix the code, don't
loosen the contract.

### MCP server (`mcp_server/`)

MCP server (8 read-only tools, plus 3 write tools off by default; `mcp==2.3.0` `MCPServer`, stateless streamable
HTTP or `--stdio`): `GENPAY_MCP_API_KEY=change-me-mcp python -m mcp_server`.
It is an HTTP client of the API and must never import `app` (enforced by
`tests/test_architecture.py`); give it its own Pydantic output models in
`mcp_server/models.py` rather than reusing `app.schemas`. It authenticates as
the seeded `mcp-agent` client (`MCP_AGENT_API_KEY`). Raise
`mcp.server.mcpserver.exceptions.ToolError` for anything the model should
read: any other exception reaches it only as "Error executing tool". The write
tools (`prepare_purchase`, `confirm_purchase`, `refund_purchase`) are registered
only with `GENPAY_MCP_ENABLE_WRITES` on, call the API as `mcp-agent-writer`,
and never take an amount. No webhook tools. See [docs/mcp.md](docs/mcp.md).

### Transaction boundary

`app/database/db.py::get_db()` is the **only** place that commits — one
transaction per request. Repositories only call `flush()`, never `commit()`.
Any exception anywhere during a request (including a deliberate
`HTTPException`) rolls back everything written so far, so a purchase or
ledger posting can never be left half-applied. Keep this pattern when adding
new write paths: services/repositories flush, `get_db()` commits. Routes take
the session as `db: DbSession` (`app/api/deps.py`), never a bare
`Depends(get_db)`: FastAPI's default scope commits only after the response is
sent, so a failed commit would still answer 200
(`tests/test_commit_before_response.py` checks every route).

To let one insert fail without losing the request's earlier writes, wrap it in
`db.begin_nested()` (a SAVEPOINT), as both claims do. On SQLite that only works
because `app/database/db.py::create_db_engine` emits `BEGIN` itself (pysqlite
doesn't before a SAVEPOINT; incident 3) and makes it `BEGIN IMMEDIATE` (so two
read-then-write requests on a file database wait instead of deadlocking). Build
every engine with that function; the exceptions are `alembic/env.py` (DDL only)
and `tests/test_ledger_account_repository.py`, whose comment says why.

### Double-entry ledger

Every `LedgerAccount` (one per user, one per archive, one platform account)
is only ever touched through `Transaction` rows tied to a `Settlement`.
Balances are never set directly — `ledger_account_repository` updates them
via a single atomic `balance = balance + delta` SQL `UPDATE` (not a
read-modify-write) to avoid a lost-update race under concurrent writers.
`ledger_service.post_entries` refuses to post any set of entries where debits
don't equal credits.

### Revenue split (`app/services/revenue_split.py`)

70% archive / 20% transcriptionist / 10% platform by default, in basis
points via `ARCHIVE_SHARE_BPS` / `TRANSCRIPTIONIST_SHARE_BPS` /
`PLATFORM_SHARE_BPS` (must sum to 10000). Uses integer basis-point math plus
the largest-remainder method — never floats — so the three shares always sum
exactly to the total, including cent amounts that don't divide evenly. If you
touch this file, keep the parametrized sweep in
`tests/test_revenue_split.py` passing across all amounts, not just typical
ones.

### Authorization lifecycle / webhooks

`POST /webhooks/processor-events` models card authorization as a state
machine (`pending → authorized/declined → settled`), the same shape a real
issuer integration has. `POST /purchase` is a simplified synchronous path
that authorizes and settles in one call; both converge on
`payment_service.settle_authorization` so revenue-split/ledger logic is never
duplicated.

Every webhook request (`/processor-events` and `/webhooks/card-auth`; the
latter claims `card-auth:<event_id>` and replays its stored response to a
duplicate instead of answering "ignored"):
1. Verifies `X-GenPay-Signature: t=<unix_ts>,v1=<hmac-sha256>` in constant
   time via `app/security/webhook_signature.py`, rejecting anything older
   than 5 minutes.
2. Claims `event_id` via an atomic insert *before* running the handler — the
   insert's unique-constraint failure is the concurrency guard, not a
   separate check-then-act.
3. Runs the handler inside the same transaction the claim lives in, so a
   failed attempt doesn't permanently burn the `event_id` for a retry.

`POST /purchase` similarly requires an `Idempotency-Key` header, claimed
before processing (same before-not-after pattern), so a retried request
returns the original result instead of creating a duplicate purchase. The key
is scoped to `(client_id, key)` and bound to a SHA-256 of the request body, so
reusing it for a different request is 422, not the first purchase.

### Auth

`require_api_key` (`app/api/deps.py`) looks up the caller by key hash (not a
single shared secret compared directly), returning the resolved `ApiClient`
so routes can stamp an actor (e.g. `Authorization.created_by_client_id`). A
missing key returns 401, not FastAPI's default 422, since a missing key is
an auth failure, not a malformed request. Three `ApiClient`s are seeded:
`internal-admin` (key = `INTERNAL_API_KEY`, i.e. `change-me` in dev — every
existing curl example/test still works unchanged) and `processor-webhook`, a
system actor attributed to authorizations created via the signed webhook
path (which never has an X-API-Key of its own to look up), and `mcp-agent`
(key = `MCP_AGENT_API_KEY`, `change-me-mcp` in dev), the MCP server's
identity. All three are checked on every startup, separately from the demo
seed, so an already-seeded or upgraded database still gets them, and a changed
`INTERNAL_API_KEY` or `MCP_AGENT_API_KEY` replaces the old key at once.
`mcp-agent` is read-only at the API: `require_api_key` returns 403 for any
non-GET request (its entry in `CLIENT_WRITE_ALLOWLISTS` is empty). A fourth,
`mcp-agent-writer` (`MCP_AGENT_WRITER_API_KEY`), exists only while
`ENABLE_MCP_WRITES` is on (default off) and may write only to
`MCP_WRITER_ALLOWED_ROUTES` (`POST /purchase`, the refund). Write access is
deny-by-default: only `UNRESTRICTED_WRITE_CLIENTS` (`internal-admin`) may write
anywhere, a client in `CLIENT_WRITE_ALLOWLISTS` only to its listed routes, and
any other client is read-only; see `auth_service.write_denial`.

### Refunds

`payment_service.refund_settlement` fully reverses a settled purchase: posts
a new transaction set with each original entry's type flipped (same account,
same amount), which nets every affected balance back to pre-purchase. The
*original* transactions are never mutated — only flagged
`TransactionStatus.reversed` for display — so the ledger stays append-only;
what actually undoes the balance is the new offsetting entries, not a change
to history. `POST /purchases/{id}/refund` exposes this; unlike `/purchase` it
doesn't need an idempotency key, because the settlement's own state machine
(`settled -> reversed`) already makes a retry return 400 instead of
double-refunding. Concurrent refunds are stopped by the settlement row lock
(`get_by_authorization_for_update`) and the conditional `UPDATE ... WHERE
status = 'settled'` in `settlement_repository.mark_reversed`, done before any
entry is posted; keep both.

### Reconciliation

`app/services/reconciliation_service.py::reconcile_all` independently
verifies every `LedgerAccount.balance_cents` still equals the sum of its
transaction history — the invariant `adjust_balance`'s atomic `UPDATE` is
supposed to guarantee at write time, checked again after the fact. Both
`posted` and `reversed` transactions count toward the sum (both had their
effect actually applied via `adjust_balance` when created — `reversed` is a
display flag, not an exclusion). If you touch this function, keep `reversed`
rows in the sum, or a refund will silently show up as a false discrepancy.
Exposed via `GET /reconciliation` and `scripts/reconcile.py` (the latter
for cron/scheduled use — see `.github/workflows/reconciliation.yml` for a
runnable example, honestly scoped since this project has no deployed
persistent DB to actually monitor).

### Startup behavior (`app/main.py`)

`Base.metadata.create_all()` runs on startup as a dev convenience so
`uvicorn app.main:app` works with zero setup; it's a no-op against a DB
already at the current schema and cannot express renames/backfills/constraint
changes — real deployments should run `alembic upgrade head` as an explicit
step instead. (So a local `genpay.db` made by an older `create_all` won't pick
up a changed table: delete it, or `alembic stamp` its revision and upgrade.) Unless `ENV` is `development`, or unset on SQLite, startup also refuses to boot if any secret
(`SECRET_KEY`, `WEBHOOK_SIGNING_SECRET`, `INTERNAL_API_KEY`, `MCP_AGENT_API_KEY`,
and `MCP_AGENT_WRITER_API_KEY` while writes are on) is blank or still a `change-me` default.

## Testing conventions

- `TEST_DATABASE_URL` must only ever name a scratch database: each test that
  uses the `client` fixture drops all of the app's tables there, before and after.
- The suite runs against SQLite *and* a real Postgres 16 CI service
  container on purpose: the atomic-balance `UPDATE` and the idempotency
  claim's transaction behavior were reasoned about in terms of Postgres
  semantics that SQLite's single-writer locking doesn't exercise the same
  way. Don't treat "passes on SQLite" as sufficient for changes touching
  concurrency, locking, or the idempotency/webhook-claim paths.
- Tests are organized by what they prove (unit/pure-logic, integration,
  regression-for-a-specific-past-bug, security, concurrency-adjacent), not
  by mirroring file structure 1:1.
