"""Bilibili WBI dynamic request signing (mixin key + wts + w_rid MD5)."""

from __future__ import annotations

import hashlib
import threading
import time
from typing import Any, Callable, Mapping
from urllib.parse import urlencode

# Official Bilibili WBI mixin permutation table (64 -> 32 chars).
MIXIN_KEY_ENC_TAB: tuple[int, ...] = (
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
)
_FILTER_CHARS = "!'()*"
_WBI_TTL_SECONDS = 30 * 60


def _stem(url: object) -> str:
    if not isinstance(url, str) or not url:
        return ""
    filename = url.rsplit("/", 1)[-1]
    return filename.split(".", 1)[0]


def extract_wbi_keys(nav_payload: Mapping[str, Any] | None) -> tuple[str, str] | None:
    """Extract (img_key, sub_key) from a `/x/web-interface/nav` JSON body."""
    if not isinstance(nav_payload, Mapping):
        return None
    data = nav_payload.get("data")
    if not isinstance(data, Mapping):
        return None
    wbi_img = data.get("wbi_img")
    if not isinstance(wbi_img, Mapping):
        return None
    img_key = _stem(wbi_img.get("img_url"))
    sub_key = _stem(wbi_img.get("sub_url"))
    if len(img_key) + len(sub_key) < 64:
        return None
    return img_key, sub_key


def mixin_key(img_key: str, sub_key: str) -> str:
    """Compute the 32-char WBI mixin key from img_key + sub_key."""
    orig = img_key + sub_key
    if len(orig) < 64:
        raise ValueError("WBI img_key + sub_key must be at least 64 characters")
    return "".join(orig[i] for i in MIXIN_KEY_ENC_TAB)[:32]


def sign_wbi_params(
    params: Mapping[str, Any],
    img_key: str,
    sub_key: str,
    *,
    wts: int | None = None,
) -> dict[str, str]:
    """Sign query parameters with `wts` and `w_rid` per Bilibili's WBI spec."""
    key = mixin_key(img_key, sub_key)
    signed: dict[str, str] = {}
    for k, v in params.items():
        clean = "".join(ch for ch in str(v) if ch not in _FILTER_CHARS)
        signed[str(k)] = clean
    signed["wts"] = str(int(time.time()) if wts is None else int(wts))
    ordered = dict(sorted(signed.items()))
    query = urlencode(ordered)
    w_rid = hashlib.md5((query + key).encode("utf-8")).hexdigest()
    ordered["w_rid"] = w_rid
    return ordered


class WbiKeyCache:
    """Short-lived thread-safe cache for WBI (img_key, sub_key) pairs."""

    def __init__(self, ttl_seconds: float = _WBI_TTL_SECONDS) -> None:
        self._ttl = ttl_seconds
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[float, tuple[str, str]]] = {}

    def get(self, key: str = "default", *, now: Callable[[], float] = time.monotonic) -> tuple[str, str] | None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            expires_at, pair = entry
            if now() >= expires_at:
                self._entries.pop(key, None)
                return None
            return pair

    def set(self, pair: tuple[str, str], key: str = "default", *, now: Callable[[], float] = time.monotonic) -> None:
        with self._lock:
            self._entries[key] = (now() + self._ttl, pair)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


__all__ = [
    "MIXIN_KEY_ENC_TAB",
    "WbiKeyCache",
    "extract_wbi_keys",
    "mixin_key",
    "sign_wbi_params",
]
