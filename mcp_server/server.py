import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from mcp_server import confirm_token as tokens
from mcp_server.client import GenPayClient, StillProcessing
from mcp_server.models import (
    Account,
    Archive,
    LedgerTransaction,
    Purchase,
    PurchaseProposal,
    PurchaseReceipt,
    ReconciliationReport,
    Record,
    RefundReceipt,
)

# Every tool is a GET: no side effects, safe to repeat, and it only talks to GenPay.
READ_ONLY = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)

Limit = Annotated[int, Field(ge=1, le=200, description="Page size, 1-200.")]
Offset = Annotated[int, Field(ge=0, description="Items to skip, for paging.")]
# Ids are UUIDs. The pattern also keeps an id from changing the path it's put
# into ("../accounts", "x?y=1"), so a tool can only ever reach its own route.
Id = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9-]+$")]

# prepare_purchase only reads (and signs a token locally).
QUOTE = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=False, open_world_hint=False)
# confirm_purchase and refund_purchase move money, but repeating one with the
# same arguments has no further effect (idempotency key / settlement state).
MONEY_MOVING = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False
)

Token = Annotated[str, Field(min_length=1, max_length=2048, description="The confirm_token from prepare_purchase.")]
Reason = Annotated[str, Field(max_length=500, description="Why the purchase is being refunded.")]

INSTRUCTIONS = (
    "Read-only access to GenPay, a genealogy-records marketplace with a double-entry ledger. "
    "All amounts are integer cents."
)
WRITE_INSTRUCTIONS = (
    "Access to GenPay, a genealogy-records marketplace with a double-entry ledger. "
    "All amounts are integer cents. Buying is two steps: prepare_purchase quotes the price, then "
    "confirm_purchase charges it. Show the user the quote and get their explicit yes before calling "
    "confirm_purchase or refund_purchase."
)


@dataclass(frozen=True)
class WriteAccess:
    """What the write tools need; build_server registers them only when given one."""

    client: GenPayClient  # authenticated as mcp-agent-writer
    token_secret: str
    clock: Callable[[], float] = field(default=time.time)


def build_server(genpay: GenPayClient, writes: WriteAccess | None = None) -> MCPServer:
    server = MCPServer("genpay", instructions=WRITE_INSTRUCTIONS if writes else INSTRUCTIONS)

    @server.tool(annotations=READ_ONLY, description="List purchasable census records with their prices.")
    def list_records(limit: Limit = 50, offset: Offset = 0) -> list[Record]:
        rows = genpay.get("/records", {"limit": limit, "offset": offset})
        return [Record.model_validate(r) for r in rows]

    @server.tool(annotations=READ_ONLY, description="Get one research record by id.")
    def get_record(record_id: Id) -> Record:
        return Record.model_validate(genpay.get(f"/records/{record_id}"))

    @server.tool(annotations=READ_ONLY, description="List the historical archives that publish records.")
    def list_archives(limit: Limit = 50, offset: Offset = 0) -> list[Archive]:
        rows = genpay.get("/archives", {"limit": limit, "offset": offset})
        return [Archive.model_validate(r) for r in rows]

    @server.tool(
        annotations=READ_ONLY,
        description="List ledger accounts (platform, archives, users) with balances in integer cents.",
    )
    def list_accounts(limit: Limit = 50, offset: Offset = 0) -> list[Account]:
        rows = genpay.get("/accounts", {"limit": limit, "offset": offset})
        return [Account.model_validate(r) for r in rows]

    @server.tool(annotations=READ_ONLY, description="Get one ledger account and its balance by id.")
    def get_account(account_id: Id) -> Account:
        return Account.model_validate(genpay.get(f"/accounts/{account_id}"))

    @server.tool(
        annotations=READ_ONLY,
        description="List ledger transactions (debits and credits), optionally for one account.",
    )
    def list_ledger_transactions(
        account_id: Id | None = None, limit: Limit = 50, offset: Offset = 0
    ) -> list[LedgerTransaction]:
        rows = genpay.get("/ledger", {"account_id": account_id, "limit": limit, "offset": offset})
        return [LedgerTransaction.model_validate(r) for r in rows]

    @server.tool(annotations=READ_ONLY, description="Get one purchase (card authorization) by its id.")
    def get_purchase(authorization_id: Id) -> Purchase:
        return Purchase.model_validate(genpay.get(f"/purchases/{authorization_id}"))

    @server.tool(
        annotations=READ_ONLY,
        description=(
            "Check that every ledger account's stored balance equals the sum of its transactions. "
            "Read-only: reports discrepancies, changes nothing."
        ),
    )
    def run_reconciliation() -> ReconciliationReport:
        report = genpay.get("/reconciliation")
        return ReconciliationReport.model_validate({**report, "is_clean": not report.get("discrepancies")})

    if writes is not None:
        _register_write_tools(server, genpay, writes)
    return server


