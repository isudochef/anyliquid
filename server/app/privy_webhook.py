"""Privy webhooks (Dashboard -> Configuration -> Webhooks), delivered by Svix.

Every event is verified (HMAC-SHA256 over "{svix-id}.{svix-timestamp}.{raw body}"
with the base64 secret after "whsec_"), stored once per svix-id in
privy_events, and used to fill in what login can miss: the user's Privy id
and verified email, matched by Privy id or embedded EVM wallet. Nothing here
moves money or creates accounts.
"""

import base64
import hashlib
import hmac
import json
import logging
import time

from fastapi import HTTPException

from .config import settings
from .db import db

log = logging.getLogger("privy-webhook")
TOLERANCE_S = 5 * 60


def verify(body: bytes, msg_id: str, ts: str, sig_header: str, secret: str) -> None:
    if not (msg_id and ts and sig_header):
        raise HTTPException(400, "missing svix headers")
    try:
        sent = int(ts)
    except ValueError:
        raise HTTPException(400, "bad svix-timestamp")
    if abs(time.time() - sent) > TOLERANCE_S:
        raise HTTPException(400, "stale webhook")
    key = base64.b64decode(secret.removeprefix("whsec_"))
    want = base64.b64encode(hmac.new(key, f"{msg_id}.{ts}.".encode() + body, hashlib.sha256).digest())
    for part in sig_header.split():
        ver, _, got = part.partition(",")
        if ver == "v1" and hmac.compare_digest(got.encode(), want):
            return
    raise HTTPException(400, "bad signature")


def _accounts(user: dict) -> tuple[str | None, set[str], set[str]]:
    """(email, embedded EVM wallets, Solana wallets) from a Privy user object."""
    email, evm, sol = None, set(), set()
    for a in user.get("linked_accounts") or []:
        if a.get("type") == "email" and a.get("address"):
            email = a["address"].lower()
        elif a.get("type") == "wallet" and a.get("address"):
            if a.get("chain_type") == "solana":
                sol.add(a["address"])                   # base58: case matters
            else:
                evm.add(a["address"].lower())
    return email, evm, sol


def apply(event: dict) -> str:
    """Bring our user row in line with Privy's view. Returns what it did."""
    user = event.get("user") or {}
    did = user.get("id")
    if not did:
        return "no user in event"
    email, evm, _sol = _accounts(user)
    row = db.one("SELECT * FROM users WHERE privy_id=?", (did,))
    if row is None:
        for addr in evm:
            row = db.one("SELECT * FROM users WHERE address=?", (addr,))
            if row:
                break
    if row is None:
        return "no matching user yet"
    changes = {}
    if not row.get("privy_id") and not db.one("SELECT id FROM users WHERE privy_id=?", (did,)):
        changes["privy_id"] = did
    if email and email != (row.get("email") or "").lower():
        changes["email"] = email
    if changes:
        db.x(f"UPDATE users SET {', '.join(k + '=?' for k in changes)} WHERE id=?",
             (*changes.values(), row["id"]))
    return f"user {row['id']}: " + (", ".join(changes) or "up to date")


def handle(body: bytes, headers) -> dict:
    secret = settings.privy_webhook_secret
    if not secret.startswith("whsec_"):
        raise HTTPException(503, "webhook secret not configured")
    msg_id = headers.get("svix-id") or headers.get("webhook-id") or ""
    verify(body, msg_id, headers.get("svix-timestamp") or headers.get("webhook-timestamp") or "",
           headers.get("svix-signature") or headers.get("webhook-signature") or "", secret)
    event = json.loads(body)
    kind = str(event.get("type") or "")
    did = (event.get("user") or {}).get("id")
    if db.one("SELECT id FROM privy_events WHERE svix_id=?", (msg_id,)):
        return {"ok": True, "duplicate": True}             # Svix redelivery
    db.x("INSERT OR IGNORE INTO privy_events(svix_id, type, privy_user, payload, received_at) "
         "VALUES (?,?,?,?,?)", (msg_id, kind, did, body.decode(), time.time()))
    done = apply(event) if kind.startswith("user.") else "stored"
    log.info("privy %s %s: %s", kind, did, done)
    return {"ok": True}
