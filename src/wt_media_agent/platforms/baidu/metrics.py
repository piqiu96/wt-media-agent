"""Collect counters for an exact Baidu submission: window-free DIRECT_API first, headless BROWSER_API fallback."""

from __future__ import annotations

from time import monotonic
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from wt_media_agent.drivers.browser.session import BrowserSession, ProfileReadSession
from wt_media_agent.platforms.baidu.api import (
    BaiduPublicationClient,
    read_metrics_row,
    read_submission,
)
from wt_media_agent.platforms.baidu.identity import read_baidu_identity
from wt_media_agent.platforms.baidu.rules import (
    BaiduPublicationApiError,
    BaiduPublicationRateLimited,
    CREATOR_REFERER,
)
from wt_media_agent.platforms.core.errors import MetricsError, ProfileHttpError
from wt_media_agent.runtime.constants import PlatformId
from wt_media_agent.services.browser.account_cookie import scoped

_CREATOR_REFERER = CREATOR_REFERER
_COUNTERS = {
    "view": "read_amount",
    "like": "like_amount",
    "favorite": "collection_amount",
    "reply": "comment_amount",
}


class _DirectFallbackRequired(RuntimeError):
    pass


class BaiduMetricsCollector:
    """Baidu metrics collector: tries cached window-free DIRECT_API first, falls back to headless BROWSER_API."""

    def __init__(
        self,
        bitbrowser,
        profile_operations,
        *,
        browser_session_factory=BrowserSession,
        identity_reader=read_baidu_identity,
        client_factory=BaiduPublicationClient,
        session_cache=None,
        user_id: Callable[[], str | None] | None = None,
    ) -> None:
        self.bitbrowser = bitbrowser
        self.profile_operations = profile_operations
        self.browser_session_factory = browser_session_factory
        self.identity_reader = identity_reader
        self.client_factory = client_factory
        self.session_cache = session_cache
        self.user_id = user_id

    def _session_scope(self, claim: Mapping[str, Any]):
        if self.session_cache is None or self.user_id is None:
            return None
        user = self.user_id()
        account_id = claim.get("media_account_id")
        profile_id = claim.get("bit_profile_id")
        if not user or not account_id or not profile_id:
            return None
        return self.session_cache.scope(user, PlatformId.BAIDU, str(account_id), str(profile_id))

    def _read_direct_api(
        self,
        claim: Mapping[str, Any],
        scope,
        require_current: Callable[[], None],
    ) -> dict[str, int]:
        snapshot = self.session_cache.load(scope)
        if snapshot is None:
            raise _DirectFallbackRequired("no cached session")
        require_current()
        try:
            environment = dict(self.bitbrowser.read_request_environment(claim["bit_profile_id"]), cookie=snapshot.cookies)
        except Exception as exc:  # noqa: BLE001
            raise _DirectFallbackRequired("environment unavailable") from exc
        client = self.client_factory(environment)
        try:
            require_current()
            identity = client.read_identity()
            status = identity.get("login_status")
            if status == "rate_limited":
                raise MetricsError("rate_limited")
            if status in ("not_logged_in", "expired"):
                self.session_cache.discard(scope)
                raise _DirectFallbackRequired("session expired")
            if status != "normal":
                raise _DirectFallbackRequired("identity unavailable")
            if identity.get("platform_account_id") != claim["platform_account_uid"]:
                self.session_cache.discard(scope)
                raise _DirectFallbackRequired("identity mismatch")
            self.session_cache.verify(scope, snapshot)
            require_current()

            def fetch(url: str) -> dict[str, Any]:
                require_current()
                response = client.session.get_json(url)
                require_current()
                http_status = response.get("status")
                if http_status in (401, 403) or (isinstance(http_status, int) and 300 <= http_status < 400):
                    self.session_cache.discard(scope)
                    raise _DirectFallbackRequired("direct session rejected")
                return _checked_response(url, response, claim["platform_submission_id"])

            return _extract_counts(fetch, claim)
        except ProfileHttpError as exc:
            raise _DirectFallbackRequired("http transport unavailable") from exc
        finally:
            client.close()

    def collect_account(
        self,
        claim: Mapping[str, Any],
        *,
        current: Callable[[], bool],
        deadline: float,
    ) -> list[dict[str, Any]]:
        """Pull 1 page (20 items) of Baidu video metrics via `/pcui/article/lists`, then fall back per missed requested work."""
        from wt_media_agent.platforms.baidu.api import BaiduApi

        profile_id = claim["bit_profile_id"]
        scope = self._session_scope(claim)
        if scope is None:
            raise MetricsError("profile_unavailable")
        snapshot = self.session_cache.load(scope)
        if snapshot is None:
            raise MetricsError("auth_expired")
        try:
            environment = dict(self.bitbrowser.read_request_environment(profile_id), cookie=snapshot.cookies)
        except Exception:
            raise MetricsError("profile_unavailable") from None

        works = list(claim.get("works") or [])
        requested_set = {str(w) for w in (claim.get("requested_work_ids") or [])}
        items: list[dict[str, Any]] = []
        with self.profile_operations.acquire(profile_id):
            with BaiduApi.from_environment(environment) as api:
                if not current():
                    return items
                page_stats = api.read_account_metrics_page(page=1, page_size=20)
                matched: set[str] = set()
                for w in works:
                    wid = str(w.get("work_id") or "")
                    nid = str(w.get("platform_work_id") or "")
                    sub_id = str(w.get("platform_submission_id") or "")
                    counts = page_stats.get(sub_id) or page_stats.get(nid)
                    if wid and nid and counts is not None:
                        matched.add(wid)
                        items.append({"work_id": wid, "platform_work_id": nid, "counts": counts})

                # Fallback only for user-selected works NOT present in page 1 (serial, bounded).
                fallback_count = 0
                for w in works:
                    if fallback_count >= 10 or not current() or monotonic() >= deadline:
                        break
                    wid = str(w.get("work_id") or "")
                    nid = str(w.get("platform_work_id") or "")
                    sub_id = str(w.get("platform_submission_id") or "")
                    title = str(w.get("title") or "")
                    if wid not in requested_set or wid in matched or not sub_id or not nid or not title:
                        continue
                    fallback_count += 1
                    try:
                        row = api.read_metrics_row(title, sub_id, nid)
                        counts = {dst: row[src] for dst, src in _COUNTERS.items() if type(row.get(src)) is int}
                        if "view" in counts:
                            items.append({"work_id": wid, "platform_work_id": nid, "counts": counts})
                    except MetricsError as exc:
                        if exc.code in ("rate_limited", "auth_expired"):
                            raise
                        items.append({"work_id": wid, "platform_work_id": nid, "error": exc.code})
        return items

    def __call__(self, claim: Mapping[str, Any], *, current: Callable[[], bool], deadline: float) -> dict[str, int]:
        from playwright.sync_api import Error as PlaywrightError

        profile_id = claim["bit_profile_id"]

        def require_current():
            if not current():
                raise MetricsError("profile_unavailable")
            if monotonic() >= deadline:
                raise MetricsError("invalid_response")

        scope = self._session_scope(claim)
        try:
            with self.profile_operations.acquire(profile_id):
                # 1. Window-free DIRECT_API first when a cached session exists (never opens a browser window).
                if scope is not None:
                    try:
                        require_current()
                        return self._read_direct_api(claim, scope, require_current)
                    except _DirectFallbackRequired:
                        pass
                    except MetricsError:
                        raise
                    except (OSError, RuntimeError):
                        pass

                # 2. Fall back to headless BROWSER_API under the same profile lock and refresh the session cache.
                require_current()
                matches = [p for p in self.bitbrowser.scan_profiles().profiles if p.bit_profile_id == profile_id]
                if len(matches) != 1 or matches[0].main_user_id != claim["bit_main_user_id"]:
                    raise MetricsError("identity_mismatch")
                require_current()
                resources = ProfileReadSession(
                    self.bitbrowser,
                    profile_id,
                    api_first=True,
                    protect_owned=True,
                    headless=True,
                    before_open=require_current,
                )
                with resources.browser() as endpoint:
                    counts = self._read(endpoint, claim, require_current, deadline, scope=scope, current=current)
                if not resources.closed:
                    raise MetricsError("profile_unavailable")
                return counts
        except (PlaywrightError, OSError, RuntimeError):
            raise MetricsError("profile_unavailable") from None

    def _read(self, endpoint, claim, require_current, deadline, *, scope=None, current=lambda: True):
        try:
            session = self.browser_session_factory(endpoint, connect_timeout_ms=_request_timeout(deadline, 30000))
        except ValueError:
            raise MetricsError("profile_unavailable") from None
        with session as browser:
            page = browser.page
            try:
                require_current()
                try:
                    identity = self.identity_reader(
                        endpoint,
                        browser_context=page.context,
                        timeout_ms=_request_timeout(deadline, 15000),
                    )
                except ValueError:
                    raise MetricsError("invalid_response") from None
                if identity.get("login_status") == "rate_limited":
                    raise MetricsError("rate_limited")
                if identity.get("login_status") != "normal":
                    raise MetricsError("profile_unavailable")
                if identity.get("platform_account_id") != claim["platform_account_uid"]:
                    raise MetricsError("identity_mismatch")
                if scope is not None and self.session_cache is not None and current():
                    try:
                        cookies = scoped(page.context.cookies(), PlatformId.BAIDU)
                        if cookies and current():
                            self.session_cache.save(scope, cookies)
                    except Exception:  # noqa: BLE001
                        pass
                require_current()
                return _read_counts(page, claim, require_current, min(deadline, monotonic() + 40))
            finally:
                page.close()


