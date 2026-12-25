# API Specification

Base URL (local): `http://127.0.0.1:8000`. Interactive OpenAPI docs are served at `/docs`.

All request/response bodies are JSON. Amounts are always integer cents (`amount_cents`,
`price_cents`, `balance_cents`). No route lets a caller choose what a purchase costs:
`POST /purchase` and `/webhooks/card-auth` always charge the record's stored
`price_cents`.

## Authentication

Every endpoint except catalog browsing (`GET /records`, `GET /archives`) and the two
webhook endpoints (which use their own mechanisms — see below) requires an
`X-API-Key` header. The key is resolved by its hash against the `ApiClient` table
(`app/repositories/api_client_repository.py`), not compared against one shared
secret — a missing key, a wrong key, and a disabled client's key all return `401`
identically. The seeded dev client's key is `change-me` (`INTERNAL_API_KEY`), which
every example in this doc uses. Changing `INTERNAL_API_KEY` takes effect on the next
startup: the new key works and the old one gets `401`, with no overlap. Startup fails,
changing no key, if the new key is another client's, is blank, has whitespace around it,
or is a public default replacing a real key. Stop instances still on the old setting
first: one that restarts puts the old key back. Mutating financial routes stamp the resolved
client's id onto what they create (`Authorization.created_by_client_id`) — a
webhook-originated purchase is attributed to a distinct seeded system client,
`processor-webhook`, since webhooks authenticate via signature instead; a refund
stamps `Settlement.reversed_by_client_id` the same way.

