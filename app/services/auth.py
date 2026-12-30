"""Stateless HMAC-SHA256 admin token authentication for EmBird API routes."""
import base64
import hashlib
import hmac
import json
import time
from typing import Optional

from fastapi import Depends, Header, HTTPException, status

from app.config import settings


def _get_signing_secret() -> bytes:
    """Return signing secret derived from AUTH_SECRET_KEY or ADMIN_PASSWORD."""
    if settings.AUTH_SECRET_KEY:
        return settings.AUTH_SECRET_KEY.encode("utf-8")
    # Deterministic fallback so tokens survive worker restarts without extra config
    material = f"embird-auth:{settings.ADMIN_EMAIL}:{settings.ADMIN_PASSWORD}".encode("utf-8")
    return hashlib.sha256(material).digest()


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def verify_admin_credentials(username: str, password: str) -> bool:
    """Constant-time check of admin username and password."""
    user_ok = hmac.compare_digest(username.encode("utf-8"), settings.ADMIN_EMAIL.encode("utf-8"))
    pass_ok = hmac.compare_digest(password.encode("utf-8"), settings.ADMIN_PASSWORD.encode("utf-8"))
    return user_ok and pass_ok


def create_access_token(subject: str, ttl_seconds: Optional[int] = None) -> str:
    """Create a compact HMAC-SHA256 signed token (payload.signature)."""
    now = int(time.time())
    ttl = ttl_seconds if ttl_seconds is not None else settings.AUTH_TOKEN_TTL_SECONDS
    payload = {
        "sub": subject,
        "iat": now,
        "exp": now + ttl,
        "role": "admin",
    }
    payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = _b64url_encode(payload_bytes)
    sig = hmac.new(_get_signing_secret(), payload_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{payload_b64}.{_b64url_encode(sig)}"


def verify_access_token(token: str) -> Optional[dict]:
    """Verify token signature and expiration. Returns payload dict or None."""
    if not token or "." not in token:
        return None
    parts = token.split(".", 1)
    if len(parts) != 2:
        return None
    payload_b64, sig_b64 = parts
    try:
        expected_sig = hmac.new(
            _get_signing_secret(),
            payload_b64.encode("ascii"),
            hashlib.sha256,
        ).digest()
        provided_sig = _b64url_decode(sig_b64)
        if not hmac.compare_digest(expected_sig, provided_sig):
            return None
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except Exception:
        return None

    exp = payload.get("exp")
    if not isinstance(exp, (int, float)) or exp < time.time():
        return None
    if payload.get("role") != "admin":
        return None
    return payload


def _verify_api_key(key: str) -> bool:
    if not settings.ADMIN_API_KEY or not key:
        return False
    return hmac.compare_digest(key.encode("utf-8"), settings.ADMIN_API_KEY.encode("utf-8"))


async def require_admin(
    authorization: Optional[str] = Header(default=None),
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
) -> dict:
    """FastAPI dependency enforcing admin authentication on mutating routes."""
    if not settings.AUTH_REQUIRED:
        return {"sub": settings.ADMIN_EMAIL, "role": "admin", "bypass": True}

    # Check static ADMIN_API_KEY header for automation scripts
    if x_api_key and _verify_api_key(x_api_key):
        return {"sub": "api-key", "role": "admin"}

    # Check Bearer token (either signed login token or ADMIN_API_KEY)
    if authorization:
        scheme, _, credentials = authorization.partition(" ")
        if scheme.lower() == "bearer" and credentials:
            if _verify_api_key(credentials):
                return {"sub": "api-key", "role": "admin"}
            payload = verify_access_token(credentials.strip())
            if payload:
                return payload

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Admin authentication required",
        headers={"WWW-Authenticate": "Bearer"},
    )
