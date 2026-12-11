"""Xiaohongshu metrics collector: window-free DIRECT_API first, headless BROWSER_API fallback."""

from __future__ import annotations

from time import monotonic
from typing import Any, Callable, Mapping

from wt_media_agent.drivers.browser.session import BrowserSession, ProfileReadSession
from wt_media_agent.platforms.core.api_client import BrowserPageTransport
from wt_media_agent.platforms.core.errors import MetricsError, ProfileHttpError
from wt_media_agent.platforms.xhs.api import XHS_COOKIE_DOMAINS, XhsApi
from wt_media_agent.platforms.xhs.rules import XHS_CREATOR_ORIGIN
from wt_media_agent.runtime.constants import PlatformId
from wt_media_agent.services.browser.account_cookie import scoped


class XhsMetricsCollector:
    """Collects Xiaohongshu note metrics via DIRECT_API cache first, then headless BROWSER_API."""

    def __init__(
        self,
        driver,
        profile_operations,
        *,
        browser_session_factory=BrowserSession,
        api_factory=XhsApi.from_environment,
        session_cache=None,
        user_id: Callable[[], str | None] | None = None,
    ) -> None:
        self.driver = driver
        self.profile_operations = profile_operations
        self.browser_session_factory = browser_session_factory
        self.api_factory = api_factory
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
        return self.session_cache.scope(user, PlatformId.XHS, str(account_id), str(profile_id))

    def __call__(self, claim: Mapping[str, Any], *, current: Callable[[], bool], deadline: float) -> dict[str, int]:
        from playwright.sync_api import Error as PlaywrightError

        def require_current() -> None:
            if not current():
                raise MetricsError("profile_unavailable")
            if monotonic() >= deadline:
                raise MetricsError("invalid_response")

        scope = self._session_scope(claim)
        profile_id = str(claim["bit_profile_id"])
        note_id = str(claim["platform_work_id"])
        expected_uid = str(claim["platform_account_uid"])

        try:
            with self.profile_operations.acquire(profile_id):
                # 1. Try window-free DIRECT_API first under the profile lock (never opens a window).
                if scope is not None:
                    snapshot = self.session_cache.load(scope)
                    if snapshot is not None:
                        try:
                            require_current()
                            env = dict(self.driver.read_request_environment(profile_id), cookie=snapshot.cookies)
                            with self.api_factory(env) as api:
                                identity = api.read_identity()
                                status = identity.get("login_status")
                                if status == "rate_limited":
                                    raise MetricsError("rate_limited")
                                if status == "normal" and identity.get("platform_account_id") == expected_uid:
                                    self.session_cache.verify(scope, snapshot)
                                    return api.read_note_metrics(note_id)
                                if status in {"not_logged_in", "expired"} or (
                                    status == "normal" and identity.get("platform_account_id") != expected_uid
                                ):
                                    self.session_cache.discard(scope)
                        except MetricsError:
                            raise
                        except (ProfileHttpError, OSError, RuntimeError):
                            pass

                # 2. Fall back to headless BROWSER_API and refresh session cache.
                require_current()
                expected_main_user = claim.get("bit_main_user_id")
                if expected_main_user is not None:
                    matches = [p for p in self.driver.scan_profiles().profiles if p.bit_profile_id == profile_id]
                    if len(matches) != 1 or matches[0].main_user_id != expected_main_user:
                        raise MetricsError("identity_mismatch")
                require_current()
                resources = ProfileReadSession(
                    self.driver,
                    profile_id,
                    api_first=True,
                    protect_owned=True,
                    headless=True,
                    before_open=require_current,
                )
                with resources.browser() as endpoint, self.browser_session_factory(endpoint) as browser:
                    page = browser.page
                    try:
                        api = XhsApi(
                            BrowserPageTransport(
                                page,
                                default_headers={"Referer": XHS_CREATOR_ORIGIN + "/"},
                                cookie_domains=XHS_COOKIE_DOMAINS,
                            )
                        )
                        identity = api.read_identity()
                        if identity.get("login_status") == "rate_limited":
                            raise MetricsError("rate_limited")
                        if identity.get("login_status") != "normal":
                            raise MetricsError("profile_unavailable")
                        if identity.get("platform_account_id") != expected_uid:
                            raise MetricsError("identity_mismatch")
                        if scope is not None and self.session_cache is not None and current():
                            fresh = scoped(page.context.cookies(), PlatformId.XHS)
                            if fresh:
                                self.session_cache.save(scope, fresh)
                        counts = api.read_note_metrics(note_id)
                    finally:
                        page.close()
                if not resources.closed:
                    raise MetricsError("profile_unavailable")
                return counts
        except (PlaywrightError, OSError, RuntimeError):
            raise MetricsError("profile_unavailable") from None


__all__ = ["XhsMetricsCollector"]
