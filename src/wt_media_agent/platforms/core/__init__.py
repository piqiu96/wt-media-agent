"""Shared platform core abstractions (ADR-0001)."""

from wt_media_agent.platforms.core.api_client import (
    BasePlatformApiClient,
    BrowserPageTransport,
    DirectHttpTransport,
    HttpTransport,
)
from wt_media_agent.platforms.core.contracts import (
    IdentityProvider,
    InteractionProvider,
    MetricsCollector,
    PlatformEntry,
    PlatformManifest,
    PlatformRegistry,
)
from wt_media_agent.platforms.core.dom_operator import DomOperator, SelectorSpec
from wt_media_agent.platforms.core.errors import (
    DomSelectorBroken,
    InteractionBrowserError,
    MetricsError,
    PlatformApiError,
    PlatformAuthError,
    PlatformError,
    PlatformRateLimitedError,
    RiskSignal,
)
from wt_media_agent.platforms.core.execution import AuthRequirement, ExecutionMode, run_api_first
from wt_media_agent.platforms.core.proxy_resolver import (
    ProfileProxyResolver,
    ProxyResolution,
    ProxyResolver,
)

__all__ = [
    "AuthRequirement",
    "BasePlatformApiClient",
    "BrowserPageTransport",
    "DirectHttpTransport",
    "DomOperator",
    "DomSelectorBroken",
    "ExecutionMode",
    "HttpTransport",
    "IdentityProvider",
    "InteractionBrowserError",
    "InteractionProvider",
    "MetricsCollector",
    "MetricsError",
    "PlatformApiError",
    "PlatformAuthError",
    "PlatformEntry",
    "PlatformError",
    "PlatformManifest",
    "PlatformRateLimitedError",
    "PlatformRegistry",
    "ProfileProxyResolver",
    "ProxyResolution",
    "ProxyResolver",
    "RiskSignal",
    "SelectorSpec",
    "run_api_first",
]