def _register_write_tools(server: MCPServer, genpay: GenPayClient, writes: WriteAccess) -> None:
    """
    Registered only when GENPAY_MCP_ENABLE_WRITES is on, so with the flag off
    they don't appear in list_tools at all. The API enforces the same thing
    independently: mcp-agent-writer exists and can write only while
    ENABLE_MCP_WRITES is on there, and only to POST /purchase and the refund.
    No tool takes an amount: the API charges the record's stored price.
    """

    @server.tool(
        annotations=QUOTE,
        description=(
            "Quote a purchase of a research record for a user: price and revenue split, in integer cents. "
            "Changes nothing. Returns a confirm_token, valid 15 minutes, that confirm_purchase needs. "
            "Show the user the quote before confirming."
        ),
    )
    def prepare_purchase(user_id: Id, record_id: Id) -> PurchaseProposal:
        user = genpay.get(f"/users/{user_id}")
        quote = genpay.get(f"/records/{record_id}/quote")
        token, intent = tokens.issue(
            writes.token_secret, user["id"], quote["record_id"], quote["price_cents"], now=writes.clock()
        )
        return PurchaseProposal.model_validate(
            {
                **quote,
                "confirm_token": token,
                "expires_at": datetime.fromtimestamp(intent.expires_at, UTC),
                "user_id": user["id"],
                "user_name": user["name"],
            }
        )

    @server.tool(
        annotations=MONEY_MOVING,
        description=(
            "Charge the purchase quoted by prepare_purchase. Only call this after the user has seen the "
            "quote and said yes. Refused if the token was altered, or if the price changed since the quote. "
            "Safe to retry with the same token, even after it expires: a purchase that went through is "
            "returned, never charged twice."
        ),
    )
    def confirm_purchase(confirm_token: Token) -> PurchaseReceipt:
        intent = tokens.verify(writes.token_secret, confirm_token, now=writes.clock(), allow_expired=True)
        expired = writes.clock() >= intent.expires_at
        headers = {"Idempotency-Key": intent.idempotency_key}
        if expired:
            # Only ask for a purchase this token already made; never start one.
            headers["Idempotency-Replay-Only"] = "true"
        try:
            result = writes.client.post(
                "/purchase",
                json={
                    "research_record_id": intent.record_id,
                    "user_id": intent.user_id,
                    # The API checks this after returning any stored result, so a retry
                    # still gets the original purchase, and a first attempt is refused
                    # if the price moved since the quote.
                    "expected_price_cents": intent.price_cents,
                },
                headers=headers,
            )
        except StillProcessing as exc:
            raise ToolError(
                "This purchase is still being processed. Call confirm_purchase again with the same "
                "confirm_token in a moment; it will return the result without charging twice."
            ) from exc
        except ToolError as exc:
            if expired and "No completed purchase" in str(exc):
                raise ToolError(
                    "This confirm_token has expired (15 minutes) and no purchase was made with it. "
                    "Call prepare_purchase again."
                ) from exc
            if "Price changed" in str(exc):
                raise ToolError(
                    f"{exc} Nothing was charged for this quote. Call prepare_purchase again and show "
                    "the user the new price."
                ) from exc
            raise
        return PurchaseReceipt.model_validate(result)

    @server.tool(
        annotations=MONEY_MOVING,
        description=(
            "Fully refund a settled purchase by its authorization_id, reversing every ledger entry. "
            "Only call this after the user has explicitly asked for this refund. A purchase can be "
            "refunded once; a second call is refused and changes nothing."
        ),
    )
    def refund_purchase(authorization_id: Id, reason: Reason | None = None) -> RefundReceipt:
        result = writes.client.post(f"/purchases/{authorization_id}/refund", json={"reason": reason})
        return RefundReceipt.model_validate(result)
