"""Browser runtime driver protocol and unified environment profile types."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
import json
import re
import sys
from typing import Any, Callable, Mapping, Protocol, runtime_checkable
from urllib.parse import quote


def default_chrome_user_agent(platform_name: str | None = None) -> str:
    """Return a Chromium User-Agent string matching the target operating system."""
    target = (platform_name or sys.platform).lower()
    if target.startswith("win"):
        os_token = "Windows NT 10.0; Win64; x64"
    elif target == "darwin":
        os_token = "Macintosh; Intel Mac OS X 10_15_7"
    else:
        os_token = "X11; Linux x86_64"
    return (
        f"Mozilla/5.0 ({os_token}) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )


class DriverType(StrEnum):
    BITBROWSER = "bitbrowser"
    LOCAL_CHROMIUM = "local_chromium"


class IsolationLevel(StrEnum):
    ISOLATED_FINGERPRINT = "isolated_fingerprint"
    LOCAL_PROFILE = "local_profile"


class EnvironmentConfigError(RuntimeError):
    """Raised when a profile's proxy or fingerprint metadata is invalid."""


@dataclass(frozen=True)
class ProxyConfig:
    """Normalized proxy description bound to an account environment."""

    proxy_type: str = "direct"
    host: str = ""
    port: int = 0
    username: str = ""
    password: str = ""

    @property
    def is_direct(self) -> bool:
        return self.proxy_type.lower() in {"", "noproxy", "direct"}

    def to_url(self) -> str | None:
        kind = self.proxy_type.lower()
        if kind in {"", "noproxy", "direct"}:
            return None
        schemes = {"http": "http", "https": "https", "socks5": "socks5h", "socks4": "socks4a"}
        if kind not in schemes:
            raise EnvironmentConfigError("unsupported Profile proxy")
        host = self.host
        port_text = str(self.port)
        if (
            not isinstance(host, str)
            or not host
            or any(c in host for c in "/@?# \r\n")
            or not port_text.isdecimal()
            or not 0 < int(port_text) < 65536
        ):
            raise EnvironmentConfigError("incomplete Profile proxy")
        formatted_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
        auth = ""
        if self.username or self.password:
            auth = f"{quote(self.username, safe='')}:{quote(self.password, safe='')}@"
        return f"{schemes[kind]}://{auth}{formatted_host}:{int(port_text)}"

    @classmethod
    def from_raw(cls, config: Mapping[str, Any]) -> ProxyConfig:
        kind = str(config.get("proxyType") or "direct").strip().lower()
        host = str(config.get("host") or "").strip()
        raw_port = config.get("port")
        port_str = str(raw_port) if raw_port is not None else ""
        if kind not in {"", "noproxy", "direct"}:
            if not port_str.isdecimal() or not 0 < int(port_str) < 65536:
                raise EnvironmentConfigError("incomplete Profile proxy")
            port = int(port_str)
        else:
            port = int(port_str) if port_str.isdecimal() else 0
        return cls(
            proxy_type=kind or "direct",
            host=host,
            port=port,
            username=str(config.get("proxyUserName") or ""),
            password=str(config.get("proxyPassword") or ""),
        )


