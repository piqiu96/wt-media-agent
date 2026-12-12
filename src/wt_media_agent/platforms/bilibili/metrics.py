"""Bilibili metrics collection via creator `/x/web/archives` (account-level, Profile proxy + cached cookies)."""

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
from wt_media_agent.platforms.core.errors import MetricsError, ProfileHttpError
from wt_media_agent.platforms.core.execution import AuthRequirement
from wt_media_agent.runtime.constants import PlatformId

_VISITOR_TTL_SECONDS = 6 * 3600
_DEFAULT_JITTER = (1.0, 2.5)
_MAX_FALLBACK_WORKS = 10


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
    proxy_resolver=None,
    jitter_range: tuple[float, float] = _DEFAULT_JITTER,
) -> dict[str, Any]:
    """Fetch Bilibili public view payload via curl_cffi Chrome TLS + visitor buvid3 (never raw urllib)."""
    proxy_key = str((environment or {}).get("host") or "direct")
    visitor = _VISITOR_CACHE.get(proxy_key)
    env_payload = dict(environment or {})
    if visitor:
        env_payload["visitor_cookies"] = visitor
    used_proxy: str | None = None
    try:
        with BilibiliApi.from_environment(
            env_payload,
            auth=AuthRequirement.ANONYMOUS,
            session_factory=session_factory,
            proxy_resolver=proxy_resolver,
            jitter_range=jitter_range,
        ) as api:
            used_proxy = getattr(api.transport, "proxy", None)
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
        if proxy_resolver is not None and hasattr(proxy_resolver, "report_rate_limited"):
            proxy_resolver.report_rate_limited(used_proxy)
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
    """Bilibili metrics collector: uses creator `/x/web/archives` over owning Profile proxy + cookies."""

    def __init__(
        self,
        driver=None,
        *,
        collect: Callable[[str, str], dict[str, int]] | None = None,
        proxy_resolver=None,
        session_cache=None,
        user_id: Callable[[], str | None] | None = None,
        jitter_range: tuple[float, float] = _DEFAULT_JITTER,
    ) -> None:
        self.driver = driver
        self._collect = collect
        self.proxy_resolver = proxy_resolver
        self.session_cache = session_cache
        self.user_id = user_id
        self.jitter_range = jitter_range

    def _load_account_environment(self, claim: Mapping[str, Any]) -> dict[str, Any] | None:
        profile_id = claim.get("bit_profile_id")
        if self.driver is None or not isinstance(profile_id, str) or not profile_id:
            return None
        try:
            env = dict(self.driver.read_request_environment(profile_id))
        except Exception:
            return None
        # Prefer fresh encrypted session cache cookies when present.
        if self.session_cache is not None and self.user_id is not None:
            uid = self.user_id()
            acc_id = claim.get("media_account_id")
            if uid and acc_id:
                try:
                    scope = self.session_cache.scope(str(uid), PlatformId.BILIBILI, str(acc_id), profile_id)
                    snap = self.session_cache.load(scope)
                    if snap is not None and snap.cookies:
                        env["cookie"] = snap.cookies
                except Exception:
                    pass
        return env

    def collect_account(
        self,
        claim: Mapping[str, Any],
        *,
        current: Callable[[], bool],
        deadline: float,
    ) -> list[dict[str, Any]]:
        """Pull 1 page (20 items) via `/x/web/archives`, then individually fall back only for missed requested works."""
        env = self._load_account_environment(claim)
        if env is None or not env.get("cookie"):
            raise MetricsError("profile_unavailable")
        uid = str(claim.get("platform_account_uid") or "")
        works = list(claim.get("works") or [])
        requested_set = {str(w) for w in (claim.get("requested_work_ids") or [])}
        items: list[dict[str, Any]] = []

        with BilibiliApi.from_environment(
            env,
            auth=AuthRequirement.ACCOUNT_READ,
            jitter_range=self.jitter_range,
        ) as api:
            if not current():
                return items
            page_stats = api.read_creator_archives(pn=1, ps=20)
            matched_work_ids: set[str] = set()
            for w in works:
                wid = str(w.get("work_id") or "")
                aid = str(w.get("platform_work_id") or "")
                if not wid or not aid:
                    continue
                counts = page_stats.get(aid)
                if counts is not None:
                    matched_work_ids.add(wid)
                    items.append({"work_id": wid, "platform_work_id": aid, "counts": counts})

            # Fallback only for user-selected works NOT present in page 1 (serial, bounded).
            fallback_count = 0
            for w in works:
                if fallback_count >= _MAX_FALLBACK_WORKS or not current() or time.monotonic() >= deadline:
                    break
                wid = str(w.get("work_id") or "")
                aid = str(w.get("platform_work_id") or "")
                if wid not in requested_set or wid in matched_work_ids or not aid:
                    continue
                fallback_count += 1
                try:
                    counts = api.read_public_metrics(aid, uid)
                    items.append({"work_id": wid, "platform_work_id": aid, "counts": counts})
                except MetricsError as exc:
                    if exc.code in ("rate_limited", "auth_expired"):
                        raise
                    items.append({"work_id": wid, "platform_work_id": aid, "error": exc.code})
        return items

    def __call__(self, claim: Mapping[str, Any], *, current: Callable[[], bool], deadline: float) -> dict[str, int]:
        aid = claim["platform_work_id"]
        uid = claim["platform_account_uid"]
        if self._collect is not None:
            return self._collect(aid, uid)
        env = self._load_account_environment(claim)
        # Prefer authenticated creator archives over the account's own residential proxy when full profile env + cookies exist.
        if env is not None and env.get("cookie") and (env.get("user_agent") or env.get("userAgent")):
            try:
                with BilibiliApi.from_environment(
                    env,
                    auth=AuthRequirement.ACCOUNT_READ,
                    jitter_range=self.jitter_range,
                ) as api:
                    page_stats = api.read_creator_archives(pn=1, ps=20)
                    if aid in page_stats:
                        return page_stats[aid]
                    return api.read_public_metrics(aid, uid)
            except ProfileHttpError:
                pass
        # Fallback: borrow proxy without cookies when no cached cookies exist.
        stripped = {k: v for k, v in env.items() if k != "cookie"} if env else None
        kwargs: dict[str, Any] = {"environment": stripped, "jitter_range": self.jitter_range}
        if self.proxy_resolver is not None:
            kwargs["proxy_resolver"] = self.proxy_resolver
        return read_metrics(
            aid,
            uid,
            fetch=lambda target_aid: fetch_public(target_aid, **kwargs),
        )
