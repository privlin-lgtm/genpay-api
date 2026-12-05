"""Helpers for calling the signed webhook routes from tests."""

import json
import uuid

from app.config import settings
from app.security.webhook_signature import SIGNATURE_HEADER, sign_payload

CARD_AUTH = {"event_type": "card_authorization", "record_id": "CENSUS-1880-004"}


def signed(body: dict) -> tuple[bytes, dict[str, str]]:
    """The raw JSON and the headers a correctly signed delivery of `body` carries."""
    raw = json.dumps(body).encode("utf-8")
    signature = sign_payload(settings.webhook_signing_secret, raw)
    return raw, {"Content-Type": "application/json", SIGNATURE_HEADER: signature}


def post_signed(client, path: str, body: dict):
    raw, headers = signed(body)
    return client.post(path, content=raw, headers=headers)


def post_card_auth(client, body: dict):
    """Signed POST /webhooks/card-auth, with a fresh event_id unless the body has one."""
    return post_signed(client, "/webhooks/card-auth", {"event_id": f"evt_{uuid.uuid4().hex[:12]}", **body})
