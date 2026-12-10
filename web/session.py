"""로그인 쿠키 (서명된 쿠키). 서버에 따로 저장하지 않고, 위조하면 서명이 안 맞아서 버린다."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

COOKIE_NAME = "lolibang_session"
MAX_AGE = 60 * 60 * 24 * 14   # 14일


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign(payload: dict, secret: bytes, now: float | None = None) -> str:
    body = dict(payload, exp=int((now or time.time()) + MAX_AGE))
    raw = _b64(json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode())
    mac = _b64(hmac.new(secret, raw.encode(), hashlib.sha256).digest())
    return f"{raw}.{mac}"


def verify(token: str | None, secret: bytes, now: float | None = None) -> dict | None:
    """올바르고 기한이 남은 쿠키면 내용을, 아니면 None."""
    if not token or "." not in token:
        return None
    raw, mac = token.rsplit(".", 1)
    expected = _b64(hmac.new(secret, raw.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(mac, expected):
        return None
    try:
        body = json.loads(_unb64(raw))
    except (ValueError, json.JSONDecodeError):
        return None
    if body.get("exp", 0) < (now or time.time()):
        return None
    return body
