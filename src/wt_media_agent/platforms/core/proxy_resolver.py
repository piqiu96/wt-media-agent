"""Unified proxy resolution separated by data ownership and auth requirement."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Protocol

from wt_media_agent.drivers.browser.protocol import EnvironmentConfigError, ProxyConfig
from wt_media_agent.platforms.core.execution import AuthRequirement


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
    """Phase 1 proxy resolver: reuse owning account's Profile proxy without cross-account leakage.

    - ACCOUNT_READ / ACCOUNT_WRITE: strictly follows the bound Profile proxy; never substitutes
      an unrelated random proxy (prevents IP-jump / multi-account ban correlation).
    - ANONYMOUS (owned work metrics): borrows the owning Profile's proxy when configured (without
      login cookies), otherwise falls back to direct. Reserved extension seam for Phase 3
      Cloud `anonymous_pool`.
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