@dataclass(frozen=True)
class BrowserFingerprint:
    """Browser HTTP identity headers derived from an environment fingerprint."""

    user_agent: str
    languages: str = ""

    def to_headers(self, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        if not isinstance(self.user_agent, str) or not self.user_agent or "\r" in self.user_agent or "\n" in self.user_agent:
            raise EnvironmentConfigError("missing Profile user agent")
        headers: dict[str, str] = {
            "Accept": "application/json, text/plain, */*",
            **(dict(extra) if extra else {}),
            "User-Agent": self.user_agent,
        }
        chrome = re.search(r"Chrome/(\d+)", self.user_agent)
        if chrome:
            major = chrome.group(1)
            headers["Sec-CH-UA"] = f'"Chromium";v="{major}", "Google Chrome";v="{major}"'
            headers["Sec-CH-UA-Mobile"] = "?1" if "Mobile" in self.user_agent else "?0"
            platform = (
                "Windows"
                if "Windows" in self.user_agent
                else "macOS"
                if "Macintosh" in self.user_agent
                else "Android"
                if "Android" in self.user_agent
                else "Linux"
            )
            headers["Sec-CH-UA-Platform"] = json.dumps(platform)
        if isinstance(self.languages, str) and self.languages and "\r" not in self.languages and "\n" not in self.languages:
            headers["Accept-Language"] = self.languages
        return headers

    @classmethod
    def from_raw(cls, config: Mapping[str, Any]) -> BrowserFingerprint:
        fp = config.get("browserFingerPrint") or {}
        if not isinstance(fp, Mapping):
            fp = {}
        ua = fp.get("userAgent")
        if not isinstance(ua, str) or not ua or "\r" in ua or "\n" in ua:
            raise EnvironmentConfigError("missing Profile user agent")
        languages = fp.get("languages")
        lang = languages if isinstance(languages, str) and "\r" not in languages and "\n" not in languages else ""
        return cls(user_agent=ua, languages=lang)


@dataclass(frozen=True)
class EnvironmentProfile:
    """Driver-agnostic description of a browser environment."""

    driver_type: DriverType
    env_id: str
    isolation_level: IsolationLevel
    proxy: ProxyConfig
    fingerprint: BrowserFingerprint
    raw_cookies: tuple[dict[str, Any], ...] = ()

    @classmethod
    def from_raw(
        cls,
        env_id: str,
        raw: Mapping[str, Any],
        *,
        driver_type: DriverType = DriverType.BITBROWSER,
        isolation_level: IsolationLevel = IsolationLevel.ISOLATED_FINGERPRINT,
        require_cookies: bool = False,
    ) -> EnvironmentProfile:
        proxy = ProxyConfig.from_raw(raw)
        # Validate proxy URL eagerly so broken proxy configs never fall back silently.
        proxy.to_url()
        fingerprint = BrowserFingerprint.from_raw(raw)
        raw_cookie_data = raw.get("cookie")
        cookies: list[dict[str, Any]] = []
        if isinstance(raw_cookie_data, str) and raw_cookie_data.strip():
            try:
                parsed = json.loads(raw_cookie_data)
            except ValueError as exc:
                if require_cookies:
                    raise EnvironmentConfigError("missing Profile login state") from exc
                parsed = []
            if isinstance(parsed, list):
                cookies = [c for c in parsed if isinstance(c, dict)]
        elif isinstance(raw_cookie_data, list):
            cookies = [c for c in raw_cookie_data if isinstance(c, dict)]
        if require_cookies and not cookies:
            raise EnvironmentConfigError("missing Profile login state")
        return cls(
            driver_type=driver_type,
            env_id=env_id,
            isolation_level=isolation_level,
            proxy=proxy,
            fingerprint=fingerprint,
            raw_cookies=tuple(cookies),
        )


@runtime_checkable
class BrowserRuntimeDriver(Protocol):
    """Minimal browser engine contract decoupling platforms from BitBrowser."""

    driver_type: DriverType
    isolation_level: IsolationLevel

    def is_profile_closed(self, profile_id: str) -> bool: ...
    def current_profile_endpoint(self, profile_id: str) -> str: ...
    def read_request_environment(self, profile_id: str) -> dict[str, object]: ...
    def open_profile_for_check(
        self, profile_id: str, *, headless: bool = False, before_open: Callable[[], None] = ...
    ) -> str: ...
    def open_profile_for_publication(
        self, profile_id: str, *, headless: bool = False, before_open: Callable[[], None] = ...
    ) -> str: ...
    def close_profile_verified(
        self, profile_id: str, endpoint: str, *, timeout: float = 10.0, owned_only: bool = False
    ) -> bool: ...
    def publication_scene_is_closed(self, profile_id: str, endpoint: str | None) -> bool: ...
