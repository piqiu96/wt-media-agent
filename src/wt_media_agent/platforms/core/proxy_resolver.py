"""Unified proxy resolution separated by data ownership and auth requirement."""

from __future__ import annotations

from dataclasses import dataclass
import threading
import time
from typing import Any, Callable, Mapping, Protocol, Sequence

from wt_media_agent.drivers.browser.protocol import EnvironmentConfigError, ProxyConfig
from wt_media_agent.platforms.core.errors import ProfileHttpError
from wt_media_agent.platforms.core.execution import AuthRequirement


def profile_proxy(config: Mapping[str, Any]) -> str | None:
    """Validate and format a Profile proxy config into a curl_cffi proxy URL (or None for direct)."""
    if not isinstance(config, Mapping) or ("proxyType" not in config and "proxy_type" not in config):
        raise ProfileHttpError("unsupported Profile proxy")
    try:
        return ProxyConfig.from_raw(config).to_url()
    except EnvironmentConfigError as exc:
        raise ProfileHttpError(str(exc)) from None


@dataclass(frozen=True)
class ProxyResolution:
    proxy_url: str | None
    source: str
    is_direct: bool


class ProxyResolver(Protocol):
    def resolve(
        self,
        auth: AuthRequirement,
        environment: Mapping[str, Any] | None = None,
    ) -> ProxyResolution: ...


class ProfileProxyResolver:
    """Owning-Profile proxy resolver enforcing strict isolation by auth requirement.

    - ACCOUNT_READ / ACCOUNT_WRITE: strictly follows the bound Profile proxy; never substitutes
      an unrelated random proxy (prevents IP-jump / multi-account ban correlation).
    - ANONYMOUS (owned work metrics): borrows the owning Profile's proxy when configured (without
      login cookies), otherwise falls back to direct.
    """

    def __init__(self, *, reject_direct_for_account: bool = False) -> None:
        self.reject_direct_for_account = reject_direct_for_account

    def resolve(
        self,
        auth: AuthRequirement,
        environment: Mapping[str, Any] | None = None,
    ) -> ProxyResolution:
        if environment is None:
            if auth != AuthRequirement.ANONYMOUS and self.reject_direct_for_account:
                raise EnvironmentConfigError("account API requires bound Profile proxy configuration")
            return ProxyResolution(proxy_url=None, source="direct", is_direct=True)
        proxy = ProxyConfig.from_raw(environment)
        proxy_url = proxy.to_url()
        if proxy_url is None:
            if auth != AuthRequirement.ANONYMOUS and self.reject_direct_for_account:
                raise EnvironmentConfigError("direct Profile blocked under strict account isolation policy")
            return ProxyResolution(proxy_url=None, source="profile_direct", is_direct=True)
        source = "profile_proxy_anonymous" if auth == AuthRequirement.ANONYMOUS else "profile_proxy"
        return ProxyResolution(proxy_url=proxy_url, source=source, is_direct=False)


class AnonymousPoolProxyResolver(ProfileProxyResolver):
    """Extends ProfileProxyResolver with a Cloud `anonymous_pool` fallback strictly for ANONYMOUS reads.

    - ACCOUNT_READ / ACCOUNT_WRITE: NEVER touches the anonymous pool (always delegates strictly to
      the owning Profile's bound proxy).
    - ANONYMOUS: borrows the owning Profile's proxy when configured; when the Profile is direct
      (`noproxy`) or absent, selects a healthy proxy from the Cloud `anonymous_pool` round-robin
      with per-proxy cooldown support on 412/429.
    """

    def __init__(
        self,
        pool_provider: Callable[[], Sequence[Mapping[str, Any]]],
        *,
        refresh_interval: float = 300.0,
        error_retry_interval: float = 30.0,
        cooldown_seconds: float = 180.0,
        reject_direct_for_account: bool = False,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(reject_direct_for_account=reject_direct_for_account)
        self._pool_provider = pool_provider
        self._refresh_interval = refresh_interval
        self._error_retry_interval = error_retry_interval
        self._cooldown_seconds = cooldown_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._pool: list[str] = []
        self._initialized = False
        self._expires_at = 0.0
        self._cursor = 0
        self._cooldown_until: dict[str, float] = {}

    def report_rate_limited(self, proxy_url: str | None) -> None:
        """Temporarily cool down an anonymous-pool exit IP after 412/429."""
        if not proxy_url:
            return
        with self._lock:
            self._cooldown_until[proxy_url] = self._clock() + self._cooldown_seconds

    def _fetch_pool(self) -> tuple[list[str], bool]:
        urls: list[str] = []
        failed = False
        try:
            raw_items = self._pool_provider() or ()
        except Exception:  # noqa: BLE001 - never fail an anonymous read when Cloud pool fetch is unavailable
            raw_items = ()
            failed = True
        for item in raw_items:
            if not isinstance(item, Mapping):
                continue
            try:
                proxy_url = ProxyConfig.from_raw(item).to_url()
            except EnvironmentConfigError:
                continue
            if proxy_url:
                urls.append(proxy_url)
        return urls, failed

    def _pick_from_pool_locked(self, now: float) -> str | None:
        if not self._pool:
            return None
        total = len(self._pool)
        for offset in range(total):
            idx = (self._cursor + offset) % total
            candidate = self._pool[idx]
            if now >= self._cooldown_until.get(candidate, 0.0):
                self._cursor = (idx + 1) % total
                return candidate
        return None

    def _pick_anonymous(self) -> str | None:
        with self._lock:
            now = self._clock()
            if self._initialized and now < self._expires_at:
                return self._pick_from_pool_locked(now)
        # Perform potentially blocking Cloud pool refresh outside self._lock.
        urls, failed = self._fetch_pool()
        with self._lock:
            now = self._clock()
            if not failed or not self._initialized:
                self._pool = urls
            self._initialized = True
            self._expires_at = now + (self._error_retry_interval if failed else self._refresh_interval)
            return self._pick_from_pool_locked(now)

    def resolve(
        self,
        auth: AuthRequirement,
        environment: Mapping[str, Any] | None = None,
    ) -> ProxyResolution:
        base = super().resolve(auth, environment)
        # Iron rule: authenticated calls NEVER substitute an anonymous pool proxy.
        if auth != AuthRequirement.ANONYMOUS or not base.is_direct:
            return base
        pooled = self._pick_anonymous()
        if pooled is not None:
            return ProxyResolution(proxy_url=pooled, source="anonymous_pool", is_direct=False)
        return base


__all__ = [
    "AnonymousPoolProxyResolver",
    "ProfileProxyResolver",
    "ProxyResolution",
    "ProxyResolver",
    "profile_proxy",
]
