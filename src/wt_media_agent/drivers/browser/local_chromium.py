"""Local Chromium browser driver skeleton (reserved for Phase 3 activation)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from wt_media_agent.drivers.browser.protocol import (
    BrowserFingerprint,
    DriverType,
    EnvironmentProfile,
    IsolationLevel,
    ProxyConfig,
)

DEFAULT_LOCAL_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


@dataclass(frozen=True)
class LocalProfileConfig:
    profile_id: str
    user_data_dir: Path
    proxy: ProxyConfig = ProxyConfig()
    fingerprint: BrowserFingerprint = BrowserFingerprint(
        user_agent=DEFAULT_LOCAL_USER_AGENT,
        languages="zh-CN,zh;q=0.9,en;q=0.8",
    )


class LocalBrowserDriver:
    """Driver-agnostic local Chromium adapter stub conforming to BrowserRuntimeDriver."""

    driver_type: DriverType = DriverType.LOCAL_CHROMIUM
    isolation_level: IsolationLevel = IsolationLevel.LOCAL_PROFILE

    def __init__(self, profiles: dict[str, LocalProfileConfig] | None = None) -> None:
        self._profiles: dict[str, LocalProfileConfig] = dict(profiles or {})

    def register_profile(self, config: LocalProfileConfig) -> None:
        self._profiles[config.profile_id] = config

    def environment_profile(self, profile_id: str) -> EnvironmentProfile:
        cfg = self._profiles[profile_id]
        return EnvironmentProfile(
            driver_type=self.driver_type,
            env_id=cfg.profile_id,
            isolation_level=self.isolation_level,
            proxy=cfg.proxy,
            fingerprint=cfg.fingerprint,
        )

    def is_profile_closed(self, profile_id: str) -> bool:
        return True

    def current_profile_endpoint(self, profile_id: str) -> str:
        return ""

    def read_request_environment(self, profile_id: str) -> dict[str, object]:
        cfg = self._profiles[profile_id]
        return {
            "proxyType": cfg.proxy.proxy_type,
            "host": cfg.proxy.host,
            "port": cfg.proxy.port,
            "proxyUserName": cfg.proxy.username,
            "proxyPassword": cfg.proxy.password,
            "browserFingerPrint": {
                "userAgent": cfg.fingerprint.user_agent,
                "languages": cfg.fingerprint.languages,
            },
            "cookie": [],
        }

    def open_profile_for_check(
        self, profile_id: str, *, headless: bool = False, before_open: Callable[[], None] = lambda: None
    ) -> str:
        raise NotImplementedError("LocalBrowserDriver browser launch is reserved for Phase 3")

    def open_profile_for_publication(
        self, profile_id: str, *, headless: bool = False, before_open: Callable[[], None] = lambda: None
    ) -> str:
        raise NotImplementedError("LocalBrowserDriver browser launch is reserved for Phase 3")

    def close_profile_verified(
        self, profile_id: str, endpoint: str, *, timeout: float = 10.0, owned_only: bool = False
    ) -> bool:
        return True

    def publication_scene_is_closed(self, profile_id: str, endpoint: str | None) -> bool:
        return True
