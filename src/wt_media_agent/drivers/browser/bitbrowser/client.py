"""Secret-safe BitBrowser Local API profile scanning."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import errno
import socket
import time
from urllib.parse import urlsplit
from typing import Callable
from urllib import error as urlerror
from urllib import request as urlrequest

from wt_media_agent.drivers.browser.bitbrowser.errors import (
    BitBrowserIdentityError,
    BitBrowserProfileOpenUnconfirmed,
    BitBrowserResponseError,
    BitBrowserRejectedError,
    BitBrowserUnavailableError,
)
from wt_media_agent.drivers.browser.bitbrowser.timeouts import (
    DEFAULT_OPERATION_TIMEOUT,
    effective_timeout,
)
from wt_media_agent.drivers.browser.protocol import (
    DriverType,
    EnvironmentProfile,
    IsolationLevel,
)


@dataclass(frozen=True)
class BitProfile:
    """Allow-listed Profile facts safe to leave the local runtime."""

    bit_profile_id: str
    profile_user_id: str
    main_user_id: str
    name: str
    seq: int | None
    group_id: str
    group_name: str
    status: int | str | None
    bit_updated_at: str
    remark: str
    proxy_type: str
    proxy_host: str
    proxy_port: int


@dataclass(frozen=True)
class ProfileSnapshot:
    """A full BitBrowser Profile snapshot under one main account tree."""

    main_user_id: str
    profiles: tuple[BitProfile, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "main_user_id": self.main_user_id,
            "profiles": [asdict(profile) for profile in self.profiles],
        }


Transport = Callable[[str, dict[str, object], float], dict[str, object]]

#: A host a profile is asked to open in order to see whether requests leave it
#: at all. It resolves nowhere on purpose: the answer is whether the navigation
#: happened, not what came back.
PROXY_PROBE_URL = "http://detect.ocsp.intra"


class BitBrowserClient:
    """Reads every Profile through the documented zero-based list API."""

    driver_type: DriverType = DriverType.BITBROWSER
    isolation_level: IsolationLevel = IsolationLevel.ISOLATED_FINGERPRINT
    PAGE_SIZE = 100
    DEFAULT_CREATE_TIMEOUT = DEFAULT_OPERATION_TIMEOUT
    DEFAULT_MUTATION_TIMEOUT = DEFAULT_OPERATION_TIMEOUT

    def __init__(
        self,
        base_url: str,
        *,
        transport: Transport | None = None,
        timeout: float = 5.0,
        create_timeout_override: float | None = None,
        mutation_timeout_override: float | None = None,
    ) -> None:
        normalized = base_url.strip().rstrip("/")
        if not normalized:
            raise ValueError("BitBrowser Local API URL is required")
        if timeout <= 0:
            raise ValueError("BitBrowser timeout must be positive")
        self._base_url = normalized
        self._transport = transport or _post_json
        self._timeout = timeout
        # Passed in rather than read from the environment: this module is a
        # client, and `runtime/config.py` is the only place that reads env
        # (CHG-056 T-03).
        self._create_timeout_override = create_timeout_override
        self._mutation_timeout_override = mutation_timeout_override

    def _create_timeout(self) -> float:
        return effective_timeout(
            self._timeout, self._create_timeout_override, self.DEFAULT_CREATE_TIMEOUT
        )

    def _mutation_timeout(self) -> float:
        return effective_timeout(
            self._timeout, self._mutation_timeout_override, self.DEFAULT_MUTATION_TIMEOUT
        )

    def _post(self, path: str, payload: dict[str, object]) -> dict[str, object]:
        return self._transport(
            f"{self._base_url}{path}",
            payload,
            self._timeout,
        )

    def _post_with_timeout(self, path: str, payload: dict[str, object], timeout: float) -> dict[str, object]:
        return self._transport(
            f"{self._base_url}{path}",
            payload,
            timeout,
        )

    def _check_success(self, response: dict[str, object]) -> dict[str, object]:
        if not isinstance(response, dict):
            raise BitBrowserResponseError("BitBrowser response is not an object")
        if response.get("success") is False:
            msg = response.get("msg", "unknown error")
            raise BitBrowserRejectedError(f"BitBrowser request failed: {msg}")
        if response.get("success") is not True:
            raise BitBrowserResponseError("BitBrowser response has no explicit success")
        data = response.get("data")
        return data if isinstance(data, dict) else {}

    def create_profile(self, config: dict[str, object]) -> str:
        """Create a new browser profile. Returns the new profile ID."""
        payload = _create_profile_payload(config)
        result = self._check_success(self._post_with_timeout("/browser/update", payload, self._create_timeout()))
        profile_id = result.get("id") or result.get("browserId") or result.get("profileId") or ""
        if not profile_id:
            raise BitBrowserResponseError("BitBrowser create profile returned no id")
        return str(profile_id)

    def open_profile(self, profile_id: str) -> None:
        """Open a browser profile in the BitBrowser application."""
        try:
            self._check_success(self._post_with_timeout("/browser/open", {"id": profile_id}, self._mutation_timeout()))
        except BitBrowserResponseError as error:
            message = str(error)
            if "正在打开" in message or "已打开" in message:
                return
            raise

    def open_url(self, profile_id: str, url: str) -> None:
        """Ask an already-open profile to navigate to `url`.

        Public on purpose: executors used to call `_post("/browser/open-url")`
        directly, which reached a private method of another layer with a URL
        literal of their own (ADR-0016 §3). The response carries no fact a
        caller consumes, so -- as before -- nothing is raised on failure.
        """
        self._post("/browser/open-url", {"id": profile_id, "url": url})

    def open_profile_for_check(self, profile_id: str, *, headless: bool = False, before_open=lambda: None) -> str:
        """Open only a closed Profile; never adopt a manual or racing window."""
        ports = self._check_success(self._post('/browser/ports', {'ids': [profile_id]}))
        if ports.get(profile_id):
            raise BitBrowserResponseError('Profile is already open; read-only check deferred')
        payload = {'id': profile_id}
        if headless:
            payload.update(args=['--headless'], ignoreDefaultUrls=True)
        # Persist possible-open only after this read-only preflight succeeds.
        before_open()
        # Unlike publication preparation, an already-opening response is a refusal.
        data = self._check_success(self._post_with_timeout('/browser/open', payload, self._mutation_timeout()))
        endpoint = str(data.get('http') or '').strip()
        if not endpoint:
            raise BitBrowserResponseError('New check Profile returned no owned endpoint')
        return endpoint

    def open_profile_for_publication(self, profile_id: str, *, headless: bool = True, before_open=lambda: None) -> str:
        if not self.is_profile_closed(profile_id):
            raise BitBrowserResponseError('Publication Profile is already open')
        payload = {'id': profile_id, 'ignoreDefaultUrls': True}
        if headless:
            payload['args'] = ['--headless']
        before_open()
        try:
            data = self._check_success(self._post_with_timeout('/browser/open', payload, self._mutation_timeout()))
            endpoint = str(data.get('http') or '').strip()
        except BitBrowserResponseError:
            raise BitBrowserProfileOpenUnconfirmed('Publication Profile open was not confirmed') from None
        if not endpoint:
            raise BitBrowserProfileOpenUnconfirmed('Publication Profile returned no new endpoint')
        return endpoint

    def open_profile_with_devtools(self, profile_id: str) -> str:
        """Open a profile and return its DevTools http endpoint (host:port).

        Returns '' while the profile is still opening (no endpoint yet); propagates
        real BitBrowser errors so callers can surface them.
        """
        try:
            response = self._post_with_timeout("/browser/open", {"id": profile_id}, self._mutation_timeout())
            data = self._check_success(response)
        except BitBrowserResponseError as error:
            if "正在打开" in str(error) or "已打开" in str(error):
                data = {}
            else:
                raise
        endpoint = str(data.get("http") or "").strip()
        if endpoint:
            return endpoint
        # Read back an already opening/running target instead of reopening it.
        return self.current_profile_endpoint(profile_id)

    def current_profile_endpoint(self, profile_id: str) -> str:
        ports = self._check_success(self._post("/browser/ports", {"ids": [profile_id]}))
        try:
            port = int(ports.get(profile_id) or 0)
        except (TypeError, ValueError):
            return ""
        return f"127.0.0.1:{port}" if 1 <= port <= 65535 else ""

    def close_profile(self, profile_id: str) -> None:
        """Close a browser profile."""
        try:
            self._check_success(self._post_with_timeout("/browser/close", {"id": profile_id}, self._mutation_timeout()))
        except BitBrowserUnavailableError:
            raise
        except BitBrowserResponseError:
            pass  # Close may fail if already closed

    def close_profile_verified(self, profile_id: str, endpoint: str, *, timeout: float = 10.0,
                               owned_only: bool = False) -> bool:
        """Close this owned Profile and verify both the mirror and original socket.

        A missing mirror alone is insufficient. A timeout or unreadable state is
        unknown, never evidence that an existing publication scene disappeared.
        """
        parsed = urlsplit('http://' + endpoint)
        if parsed.hostname not in ('127.0.0.1', 'localhost', '::1') or parsed.path or timeout <= 0:
            return False
        try:
            port = parsed.port
        except ValueError:
            return False
        if not port:
            return False
        deadline = time.monotonic() + timeout
        while True:
            try:
                if owned_only:
                    current = self.current_profile_endpoint(profile_id)
                    # If an operator has since opened a different scene, never
                    # issue a close. Verify that the old socket is gone instead.
                    if current and urlsplit('http://' + current).port == port:
                        self.close_profile(profile_id)
                else:
                    self.close_profile(profile_id)
                ports = self._check_success(self._post('/browser/ports', {'ids': [profile_id]}))
                mirror_closed = not ports.get(profile_id)
                socket_closed = False
                try:
                    with socket.create_connection((parsed.hostname, port), timeout=min(timeout, 1.0)):
                        pass
                except OSError as error:
                    socket_closed = error.errno == errno.ECONNREFUSED
                original_absent = owned_only and str(ports.get(profile_id) or '') != str(port)
                if (mirror_closed or original_absent) and socket_closed:
                    return True
            except (BitBrowserUnavailableError, BitBrowserResponseError, OSError, ValueError):
                return False
            if time.monotonic() >= deadline:
                return False
            time.sleep(min(0.2, max(0, deadline - time.monotonic())))

    def publication_scene_is_closed(self, profile_id: str, endpoint: str | None) -> bool:
        payload = {'ids': [profile_id]}
        response = self._post('/browser/ports', payload)
        ports = self._check_success(response)
        if not isinstance(response.get('data'), dict):
            return False
        if endpoint is None:
            # 启动应答丢失时，CDP 端口可能还没出现。必须同时确认没有原 Profile 进程。
            if ports.get(profile_id):
                return False
            response = self._post('/browser/pids/alive', payload)
            pids = self._check_success(response)
            return isinstance(response.get('data'), dict) and not pids.get(profile_id)
        parsed = urlsplit('http://' + endpoint)
        if parsed.hostname not in ('127.0.0.1', 'localhost', '::1') or not parsed.port:
            return False
        if str(ports.get(profile_id) or '') == str(parsed.port):
            return False
        try:
            with socket.create_connection((parsed.hostname, parsed.port), timeout=1.0):
                return False
        except OSError as error:
            return error.errno == errno.ECONNREFUSED

    def _read_profile_runtime_fields(self, profile_id: str) -> dict[str, object]:
        """Read fields required by /browser/update from the local profile detail.

        The fingerprint is sensitive browser identity and must not leave the local
        runtime. Restoring Cloud config must pass the existing fingerprint and proxy
        method back unchanged; an empty fingerprint or a missing proxy method would
        let BitBrowser regenerate/reset them. Raise instead of writing when unreadable.

        /browser/list does not expose either field; /browser/detail returns
        data.browserFingerPrint and data.proxyMethod.
        """
        response = self._transport(
            f"{self._base_url}/browser/detail",
            {"id": profile_id},
            self._timeout,
        )
        data = self._check_success(response)
        fingerprint = data.get("browserFingerPrint")
        if not isinstance(fingerprint, dict):
            raise BitBrowserResponseError(
                f"无法读取窗口 {profile_id} 的当前指纹，为保护浏览器身份不执行更新"
            )
        return data

    def read_request_environment(self, profile_id: str) -> dict[str, object]:
        """Sensitive local-only settings; caller must not log or persist the result."""
        data = self._read_profile_runtime_fields(profile_id)
        keys = ('proxyType', 'proxyMethod', 'host', 'port', 'proxyUserName', 'proxyPassword', 'browserFingerPrint', 'cookie')
        return {key: data.get(key) for key in keys}

    def read_environment_profile(self, profile_id: str, *, require_cookies: bool = False) -> EnvironmentProfile:
        """Return a driver-agnostic EnvironmentProfile for this BitBrowser profile."""
        raw = self.read_request_environment(profile_id)
        return EnvironmentProfile.from_raw(
            profile_id,
            raw,
            driver_type=self.driver_type,
            isolation_level=self.isolation_level,
            require_cookies=require_cookies,
        )

    def is_profile_closed(self, profile_id: str) -> bool:
        ports = self._check_success(self._post('/browser/ports', {'ids': [profile_id]}))
        return not bool(ports.get(profile_id))

    def update_profile(self, profile_id: str, config: dict[str, object]) -> None:
        """Update an existing browser profile.

        BitBrowser /browser/update requires browserFingerPrint, proxyMethod and
        proxyType. A metadata edit must also preserve the current proxy address
        and credentials rather than silently changing the network configuration.
        """
        payload = dict(config)
        payload["id"] = profile_id
        proxy_fields = ("proxyType", "host", "port", "proxyUserName", "proxyPassword")
        if any(key not in payload for key in ("browserFingerPrint", "proxyMethod", *proxy_fields)):
            current = self._read_profile_runtime_fields(profile_id)
            payload.setdefault("browserFingerPrint", current["browserFingerPrint"])
            payload.setdefault("proxyMethod", current.get("proxyMethod") if current.get("proxyMethod") is not None else 2)
            if "proxyType" not in payload and not current.get("proxyType"):
                raise BitBrowserResponseError("无法读取当前代理类型，为保护窗口代理配置不执行更新")
            for key in proxy_fields:
                if key not in payload:
                    if key not in current and current.get("proxyType") not in {"noproxy", "direct"}:
                        raise BitBrowserResponseError("无法读取完整的当前代理配置，为保护窗口代理不执行更新")
                    payload[key] = current.get(key, 0 if key == "port" else "")
        self._check_success(self._post_with_timeout("/browser/update", payload, self._mutation_timeout()))

    def compare_proxy(self, profile_id: str, expected: dict[str, object]) -> str:
        """Compare locally; credentials and fingerprint never leave this method."""
        data = self._check_success(self._post("/browser/detail", {"id": profile_id}))
        # A known mismatch is conclusive even when Bit omits credentials for a
        # direct connection. Only a possible match needs every secret field.
        if data.get("proxyType") is None:
            return "unverifiable"
        if str(data["proxyType"]).lower() != str(expected["proxyType"]).lower():
            return "different"
        if data.get("host") is None or data.get("port") is None:
            return "unverifiable"
        try:
            if str(data["host"]) != str(expected["host"]) or int(data["port"] or 0) != int(expected["port"] or 0):
                return "different"
        except (ValueError, TypeError, KeyError):
            return "unverifiable"
        if data.get("proxyUserName") is None or data.get("proxyPassword") is None:
            return "unverifiable"
        for key in ("proxyUserName", "proxyPassword"):
            raw = str(data[key])
            if raw and set(raw) <= {"*", "•"}:
                return "unverifiable"
        same = all(str(data[key]) == str(expected[key]) for key in ("proxyUserName", "proxyPassword"))
        return "matches" if same else "different"

    def delete_profile(self, profile_id: str) -> None:
        """Delete a browser profile."""
        self._check_success(self._post("/browser/delete", {"id": profile_id}))

    def group_list(self) -> list[dict[str, object]]:
        """List all profile groups."""
        result = self._check_success(self._post("/group/list", {"page": 0, "pageSize": self.PAGE_SIZE}))
        groups = result.get("list", []) if isinstance(result, dict) else []
        return groups if isinstance(groups, list) else []

    def scan_profiles(self) -> ProfileSnapshot:
        profiles: list[BitProfile] = []
        page = 0
        while True:
            response = self._transport(
                f"{self._base_url}/browser/list",
                {"page": page, "pageSize": self.PAGE_SIZE},
                self._timeout,
            )
            items = _response_items(response)
            profiles.extend(_safe_profile(item) for item in items)
            if len(items) < self.PAGE_SIZE:
                break
            page += 1

        if not profiles:
            raise BitBrowserIdentityError(
                "BitBrowser identity is unverifiable because no Profiles were returned"
            )
        profile_user_ids = {profile.profile_user_id for profile in profiles}
        if "" in profile_user_ids:
            raise BitBrowserIdentityError(
                "BitBrowser identity is unverifiable because a Profile has no userId"
            )
        main_user_ids = {profile.main_user_id for profile in profiles}
        if "" in main_user_ids:
            raise BitBrowserIdentityError(
                "BitBrowser identity is unverifiable because a Profile has no mainUserId"
            )
        if len(main_user_ids) != 1:
            raise BitBrowserIdentityError(
                "BitBrowser identity is unverifiable because mixed mainUserId values were returned"
            )
        return ProfileSnapshot(main_user_id=next(iter(main_user_ids)), profiles=tuple(profiles))


def _response_items(response: dict[str, object]) -> list[dict[str, object]]:
    if not isinstance(response, dict):
        raise BitBrowserResponseError("BitBrowser response is not an object")
    if response.get("success") is not True:
        message = response.get("msg")
        raise BitBrowserResponseError(
            f"BitBrowser list failed: {message if isinstance(message, str) else 'unknown error'}"
        )
    data = response.get("data")
    if not isinstance(data, dict) or "list" not in data:
        raise BitBrowserResponseError("BitBrowser list response has no data.list")
    items = data["list"]
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        raise BitBrowserResponseError("BitBrowser data.list is not an object array")
    return items


def _safe_profile(item: dict[str, object]) -> BitProfile:
    bit_profile_id = _string(item.get("id"))
    if not bit_profile_id:
        raise BitBrowserResponseError("BitBrowser Profile has no id")
    seq_value = item.get("seq")
    seq = seq_value if isinstance(seq_value, int) and not isinstance(seq_value, bool) else None
    status = item.get("status")
    if not isinstance(status, (int, str)) or isinstance(status, bool):
        status = None
    proxy_port_raw = item.get("port") or 0
    proxy_port = int(proxy_port_raw) if isinstance(proxy_port_raw, (int, str)) and str(proxy_port_raw).isdigit() else 0
    return BitProfile(
        bit_profile_id=bit_profile_id,
        profile_user_id=_string(item.get("userId")),
        main_user_id=_string(item.get("mainUserId")),
        name=_string(item.get("name")),
        seq=seq,
        group_id=_string(item.get("groupId")),
        group_name=_string(item.get("groupName")),
        status=status,
        bit_updated_at=_string(item.get("updateTime")),
        remark=_string(item.get("remark")),
        proxy_type=_string(item.get("proxyType")),
        proxy_host=_string(item.get("host")),
        proxy_port=proxy_port,
    )


def _string(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _create_profile_payload(config: dict[str, object]) -> dict[str, object]:
    payload = dict(config)
    payload.setdefault("browserFingerPrint", {})
    if not payload.get("host"):
        payload.setdefault("proxyMethod", 2)
        payload.setdefault("proxyType", "noproxy")
    return payload


def _post_json(url: str, payload: dict[str, object], timeout: float) -> dict[str, object]:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    request = urlrequest.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlrequest.urlopen(request, timeout=timeout) as response:
            decoded = json.loads(response.read().decode("utf-8"))
    except urlerror.HTTPError as error:
        raise BitBrowserResponseError(f"BitBrowser Local API request failed: {error}") from error
    except (urlerror.URLError, TimeoutError) as error:
        raise BitBrowserUnavailableError(f"BitBrowser Local API request failed: {error}") from error
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BitBrowserResponseError(f"BitBrowser Local API request failed: {error}") from error
    if not isinstance(decoded, dict):
        raise BitBrowserResponseError("BitBrowser response is not an object")
    return decoded
