"""PIN login -> signed token carrying the user's role; API-key auth for the
dispatch scanner. Fail-closed: any malformed, tampered, or expired token is
rejected; role checks deny by default.

The token is a stdlib HMAC-signed payload (base64url json + signature) — no
extra dependency for the 90-minute slice. Secret comes from QUALITY_DESK_SECRET
or is auto-generated and persisted in data/secret.key (gitignored).
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path

from fastapi import Depends, Header, HTTPException

from .db import db_session

TOKEN_TTL_SECONDS = 8 * 3600  # one shift

_secret_cache: bytes | None = None


def hash_pin(pin: str) -> str:
    return hashlib.sha256(pin.encode()).hexdigest()


def _secret() -> bytes:
    global _secret_cache
    if _secret_cache is not None:
        return _secret_cache
    env = os.environ.get("QUALITY_DESK_SECRET")
    if env:
        _secret_cache = env.encode()
        return _secret_cache
    path = Path(__file__).resolve().parent.parent / "data" / "secret.key"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(secrets.token_hex(32), encoding="utf-8")
    _secret_cache = path.read_text(encoding="utf-8").strip().encode()
    return _secret_cache


def create_token(user, ttl_seconds: int = TOKEN_TTL_SECONDS) -> str:
    payload = {
        "user_id": user["user_id"],
        "name": user["name"],
        "role": user["role"],
        "exp": int(time.time()) + ttl_seconds,
    }
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    sig = hmac.new(_secret(), body.encode(), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def decode_token(token: str) -> dict | None:
    """Returns the payload dict, or None on ANY failure (fail-closed)."""
    try:
        body, sig = token.rsplit(".", 1)
        expected = hmac.new(_secret(), body.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        if not isinstance(payload, dict) or payload.get("exp", 0) < time.time():
            return None
        return payload
    except Exception:
        return None


# ---------- FastAPI dependencies ----------

def get_current_user(conn=Depends(db_session), authorization: str = Header(default="")):
    token = authorization[7:] if authorization.startswith("Bearer ") else ""
    payload = decode_token(token) if token else None
    if not payload:
        raise HTTPException(status_code=401, detail="invalid or missing token",
                            headers={"WWW-Authenticate": "Bearer"})
    user = conn.execute(
        "SELECT user_id, name, role FROM users WHERE user_id = ?",
        (payload["user_id"],),
    ).fetchone()
    if user is None:
        raise HTTPException(status_code=401, detail="invalid or missing token")
    return user


def require_roles(*allowed: str):
    """Role check helper: use as Depends(require_roles('inspector', ...)).
    Denies unless the token bearer's role is in `allowed`."""
    def dep(user=Depends(get_current_user)):
        if user["role"] not in allowed:
            raise HTTPException(status_code=403,
                                detail=f"requires role: {' or '.join(allowed)}")
        return user
    return dep


def get_scanner_user(conn=Depends(db_session), x_api_key: str = Header(default="")):
    """Dispatch scanner auth: X-API-Key header checked against users(role='scanner')."""
    if not x_api_key:
        raise HTTPException(status_code=401, detail="invalid or missing api key")
    rows = conn.execute(
        "SELECT user_id, name, role, api_key FROM users WHERE role = 'scanner'"
    ).fetchall()
    for row in rows:
        if row["api_key"] and hmac.compare_digest(row["api_key"], x_api_key):
            return {"user_id": row["user_id"], "name": row["name"], "role": row["role"]}
    raise HTTPException(status_code=401, detail="invalid or missing api key")


# alias used by the dispatch endpoint
require_api_key = get_scanner_user
