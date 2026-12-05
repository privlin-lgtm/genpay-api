"""
Signed confirm tokens for the two-step purchase (prepare_purchase, then
confirm_purchase).

prepare_purchase quotes a price and hands back a token that binds the user,
the record, the quoted price, a fresh Idempotency-Key and an expiry, signed
with HMAC-SHA256 under GENPAY_MCP_TOKEN_SECRET. confirm_purchase acts only on
a token whose signature checks out (compared in constant time) and that
hasn't expired, so the model can't confirm a purchase nobody prepared, change
what is bought, or change the price; and reusing a token reuses its
Idempotency-Key, so a retried confirm returns the original purchase.

Format: v1.<base64url JSON>.<base64url HMAC of "v1.<base64url JSON>">. The
signature is checked before the payload is parsed.
"""

import base64
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import asdict, dataclass

from mcp.server.mcpserver.exceptions import ToolError

TOKEN_TTL_SECONDS = 15 * 60
_VERSION = "v1"


class InvalidToken(ToolError):
    pass


_MALFORMED = "This confirm_token is malformed; call prepare_purchase again."


@dataclass(frozen=True)
class PurchaseIntent:
    user_id: str
    record_id: str
    price_cents: int
    idempotency_key: str
    expires_at: int


def issue(
    secret: str, user_id: str, record_id: str, price_cents: int, now: float | None = None
) -> tuple[str, PurchaseIntent]:
    issued = time.time() if now is None else now
    intent = PurchaseIntent(
        user_id=user_id,
        record_id=record_id,
        price_cents=price_cents,
        idempotency_key=f"mcp-{secrets.token_urlsafe(24)}",
        expires_at=int(issued) + TOKEN_TTL_SECONDS,
    )
    body = f"{_VERSION}.{_b64(json.dumps(asdict(intent), separators=(',', ':')).encode())}"
    return f"{body}.{_b64(_sign(secret, body))}", intent


def verify(secret: str, token: str, now: float | None = None, allow_expired: bool = False) -> PurchaseIntent:
    """
    The intent a genuine token carries. A bad signature or shape is always
    refused. An expired token is refused unless allow_expired, which
    confirm_purchase uses only to replay a purchase the token already made.
    """
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != _VERSION:
        raise InvalidToken(_MALFORMED)
    body = f"{parts[0]}.{parts[1]}"
    try:
        provided = _unb64(parts[2])
    except ValueError as exc:
        raise InvalidToken(_MALFORMED) from exc
    if not hmac.compare_digest(_sign(secret, body), provided):
        raise InvalidToken(
            "This confirm_token's signature doesn't match: it was altered or issued by another server. "
            "Call prepare_purchase again."
        )
    try:
        intent = PurchaseIntent(**json.loads(_unb64(parts[1])))
    except (ValueError, TypeError) as exc:  # unreachable unless the secret leaked
        raise InvalidToken(_MALFORMED) from exc
    if not allow_expired and (time.time() if now is None else now) >= intent.expires_at:
        raise InvalidToken("This confirm_token has expired (15 minutes); call prepare_purchase again.")
    return intent


def _sign(secret: str, body: str) -> bytes:
    return hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest()


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    # binascii.Error, raised on bad padding or characters, is a ValueError.
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
