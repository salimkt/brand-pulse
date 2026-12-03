"""Accounts: password hashing, session tokens, and encrypted credentials.

* Passwords: scrypt (stdlib) with a per-user random salt; only the hash is stored.
* Sessions: random 32-byte bearer tokens; the DB stores their SHA-256 only, so a
  database leak doesn't hand out live sessions. Tokens expire (SESSION_DAYS).
* Saved credentials (Browserbase / LLM / backup / Reddit keys, profile, model
  choices) are encrypted with Fernet (AES-128-CBC + HMAC) under APP_SECRET,
  which lives only in the server environment (Render generates it). Without
  APP_SECRET the server refuses to save credentials rather than store them in
  plain text. The API never returns saved keys, only masked hints.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time

SESSION_DAYS = int(os.getenv("SESSION_DAYS", "30"))
USERNAME_RE = re.compile(r"^[a-zA-Z0-9_.-]{3,40}$")
SECRET_FIELDS = ("bb_key", "llm_key", "backup_key", "reddit_creds")
PLAIN_FIELDS = ("provider", "model", "backup_provider", "backup_model", "profile")


class AuthError(ValueError):
    pass


# ------------------------------------------------------------------ passwords
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(dk).decode()


def verify_password(password: str, stored: str) -> bool:
    try:
        _, salt_b64, dk_b64 = stored.split("$")
        dk = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt_b64), n=2**14, r=8, p=1, dklen=32)
        return hmac.compare_digest(dk, base64.b64decode(dk_b64))
    except Exception:  # noqa: BLE001
        return False


def validate_new_account(username: str, password: str) -> None:
    if not USERNAME_RE.match(username or ""):
        raise AuthError("username: 3-40 letters, digits, '.', '_' or '-'")
    if len(password or "") < 6:
        raise AuthError("password must be at least 6 characters")


# ------------------------------------------------------------------ sessions
def new_token() -> tuple[str, str, float]:
    """(token for the client, hash for the DB, expiry epoch)."""
    tok = secrets.token_urlsafe(32)
    return tok, token_hash(tok), time.time() + SESSION_DAYS * 86400


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ------------------------------------------------------------------ credential vault
def _fernet():
    from cryptography.fernet import Fernet

    secret = os.getenv("APP_SECRET", "")
    if not secret:
        raise AuthError("Server has no APP_SECRET, so it can't save credentials securely")
    key = base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest())
    return Fernet(key)


def vault_enabled() -> bool:
    return bool(os.getenv("APP_SECRET"))


def encrypt_creds(data: dict) -> bytes:
    return _fernet().encrypt(json.dumps(data).encode())


def decrypt_creds(blob: bytes | None) -> dict:
    if not blob:
        return {}
    return json.loads(_fernet().decrypt(bytes(blob)).decode())


def mask(value: str | None) -> str | None:
    if not value:
        return None
    return ("•" * 6) + value[-4:] if len(value) > 8 else "•" * len(value)


def public_view(creds: dict) -> dict:
    """What the client may see: masked secrets + plain preferences."""
    return {**{f: mask(creds.get(f)) for f in SECRET_FIELDS},
            **{f: creds.get(f) for f in PLAIN_FIELDS}}


def merge_update(current: dict, update: dict) -> dict:
    """Apply an update: missing/None = keep, "" = clear, value = set."""
    out = dict(current)
    for f in SECRET_FIELDS + PLAIN_FIELDS:
        if f in update and update[f] is not None:
            if update[f] == "":
                out.pop(f, None)
            else:
                out[f] = update[f]
    return out
