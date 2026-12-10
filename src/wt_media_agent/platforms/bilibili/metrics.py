"""Bilibili public metrics collection with curl_cffi TLS, visitor buvid3, Profile proxy reuse, and jitter."""

from __future__ import annotations

import threading
import time
from typing import Any, Callable, Mapping

from wt_media_agent.platforms.bilibili.api import BilibiliApi
from wt_media_agent.platforms.bilibili.rules import (
    METRICS_FIELDS as FIELDS,
    VIEW_URL,
    decimal_id,
    parse_bilibili_metrics,
)
from wt_media_agent.platforms.core.errors import MetricsError
from wt_media_agent.platforms.core.execution import AuthRequirement
from wt_media_agent.services.browser.http import ProfileHttpError

_VISITOR_TTL_SECONDS = 6 * 3600
_DEFAULT_JITTER = (2.0, 5.0)


class _VisitorBuvidCache:
    """Short-lived in-memory anonymous visitor buvid3/buvid4 cache keyed by proxy exit."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[float, list[dict[str, str]]]] = {}

    def get(self, key: str, *, now: Callable[[], float] = time.monotonic) -> list[dict[str, str]] | None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            expires_at, cookies = entry
            if now() >= expires_at:
                self._entries.pop(key, None)
                return None
            return list(cookies)

    def set(self, key: str, cookies: list[dict[str, str]], *, now: Callable[[], float] = time.monotonic) -> None:
        if not cookies:
            return
        with self._lock:
            self._entries[key] = (now() + _VISITOR_TTL_SECONDS, list(cookies))


_VISITOR_CACHE = _VisitorBuvidCache()


def fetch_public(
    aid: str,
    *,
    environment: Mapping[str, Any] | None = None,
    session_factory=None,
    jitter_range: tuple[float, float] = _DEFAULT_JITTER,
) -> dict[str, Any]:
    """Fetch Bilibili public view payload via curl_cffi Chrome TLS + visitor buvid3 (never raw urllib)."""
    proxy_key = str((environment or {}).get("host") or "direct")
    visitor = _VISITOR_CACHE.get(proxy_key)
    env_payload = dict(environment or {})
    if visitor:
        env_payload["visitor_cookies"] = visitor
    try:
        with BilibiliApi.from_environment(
            env_payload,
            auth=AuthRequirement.ANONYMOUS,
            session_factory=session_factory,
            jitter_range=jitter_range,
        ) as api:
            if not visitor and session_factory is None:
                fetched = api.fetch_visitor_buvid()
                if fetched:
                    _VISITOR_CACHE.set(proxy_key, fetched)
                    api.transport._load_cookies(fetched)  # type: ignore[attr-defined]
            response = api.transport.get_json(VIEW_URL + "?aid=" + aid, headers={"Referer": "https://www.bilibili.com/"})
    except ProfileHttpError:
        raise MetricsError("unavailable") from None
    status = response.get("status")
    if status in (412, 429):
        raise MetricsError("rate_limited")
    if status != 200:
        raise MetricsError("unavailable")
    body = response.get("json")
    if not isinstance(body, dict):
        raise MetricsError("invalid_response")
    return body


def read_metrics(aid: str, uid: str, *, fetch=fetch_public) -> dict[str, int]:
    if not decimal_id(aid) or not decimal_id(uid):
        raise MetricsError("identity_mismatch")
    body = fetch(aid)
    return parse_bilibili_metrics(aid, uid, body)


class BilibiliMetricsCollector:
    """Unified MetricsCollector for Bilibili borrowing owning Profile proxy (without login cookies)."""

    def __init__(
        self,
        driver=None,
        *,
        collect: Callable[[str, str], dict[str, int]] | None = None,
        jitter_range: tuple[float, float] = _DEFAULT_JITTER,
    ) -> None:
        self.driver = driver
        self._collect = collect
        self.jitter_range = jitter_range

    def __call__(self, claim: Mapping[str, Any], *, current: Callable[[], bool], deadline: float) -> dict[str, int]:
        aid = claim["platform_work_id"]
        uid = claim["platform_account_uid"]
        if self._collect is not None:
            return self._collect(aid, uid)
        environment = None
        profile_id = claim.get("bit_profile_id")
        if self.driver is not None and isinstance(profile_id, str) and profile_id:
            try:
                raw = self.driver.read_request_environment(profile_id)
                # Strip login cookies explicitly: ANONYMOUS public read only borrows proxy + fingerprint.
                environment = {k: v for k, v in raw.items() if k != "cookie"}
            except Exception:
                environment = None
        return read_metrics(
            aid,
            uid,
            fetch=lambda target_aid: fetch_public(
                target_aid, environment=environment, jitter_range=self.jitter_range
            ),
        )
