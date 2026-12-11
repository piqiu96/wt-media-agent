"""Browser driver abstraction layer (BitBrowser + Local Chromium + CDP session)."""

from wt_media_agent.drivers.browser.bitbrowser import (
    BitBrowserClient,
    BitBrowserError,
    BitBrowserIdentityError,
    BitBrowserResponseError,
    BitBrowserUnavailableError,
    BitProfile,
    ProfileSnapshot,
    bitbrowser_from_config,
)
from wt_media_agent.drivers.browser.local_chromium import LocalBrowserDriver, LocalProfileConfig
from wt_media_agent.drivers.browser.protocol import (
    BrowserFingerprint,
    BrowserRuntimeDriver,
    DriverType,
    EnvironmentConfigError,
    EnvironmentProfile,
    IsolationLevel,
    ProxyConfig,
)
from wt_media_agent.drivers.browser.session import (
    BrowserSession,
    ProfileReadSession,
    ProfileWindowOccupied,
)

BitBrowserDriver = BitBrowserClient

__all__ = [
    "BitBrowserClient",
    "BitBrowserDriver",
    "BitBrowserError",
    "BitBrowserIdentityError",
    "BitBrowserResponseError",
    "BitBrowserUnavailableError",
    "BitProfile",
    "BrowserFingerprint",
    "BrowserRuntimeDriver",
    "BrowserSession",
    "DriverType",
    "EnvironmentConfigError",
    "EnvironmentProfile",
    "IsolationLevel",
    "LocalBrowserDriver",
    "LocalProfileConfig",
    "ProfileReadSession",
    "ProfileSnapshot",
    "ProfileWindowOccupied",
    "ProxyConfig",
    "bitbrowser_from_config",
]