def _request_timeout(deadline: float, maximum: int) -> int:
    remaining = int((deadline - monotonic()) * 1000)
    if remaining <= 0:
        raise MetricsError("invalid_response")
    return min(remaining, maximum)


def _checked_response(url: str, response: Mapping[str, Any], submission_id: str) -> dict[str, Any]:
    status = response.get("status")
    if status in (401, 403) or (isinstance(status, int) and 300 <= status < 400):
        raise MetricsError("profile_unavailable")
    if status == 429:
        raise MetricsError("rate_limited")
    body = response.get("json")
    if (
        urlsplit(url).path == "/pcui/article/auditinfodetail"
        and isinstance(body, dict)
        and type(body.get("errno")) is int
        and body["errno"] == 0
    ):
        row = body.get("data")
        if isinstance(row, dict) and "id" in row and row["id"] != submission_id:
            raise MetricsError("identity_mismatch")
    return {"status": status, "json": body}


def _extract_counts(fetch: Callable[[str], Mapping[str, Any]], claim: Mapping[str, Any]) -> dict[str, int]:
    submission_id = claim["platform_submission_id"]
    try:
        row = read_submission(fetch, submission_id)
    except BaiduPublicationRateLimited:
        raise MetricsError("rate_limited") from None
    except BaiduPublicationApiError:
        raise MetricsError("invalid_response") from None

    if "nid" not in row:
        raise MetricsError("invalid_response")
    if row["nid"] != claim["platform_work_id"]:
        raise MetricsError("identity_mismatch")
    published = row.get("is_published")
    if type(published) is int and published == 0 and row.get("status") == "deleted":
        raise MetricsError("work_deleted")
    if row.get("status") != "publish" or type(published) is not int or published != 1:
        raise MetricsError("invalid_response")
    title = row.get("title")
    if not isinstance(title, str) or not title.strip() or len(title) > 255:
        raise MetricsError("invalid_response")
    stats = read_metrics_row(fetch, title, submission_id, claim["platform_work_id"])
    counts = {metric: stats[field] for metric, field in _COUNTERS.items() if field in stats}
    if "view" not in counts or any(type(n) is not int or not 0 <= n <= 9007199254740991 for n in counts.values()):
        raise MetricsError("invalid_response")
    return counts


def _read_counts(page, claim, require_current, deadline) -> dict[str, int]:
    submission_id = claim["platform_submission_id"]

    def fetch(url: str) -> dict[str, Any]:
        require_current()
        response = page.request.get(
            url,
            headers={"Referer": _CREATOR_REFERER},
            max_redirects=0,
            timeout=_request_timeout(deadline, 15000),
        )
        require_current()
        if response.status in (401, 403) or 300 <= response.status < 400:
            raise MetricsError("profile_unavailable")
        if response.status == 429:
            raise MetricsError("rate_limited")
        try:
            body = response.json() if response.status == 200 else None
        except ValueError:
            raise MetricsError("invalid_response") from None
        return _checked_response(url, {"status": response.status, "json": body}, submission_id)

    return _extract_counts(fetch, claim)
