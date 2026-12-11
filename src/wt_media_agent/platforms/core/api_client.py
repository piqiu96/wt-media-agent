"""Shared platform HTTP transport and BasePlatformApiClient (DIRECT_API + BROWSER_API)."""

from __future__ import annotations

import json
import random
import threading
import time
from typing import Any, Callable, Mapping, Protocol
from urllib.parse import urlsplit

from wt_media_agent.drivers.browser.protocol import (
    BrowserFingerprint,
    EnvironmentConfigError,
    default_chrome_user_agent,
)
from wt_media_agent.platforms.core.errors import PlatformApiError, PlatformRateLimitedError
from wt_media_agent.platforms.core.execution import AuthRequirement
from wt_media_agent.platforms.core.proxy_resolver import ProfileProxyResolver, ProxyResolver
from wt_media_agent.platforms.core.errors import ProfileHttpError

DEFAULT_CHROME_UA = default_chrome_user_agent()
DEFAULT_ACCEPT_LANGUAGE = "zh-CN,zh;q=0.9,en;q=0.8"
MAX_RESPONSE_BYTES = 4 * 1024 * 1024


class HttpTransport(Protocol):
    """Minimal transport interface shared by DIRECT_API (curl_cffi) and BROWSER_API (Playwright)."""

    def get_json(
        self, url: str, *, headers: Mapping[str, str] | None = None, timeout: float = 15.0
    ) -> dict[str, Any]: ...

    def post_form(
        self,
        url: str,
        data: Mapping[str, Any],
        *,
        headers: Mapping[str, str] | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]: ...

    def post_json(
        self,
        url: str,
        payload: Mapping[str, Any],
        *,
        headers: Mapping[str, str] | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]: ...

    def close(self) -> None: ...


