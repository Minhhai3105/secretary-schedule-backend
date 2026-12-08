import hashlib
from os import environ
import secrets
from typing import Literal


def new_refresh_token() -> str:
    return secrets.token_urlsafe(32)


def hash_refresh_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def refresh_cookie_settings() -> tuple[bool, Literal["lax", "strict", "none"]]:
    raw_samesite = environ.get("AUTH_COOKIE_SAMESITE", "lax").strip().lower()
    if raw_samesite == "strict":
        samesite: Literal["lax", "strict", "none"] = "strict"
    elif raw_samesite == "none":
        samesite = "none"
    else:
        samesite = "lax"
    secure = environ.get("AUTH_COOKIE_SECURE", "1") != "0"
    if samesite == "none":
        secure = True
    return secure, samesite