Two clients are restricted, both checked in `require_api_key` and both refused
with `403` (the key is valid, the request isn't allowed):

- `mcp-agent` (`MCP_AGENT_API_KEY`) may only use `GET`/`HEAD`/`OPTIONS`.
- `mcp-agent-writer` (`MCP_AGENT_WRITER_API_KEY`) exists only while
  `ENABLE_MCP_WRITES=true` (default `false`). It may read, plus exactly
  `POST /purchase` and `POST /purchases/{authorization_id}/refund`; any other write
  is `403`. With the flag off it is never seeded, a leftover one is deactivated, and
  its writes are refused at request time even before that.

Every other active client can do everything an active client can do.

## Pagination

Every list endpoint (`GET /users`, `/archives`, `/records`, `/accounts`, `/ledger`)
accepts `limit` (default 50, max 200) and `offset` (default 0) query params.

---

## Users

### `POST /users`
Create a user and provision their `LedgerAccount`.

Request:
```json
{ "name": "Jane Ancestry", "email": "jane@example.com", "role": "researcher" }
```
`role` is one of `researcher`, `transcriptionist`, `platform_admin`.

Response `201`: the created `UserRead` (`id`, `name`, `email`, `role`, `created_at`).

### `GET /users` / `GET /users/{id}`
List all users / fetch one. `404` if not found.

---

## Archives

### `POST /archives`
Request: `{ "name": "...", "description": "...", "owner_user_id": null }`
Creates the archive and its `LedgerAccount` in one step.

### `GET /archives` / `GET /archives/{id}`
List / fetch one. `404` if not found.

---

## Records

### `POST /records`
Request:
```json
{
  "archive_id": "<archive id>",
  "record_reference": "CENSUS-1880-004",
  "title": "1880 Census, District 4",
  "price_cents": 599,
  "transcriptionist_user_id": "<user id or null>"
}
```

### `GET /records` / `GET /records/{id}`
List / fetch one. `404` if not found.

---

## Accounts (ledger accounts)

### `GET /accounts` / `GET /accounts/{id}`
Read-only — accounts are created implicitly by the user/archive services and the
seed script, never directly via the API. Returns `owner_type`, whichever of
`owner_user_id`/`owner_archive_id` applies, `balance_cents`, `currency`, `status`.

---

## Ledger

### `GET /ledger?account_id=<id>`
List transactions, optionally filtered to one ledger account. Each transaction
carries `ledger_account_id`, `settlement_id`, `type` (`debit`/`credit`),
`amount_cents`, `status` (`posted`, or `reversed` for an original transaction
a refund has offset — its `amount_cents`/`type` are never changed, only this
flag), and `created_at`.

---

## Payments

### `POST /purchase`
Request: `{ "research_record_id": "<id>", "user_id": "<researcher user id>", "expected_price_cents": <optional int> }`

A stored result is returned before anything else is checked. A request that loses
the claim to one that has meanwhile finished also gets that result; `409` only while
the other is still in flight. With `Idempotency-Replay-Only: true` the route only
replays: no completed purchase under the key is `404` (`409` if one is in flight),
and nothing is claimed or charged.

`expected_price_cents` is a guard, not an amount: if it is given and the record's
price is different, the purchase is refused with `400` ("Price changed ...") and
nothing is written. The MCP `confirm_purchase` tool always sends the price it quoted.

Requires an `Idempotency-Key` header (any client-generated unique string). Retrying
with the same key returns the original response instead of creating a second
purchase — needed because a client can never be sure whether a request that timed
out actually landed. Under one key: the same body while the first request is
still running gets `409`; the same body after it finished gets the stored result;
a different body gets `422`. Reusing a key after a request that
*failed* (e.g. unknown record) is fine — the key isn't burned by a failed attempt.
A key belongs to the client that sent it (another client's identical key is a
separate key) and to the request it was first used for: the same key with a
different body (another record, user or `expected_price_cents`) is `422`, never
the earlier purchase.

Authorizes and immediately settles the purchase at the record's `price_cents`,
splitting revenue 70/20/10 (archive/transcriptionist/platform — the
transcriptionist's share rolls into platform if the record has none assigned).
Returns a
`PurchaseResult`: `authorization_id`, `settlement_id`, both statuses, the split
breakdown, and the four posted `Transaction` rows.

`400` if the record or user doesn't exist, if `expected_price_cents` doesn't match,
or if the researcher/archive/platform ledger accounts are missing.

### `GET /records/{record_id}/quote`
Requires `X-API-Key`. Returns what a purchase of the record would charge right now
and how settlement would split it, computed by the same code settlement uses:
`record_id`, `record_reference`, `title`, `price_cents`, `archive_cents`,
`transcriptionist_cents`, `platform_cents`. Writes nothing. `404` for an unknown record.

### `GET /purchases/{authorization_id}`
Returns the `Authorization` row (not the full settlement detail) — status,
amount, `external_reference`, `created_by_client_id`, timestamps.

### `POST /purchases/{authorization_id}/refund`
Request: `{ "reason": "<optional string>" }` (body may be omitted entirely).

Fully reverses a settled purchase: posts a new transaction set with each
original entry's type flipped (same accounts, same amounts), which nets every
affected balance back to its pre-purchase value. The original transactions
are never mutated — only flagged `status: "reversed"` — and the settlement
itself moves `settled` -> `reversed`. Returns a `RefundResult`:
`authorization_id`, `settlement_id`, `settlement_status`, `refunded_cents`,
`reason`, `reversed_by_client_id` (the caller's `ApiClient`), and the four new
offsetting `Transaction` rows.

No `Idempotency-Key` needed here — retrying after a successful refund finds
the settlement no longer `settled` and gets `400`, not a second reversal. Two
refunds sent at the same moment can't both succeed either: the settlement row is
locked (`SELECT ... FOR UPDATE`) and moved to `reversed` by a conditional
`UPDATE ... WHERE status = 'settled'` before any entry is posted, so exactly one
wins and the other gets `400`.

`400` if the authorization doesn't exist, was never settled, or was already
refunded.

---

## Reconciliation

### `GET /reconciliation`
Re-derives every `LedgerAccount`'s balance from its full transaction history
(summing every `posted` and `reversed` transaction — both had their effect
actually applied when created) and compares it against the stored
`balance_cents`. Returns `{ accounts_checked, discrepancies: [...] }`; an
empty `discrepancies` list means the ledger is internally consistent. Each
discrepancy carries `ledger_account_id`, `owner_type`, `stored_balance_cents`,
`computed_balance_cents`, and `drift_cents`.

Meant for both on-demand checks and a scheduled job —
`scripts/reconcile.py` runs the same check standalone (no API key needed,
works even if the app itself is down) and exits non-zero on any discrepancy,
for a cron or CI schedule to alert on. See
`.github/workflows/reconciliation.yml` for a runnable example.

---

## Webhooks

### `POST /webhooks/card-auth`
Simulates an inbound event from a card processor:
```json
{ "event_id": "evt_123", "event_type": "card_authorization", "record_id": "CENSUS-1880-004" }
```
`event_id` is required (and `/processor-events` refuses ids starting with `card-auth:`, the prefix card-auth claims use in the shared table) and makes the route idempotent: it is claimed before the
purchase runs (the same atomic-insert pattern as `/processor-events`), so a retried
or replayed delivery returns the original response and charges once; one that
arrives while the first is still in flight gets `409`. A failed attempt (`400`)
doesn't burn the id.
Requires the same `X-GenPay-Signature` header as `/webhooks/processor-events`
(below): unsigned, tampered or older than 5 minutes is `401` before anything is
read or written. There is no `amount`: the charge is always the record's
`price_cents`, and a body that still carries `amount` (or any other unknown field)
is `422`.
`record_id` here is the human-facing `record_reference`, not the internal UUID.
`user_id` is optional — if omitted, the first seeded `researcher`-role user is used.

`event_type` must be exactly `"card_authorization"`; anything else is `400`.
On success, behaves identically to `POST /purchase` and returns the same
`PurchaseResult` shape.

### `POST /webhooks/processor-events`
The realistic multi-stage path: authorize → approve/decline → settle, as separate
events instead of one synchronous call. See
[payment-flow.md](payment-flow.md) for the full narrative and
[architecture.md](architecture.md#5-payment-lifecycle) for the state diagram.

Requires an `X-GenPay-Signature: t=<unix_ts>,v1=<hex hmac-sha256>` header (see
`app/security/webhook_signature.py`) — not the `X-API-Key` used elsewhere, since
this endpoint's trust boundary is "the processor," not "an internal caller." A
missing/invalid/stale (>5 min) signature is `401`. Idempotent per `event_id`: a
redelivery returns `{"status": "ignored", ...}` without re-running anything.

Event envelope:
```json
{ "event_id": "evt_...", "event_type": "authorization.created", "occurred_at": "...", "data": { ... } }
```

`event_type` is one of:
- **`authorization.created`** — `data: { authorization_id, merchant_reference: { research_record_id, user_id }, amount_cents, currency, card_last4, card_network }`. Creates a `pending` `Authorization`. `amount_cents` must equal the record's `price_cents` (400 otherwise): the amount charged always comes from the record.
- **`authorization.approved`** — `data: { authorization_id, hold_expires_at }`. `pending` → `authorized`.
- **`authorization.declined`** — `data: { authorization_id, decline_reason }`. `pending` → `declined`.
- **`settlement.completed`** — `data: { settlement_batch_id, authorization_ids: [...], total_amount_cents }`. Settles each listed authorization (must be `authorized`), posting the same 70/20/10 ledger split as `/purchase`.

`400` for an unknown `authorization_id`, an invalid state transition (e.g. approving
an already-declined authorization), or an unknown `research_record_id`/`user_id` in
`authorization.created`'s `merchant_reference`.