class _IpPacer:
    """Thread-safe per-exit-IP request pacer with random jitter to prevent burst rate-limits."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next_allowed: dict[str, float] = {}

    def wait(
        self,
        key: str,
        min_interval: float,
        max_interval: float,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_interval <= 0:
            return
        with self._lock:
            now = clock()
            due = self._next_allowed.get(key, 0.0)
            delay = max(0.0, due - now)
            jitter = random.uniform(min_interval, max_interval) if max_interval > min_interval else min_interval
            self._next_allowed[key] = max(now, due) + jitter
        if delay > 0:
            sleep(delay)


_GLOBAL_PACER = _IpPacer()


class DirectHttpTransport:
    """curl_cffi-backed isolated transport enforcing proxy, TLS fingerprint, and endpoint allowlist."""

    def __init__(
        self,
        environment: Mapping[str, Any] | None,
        *,
        allowed_endpoints: set[tuple[str, str]] | frozenset[tuple[str, str]],
        cookie_domains: set[str] | frozenset[str] = frozenset(),
        auth: AuthRequirement = AuthRequirement.ACCOUNT_READ,
        headers: Mapping[str, str] | None = None,
        proxy_resolver: ProxyResolver | None = None,
        session_factory=None,
        jitter_range: tuple[float, float] = (0.0, 0.0),
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.allowed_endpoints = frozenset(allowed_endpoints)
        self.cookie_domains = frozenset(cookie_domains)
        self.auth = auth
        self.jitter_range = jitter_range
        self._sleep = sleep
        resolver = proxy_resolver or ProfileProxyResolver()
        try:
            resolution = resolver.resolve(auth, environment)
            if environment is not None and isinstance(environment.get("browserFingerPrint"), Mapping):
                fingerprint = BrowserFingerprint.from_raw(environment)
            elif auth == AuthRequirement.ANONYMOUS:
                fingerprint = BrowserFingerprint(user_agent=DEFAULT_CHROME_UA, languages=DEFAULT_ACCEPT_LANGUAGE)
            else:
                raise EnvironmentConfigError("missing Profile user agent")
            self.headers = fingerprint.to_headers(headers)
        except EnvironmentConfigError as exc:
            raise ProfileHttpError(str(exc)) from None

        self.proxy = resolution.proxy_url
        self.proxy_source = resolution.source
        if session_factory is None:
            from curl_cffi.requests import Session

            session_factory = Session
        self.session = session_factory(trust_env=False)

        self._cookies: dict[str, str] = {}
        if auth != AuthRequirement.ANONYMOUS:
            cookies = self._parse_cookies(environment)
            self._load_cookies(cookies)
        elif environment and environment.get("visitor_cookies"):
            self._load_cookies(environment["visitor_cookies"])

    @staticmethod
    def _parse_cookies(environment: Mapping[str, Any] | None) -> list[dict[str, Any]]:
        if not environment:
            raise ProfileHttpError("missing Profile login state")
        try:
            cookies = environment.get("cookie")
            if isinstance(cookies, str):
                cookies = json.loads(cookies)
            if not isinstance(cookies, list) or not cookies:
                raise ValueError()
            return cookies
        except (ValueError, TypeError):
            raise ProfileHttpError("missing Profile login state") from None

    def _load_cookies(self, cookies: Any) -> None:
        if not isinstance(cookies, (list, tuple)):
            return
        now = time.time()
        for cookie in cookies:
            if not isinstance(cookie, dict):
                continue
            expires = cookie.get("expires", cookie.get("expirationDate"))
            if isinstance(expires, (int, float)) and expires > 0 and expires <= now:
                continue
            domain = str(cookie.get("domain", "")).lstrip(".")
            if self.cookie_domains and not any(
                domain == root or domain.endswith("." + root) for root in self.cookie_domains
            ):
                continue
            if cookie.get("name") and isinstance(cookie.get("value"), str):
                self._cookies[str(cookie["name"])] = cookie["value"]
                self.session.cookies.set(
                    cookie["name"],
                    cookie["value"],
                    domain=cookie.get("domain", ""),
                    path=cookie.get("path") or "/",
                )

    def _validate_url(self, url: str) -> None:
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or (parsed.netloc, parsed.path) not in self.allowed_endpoints
            or parsed.fragment
            or parsed.username
        ):
            raise ProfileHttpError("unexpected platform endpoint")

    def _pace(self) -> None:
        low, high = self.jitter_range
        if high > 0:
            _GLOBAL_PACER.wait(self.proxy or "direct", low, high, sleep=self._sleep)

    def _request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        data: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        self._validate_url(url)
        self._pace()
        merged_headers = {**self.headers, **(dict(headers) if headers else {})}
        kwargs: dict[str, Any] = {
            "headers": merged_headers,
            "proxy": self.proxy,
            "impersonate": "chrome",
            "default_headers": False,
            "timeout": timeout,
            "allow_redirects": False,
        }
        if data is not None:
            kwargs["data"] = data
        if json_body is not None:
            kwargs["json"] = json_body
        try:
            caller = getattr(self.session, method.lower())
            response = caller(url, **kwargs)
            if len(response.content) > MAX_RESPONSE_BYTES:
                raise ProfileHttpError("platform response too large")
            try:
                value = response.json()
            except ValueError:
                value = None
            result: dict[str, Any] = {"status": response.status_code, "json": value}
            if 300 <= response.status_code < 400:
                result["location"] = response.headers.get("location", "")
            return result
        except ProfileHttpError:
            raise
        except Exception:
            raise ProfileHttpError("platform request unavailable") from None

    def get_json(
        self, url: str, *, headers: Mapping[str, str] | None = None, timeout: float = 15.0
    ) -> dict[str, Any]:
        return self._request("GET", url, headers=headers, timeout=timeout)

    def post_form(
        self,
        url: str,
        data: Mapping[str, Any],
        *,
        headers: Mapping[str, str] | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        return self._request("POST", url, headers=headers, data=data, timeout=timeout)

    def post_json(
        self,
        url: str,
        payload: Mapping[str, Any],
        *,
        headers: Mapping[str, str] | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        return self._request("POST", url, headers=headers, json_body=payload, timeout=timeout)

    def cookie_value(self, name: str) -> str:
        return self._cookies.get(name, "")

    def close(self) -> None:
        self.session.close()


class BrowserPageTransport:
    """BROWSER_API transport backed by a headless Playwright page's network context."""

    def __init__(
        self,
        page,
        *,
        default_headers: Mapping[str, str] | None = None,
        cookie_domains: set[str] | frozenset[str] = frozenset(),
        timeout_ms: int = 15000,
    ) -> None:
        self.page = page
        self.default_headers = dict(default_headers or {})
        self.cookie_domains = frozenset(cookie_domains)
        self.timeout_ms = timeout_ms

    def _merge(self, headers: Mapping[str, str] | None) -> dict[str, str]:
        return {**self.default_headers, **(dict(headers) if headers else {})}

    def _wrap(self, response) -> dict[str, Any]:
        try:
            value = response.json() if response.status == 200 else None
        except ValueError:
            value = None
        result: dict[str, Any] = {"status": response.status, "json": value}
        location = response.headers.get("location") if hasattr(response, "headers") else None
        if location:
            result["location"] = location
        return result

    def get_json(
        self, url: str, *, headers: Mapping[str, str] | None = None, timeout: float = 15.0
    ) -> dict[str, Any]:
        from playwright.sync_api import Error as PlaywrightError

        try:
            response = self.page.request.get(
                url,
                headers=self._merge(headers),
                max_redirects=0,
                timeout=min(self.timeout_ms, int(timeout * 1000)),
            )
            return self._wrap(response)
        except PlaywrightError:
            raise PlatformApiError("browser request unavailable") from None

    def post_form(
        self,
        url: str,
        data: Mapping[str, Any],
        *,
        headers: Mapping[str, str] | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        from playwright.sync_api import Error as PlaywrightError

        try:
            response = self.page.request.post(
                url,
                form=dict(data),
                headers=self._merge(headers),
                max_redirects=0,
                timeout=min(self.timeout_ms, int(timeout * 1000)),
            )
            return self._wrap(response)
        except PlaywrightError:
            raise PlatformApiError("browser request unavailable") from None

    def post_json(
        self,
        url: str,
        payload: Mapping[str, Any],
        *,
        headers: Mapping[str, str] | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        from playwright.sync_api import Error as PlaywrightError

        try:
            response = self.page.request.post(
                url,
                data=json.dumps(payload),
                headers={"Content-Type": "application/json", **self._merge(headers)},
                max_redirects=0,
                timeout=min(self.timeout_ms, int(timeout * 1000)),
            )
            return self._wrap(response)
        except PlaywrightError:
            raise PlatformApiError("browser request unavailable") from None

    def cookie_value(self, name: str) -> str:
        try:
            cookies = self.page.context.cookies()
        except Exception:  # noqa: BLE001
            return ""
        now = time.time()
        for item in cookies or ():
            if not isinstance(item, dict) or item.get("name") != name or not isinstance(item.get("value"), str):
                continue
            expires = item.get("expires", item.get("expirationDate"))
            if isinstance(expires, (int, float)) and expires > 0 and expires <= now:
                continue
            domain = str(item.get("domain", "")).lower().lstrip(".")
            if self.cookie_domains and not any(
                domain == root or domain.endswith("." + root) for root in self.cookie_domains
            ):
                continue
            return item["value"]
        return ""

    def close(self) -> None:
        # Page lifetime is owned by the caller's BrowserSession.
        return None


class BasePlatformApiClient:
    """Base SDK class for all platform APIs (works identically over DIRECT_API or BROWSER_API)."""

    def __init__(self, transport: HttpTransport) -> None:
        self.transport = transport

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self) -> None:
        self.transport.close()

    @staticmethod
    def check_rate_limit(response: Mapping[str, Any]) -> None:
        if response.get("status") in (412, 429):
            raise PlatformRateLimitedError()
