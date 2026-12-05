"""Helpers for calling the signed webhook routes from tests."""

import json

from app.config import settings
from app.security.webhook_signature import SIGNATURE_HEADER, sign_payload


def post_signed(client, path: str, body: dict):
    raw = json.dumps(body).encode("utf-8")
    signature = sign_payload(settings.webhook_signing_secret, raw)
    return client.post(
        path, content=raw, headers={"Content-Type": "application/json", SIGNATURE_HEADER: signature}
    )


def post_card_auth(client, body: dict):
    return post_signed(client, "/webhooks/card-auth", body)
