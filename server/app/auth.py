"""Login + key encryption.

Login proves control of the embedded wallet: the client signs a one-time
nonce with it (personal_sign), we recover the address, and issue a session
token. When PRIVY_APP_ID is set, the Privy access token is verified too, so
the address is bound to a Privy-authenticated email/passkey/social login.

Agent keys are encrypted at rest with a key derived from SERVER_SECRET. In
production this belongs in a KMS / secrets manager (brief section 3.1).
"""

import base64
import hashlib
import secrets
import time

import httpx
import jwt
from cryptography.fernet import Fernet
from eth_account import Account
from eth_account.messages import encode_defunct
from fastapi import Header, HTTPException

from .config import settings
from .db import db

SESSION_TTL = 7 * 24 * 3600
_fernet = Fernet(base64.urlsafe_b64encode(
    hashlib.sha256(("agent-keys:" + settings.server_secret).encode()).digest()))
_jwks = (jwt.PyJWKClient(
    f"https://auth.privy.io/api/v1/apps/{settings.privy_app_id}/jwks.json")
    if settings.privy_app_id else None)


def encrypt(s: str) -> str:
    return _fernet.encrypt(s.encode()).decode()


def decrypt(s: str) -> str:
    return _fernet.decrypt(s.encode()).decode()


def login_message(address: str, nonce: str) -> str:
    return ("Sign in to Perps Aggregator\n\n"
            "This proves you own this wallet. It costs nothing and moves no funds.\n\n"
            f"Address: {address.lower()}\nNonce: {nonce}")


def new_nonce(address: str) -> str:
    nonce = secrets.token_hex(12)
    db.x("INSERT OR REPLACE INTO login_nonces(address, nonce, created_at) VALUES (?,?,?)",
         (address.lower(), nonce, time.time()))
    return nonce


def verify_privy(token: str | None) -> dict:
    if _jwks is None:
        return {}
    if not token:
        raise HTTPException(401, "privy token required")
    try:
        key = _jwks.get_signing_key_from_jwt(token).key
        return jwt.decode(token, key, algorithms=["ES256"], audience=settings.privy_app_id,
                          issuer="privy.io")
    except jwt.PyJWTError as e:
        raise HTTPException(401, f"invalid privy token: {e}")


def privy_user(did: str) -> dict | None:
    """{'email', 'wallets'} from Privy's REST API (needs PRIVY_APP_SECRET);
    None when not configured or unreachable (login then goes on without it)."""
    if not (settings.privy_app_secret and settings.privy_app_id and did):
        return None
    try:
        r = httpx.get(f"https://auth.privy.io/api/v1/users/{did}", timeout=6,
                      auth=(settings.privy_app_id, settings.privy_app_secret),
                      headers={"privy-app-id": settings.privy_app_id})
        r.raise_for_status()
        accts = r.json().get("linked_accounts") or []
    except Exception:
        return None
    email = next((a.get("address") for a in accts if a.get("type") == "email" and a.get("address")), None)
    wallets = {str(a.get("address", "")).lower() for a in accts
               if a.get("type") == "wallet" and a.get("chain_type", "ethereum") == "ethereum"}
    return {"email": email.lower() if email else None, "wallets": wallets}


def login(address: str, signature: str, email: str | None, privy_token: str | None) -> dict:
    address = address.lower()
    row = db.one("SELECT * FROM login_nonces WHERE address=?", (address,))
    if not row or time.time() - row["created_at"] > 600:
        raise HTTPException(400, "nonce expired, request a new one")
    recovered = Account.recover_message(
        encode_defunct(text=login_message(address, row["nonce"])), signature=signature)
    if recovered.lower() != address:
        raise HTTPException(401, "signature does not match address")
    db.x("DELETE FROM login_nonces WHERE address=?", (address,))
    did = verify_privy(privy_token).get("sub") or None       # did:privy:..., verified
    info = privy_user(did) if did else None
    if info is not None and info["wallets"] and address not in info["wallets"]:
        raise HTTPException(401, "this wallet doesn't belong to this login")
    if info and info["email"]:
        email = info["email"]                                   # Privy's verified email wins
    user = db.one("SELECT * FROM users WHERE address=?", (address,))
    if did:
        other = db.one("SELECT id FROM users WHERE privy_id=?", (did,))
        if other and (user is None or other["id"] != user["id"]):
            raise HTTPException(401, "this login is already linked to another wallet")
        if user and user.get("privy_id") and user["privy_id"] != did:
            raise HTTPException(401, "this wallet is linked to a different login")
    if user is None:
        uid = db.x("INSERT INTO users(address, email, privy_id, created_at) VALUES (?,?,?,?)",
                   (address, email, did, time.time()))
        user = db.one("SELECT * FROM users WHERE id=?", (uid,))
    else:
        changes = {}
        if did and not user.get("privy_id"):
            changes["privy_id"] = did
        if (info and info["email"] and info["email"] != (user.get("email") or "").lower()) \
                or (email and not user.get("email")):
            changes["email"] = email
        if changes:
            db.x(f"UPDATE users SET {', '.join(k + '=?' for k in changes)} WHERE id=?",
                 (*changes.values(), user["id"]))
            user = db.one("SELECT * FROM users WHERE id=?", (user["id"],))
    token = jwt.encode({"sub": str(user["id"]), "addr": address,
                        "exp": int(time.time()) + SESSION_TTL},
                       settings.server_secret, algorithm="HS256")
    return {"token": token, "user": user}


def current_user(authorization: str = Header(default="")) -> dict:
    """FastAPI dependency."""
    tok = authorization.removeprefix("Bearer ").strip()
    if not tok:
        raise HTTPException(401, "not logged in")
    try:
        claims = jwt.decode(tok, settings.server_secret, algorithms=["HS256"])
    except jwt.PyJWTError:
        raise HTTPException(401, "session expired")
    user = db.one("SELECT * FROM users WHERE id=?", (int(claims["sub"]),))
    if not user:
        raise HTTPException(401, "unknown user")
    return user


def solana_link_message(address: str, nonce: str) -> str:
    return (f"Link this Solana wallet to Perps Aggregator account {address.lower()}\n"
            f"Nonce: {nonce}")


def link_solana(user: dict, sol_address: str, signature_b64: str) -> None:
    import base64

    from solders.pubkey import Pubkey
    from solders.signature import Signature
    row = db.one("SELECT * FROM login_nonces WHERE address=?", ("sol:" + str(user["id"]),))
    if not row or time.time() - row["created_at"] > 600:
        raise HTTPException(400, "nonce expired")
    msg = solana_link_message(user["address"], row["nonce"]).encode()
    try:
        ok = Signature(base64.b64decode(signature_b64)).verify(Pubkey.from_string(sol_address), msg)
    except Exception:
        ok = False
    if not ok:
        raise HTTPException(401, "Solana signature does not match address")
    db.x("DELETE FROM login_nonces WHERE address=?", ("sol:" + str(user["id"]),))
    db.x("UPDATE users SET solana_address=? WHERE id=?", (sol_address, user["id"]))


def new_agent_key() -> tuple[str, str]:
    acct = Account.create()
    return acct.address, acct.key.hex()
