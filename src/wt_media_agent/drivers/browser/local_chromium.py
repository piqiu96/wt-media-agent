"""Local Chromium browser driver implementing BrowserRuntimeDriver with per-profile isolation."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Mapping, Sequence
from uuid import uuid4

from wt_media_agent.drivers.browser.bitbrowser.client import BitProfile, ProfileSnapshot
from wt_media_agent.drivers.browser.protocol import (
    BrowserFingerprint,
    DriverType,
    EnvironmentConfigError,
    EnvironmentProfile,
    IsolationLevel,
    ProxyConfig,
    default_chrome_user_agent,
)

DEFAULT_LOCAL_USER_AGENT = default_chrome_user_agent()
_PROFILE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_MACOS_CHROMIUM_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
)
_LINUX_CHROMIUM_CANDIDATES = (
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/snap/bin/chromium",
)
_WINDOWS_RELATIVE_CHROMIUM_CANDIDATES = (
    ("Google", "Chrome", "Application", "chrome.exe"),
    ("Chromium", "Application", "chrome.exe"),
    ("Microsoft", "Edge", "Application", "msedge.exe"),
)
_WHICH_CANDIDATES_BY_OS = {
    "win32": ("chrome", "chrome.exe", "msedge", "msedge.exe", "chromium", "chromium.exe"),
    "darwin": ("google-chrome", "chromium", "chromium-browser"),
    "linux": ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable"),
}


def _discover_chromium_executable(
    explicit: str | Path | None = None,
    *,
    platform_name: str | None = None,
    search_roots: Sequence[str | Path] = (),
) -> str:
    if explicit:
        path = Path(explicit).expanduser()
        if path.is_file():
            return str(path)
        raise FileNotFoundError(f"configured Chromium binary not found: {explicit}")
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            candidate = pw.chromium.executable_path
            if candidate and Path(candidate).is_file():
                return candidate
    except Exception:  # noqa: BLE001 - fall back to system Chromium binaries
        pass
    target = (platform_name or sys.platform).lower()
    os_key = "win32" if target.startswith("win") else ("darwin" if target == "darwin" else "linux")
    for binary in _WHICH_CANDIDATES_BY_OS[os_key]:
        found = shutil.which(binary)
        if found:
            return found
    if os_key == "win32":
        for root in search_roots:
            root_path = Path(root)
            for parts in _WINDOWS_RELATIVE_CHROMIUM_CANDIDATES:
                candidate_path = root_path.joinpath(*parts)
                if candidate_path.is_file():
                    return str(candidate_path)
    elif os_key == "darwin":
        for system_path in _MACOS_CHROMIUM_CANDIDATES:
            if Path(system_path).is_file():
                return system_path
    else:
        for system_path in _LINUX_CHROMIUM_CANDIDATES:
            if Path(system_path).is_file():
                return system_path
    raise FileNotFoundError("no Chromium executable available for LocalBrowserDriver")


@dataclass(frozen=True)
class LocalProfileConfig:
    profile_id: str
    user_data_dir: Path
    name: str = ""
    proxy: ProxyConfig = ProxyConfig()
    fingerprint: BrowserFingerprint = BrowserFingerprint(
        user_agent=DEFAULT_LOCAL_USER_AGENT,
        languages="zh-CN,zh;q=0.9,en;q=0.8",
    )

    def to_metadata(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "name": self.name or self.profile_id,
            "proxyType": self.proxy.proxy_type,
            "host": self.proxy.host,
            "port": self.proxy.port,
            "proxyUserName": self.proxy.username,
            "proxyPassword": self.proxy.password,
            "browserFingerPrint": {
                "userAgent": self.fingerprint.user_agent,
                "languages": self.fingerprint.languages,
            },
        }

    @classmethod
    def from_metadata(cls, data: Mapping[str, Any], user_data_dir: Path) -> LocalProfileConfig:
        fp_raw = data.get("browserFingerPrint") if isinstance(data.get("browserFingerPrint"), Mapping) else {}
        ua = str(fp_raw.get("userAgent") or DEFAULT_LOCAL_USER_AGENT)
        langs = str(fp_raw.get("languages") or "zh-CN,zh;q=0.9,en;q=0.8")
        return cls(
            profile_id=str(data["profile_id"]),
            user_data_dir=user_data_dir,
            name=str(data.get("name") or data["profile_id"]),
            proxy=ProxyConfig.from_raw(data),
            fingerprint=BrowserFingerprint(user_agent=ua, languages=langs),
        )


class _RunningProcess:
    __slots__ = ("process", "endpoint", "user_data_dir")

    def __init__(self, process: subprocess.Popen[bytes], endpoint: str, user_data_dir: Path) -> None:
        self.process = process
        self.endpoint = endpoint
        self.user_data_dir = user_data_dir

    def is_alive(self) -> bool:
        return self.process.poll() is None


class LocalBrowserDriver:
    """Self-contained local Chromium driver conforming to BrowserRuntimeDriver."""

    driver_type: DriverType = DriverType.LOCAL_CHROMIUM
    isolation_level: IsolationLevel = IsolationLevel.LOCAL_PROFILE

    def __init__(
        self,
        profiles: dict[str, LocalProfileConfig] | None = None,
        *,
        root_dir: Path | None = None,
        executable_path: str | Path | None = None,
        search_roots: Sequence[str | Path] = (),
        no_sandbox: bool | None = None,
        main_user_id: str = "local-chromium",
        startup_timeout: float = 15.0,
    ) -> None:
        self._root_dir = Path(root_dir) if root_dir is not None else None
        self._executable_path = executable_path
        self._search_roots = tuple(search_roots)
        self._no_sandbox = sys.platform.startswith("linux") if no_sandbox is None else no_sandbox
        self._main_user_id = main_user_id
        self._startup_timeout = startup_timeout
        self._lock = threading.Lock()
        self._profiles: dict[str, LocalProfileConfig] = dict(profiles or {})
        self._running: dict[str, _RunningProcess] = {}
        if self._root_dir is not None:
            self._root_dir.mkdir(parents=True, exist_ok=True)
            self._load_persisted_profiles()

    def _profile_dir(self, profile_id: str) -> Path:
        if self._root_dir is None:
            raise ValueError("root_dir is required for persisted profile operations")
        if not _PROFILE_ID_RE.fullmatch(profile_id):
            raise ValueError(f"invalid local profile id: {profile_id!r}")
        return self._root_dir / profile_id

    def _load_persisted_profiles(self) -> None:
        assert self._root_dir is not None
        for meta_path in sorted(self._root_dir.glob("*/profile.json")):
            try:
                raw = json.loads(meta_path.read_text(encoding="utf-8"))
                cfg = LocalProfileConfig.from_metadata(raw, meta_path.parent / "user-data")
                self._profiles.setdefault(cfg.profile_id, cfg)
            except Exception:  # noqa: BLE001 - ignore corrupt profile directory
                continue

    def register_profile(self, config: LocalProfileConfig) -> None:
        with self._lock:
            self._profiles[config.profile_id] = config

    def _require_profile(self, profile_id: str) -> LocalProfileConfig:
        with self._lock:
            cfg = self._profiles.get(profile_id)
        if cfg is None:
            raise KeyError(f"unknown local browser profile: {profile_id}")
        return cfg

    def scan_profiles(self) -> ProfileSnapshot:
        with self._lock:
            items = []
            for idx, cfg in enumerate(self._profiles.values(), 1):
                items.append(
                    BitProfile(
                        bit_profile_id=cfg.profile_id,
                        name=cfg.name or cfg.profile_id,
                        main_user_id=self._main_user_id,
                        profile_user_id=self._main_user_id,
                        seq=idx,
                        group_id="",
                        group_name="",
                        status=0,
                        bit_updated_at="",
                        remark="",
                        proxy_type=cfg.proxy.proxy_type,
                        proxy_host=cfg.proxy.host,
                        proxy_port=cfg.proxy.port,
                    )
                )
        return ProfileSnapshot(
            main_user_id=self._main_user_id,
            profiles=tuple(items),
        )

    def create_profile(self, config: Mapping[str, Any]) -> str:
        profile_id = str(config.get("id") or f"local-{uuid4().hex[:12]}").strip()
        if not _PROFILE_ID_RE.fullmatch(profile_id):
            raise ValueError(f"invalid local profile id: {profile_id!r}")
        base_dir = self._profile_dir(profile_id)
        user_data_dir = base_dir / "user-data"
        user_data_dir.mkdir(parents=True, exist_ok=True)
        payload = dict(config, profile_id=profile_id)
        payload.setdefault("proxyType", "noproxy")
        cfg = LocalProfileConfig.from_metadata(payload, user_data_dir)
        (base_dir / "profile.json").write_text(json.dumps(cfg.to_metadata(), ensure_ascii=False, indent=2), encoding="utf-8")
        with self._lock:
            self._profiles[profile_id] = cfg
        return profile_id

    def update_profile(self, profile_id: str, config: Mapping[str, Any]) -> None:
        existing = self._require_profile(profile_id)
        merged = {**existing.to_metadata(), **dict(config), "profile_id": profile_id}
        updated = LocalProfileConfig.from_metadata(merged, existing.user_data_dir)
        if self._root_dir is not None:
            meta_file = self._profile_dir(profile_id) / "profile.json"
            meta_file.parent.mkdir(parents=True, exist_ok=True)
            meta_file.write_text(json.dumps(updated.to_metadata(), ensure_ascii=False, indent=2), encoding="utf-8")
        with self._lock:
            self._profiles[profile_id] = updated

    def delete_profile(self, profile_id: str) -> None:
        with self._lock:
            running = self._running.get(profile_id)
        if running is not None and running.is_alive():
            self.close_profile_verified(profile_id, running.endpoint)
        with self._lock:
            self._profiles.pop(profile_id, None)
        if self._root_dir is not None and _PROFILE_ID_RE.fullmatch(profile_id):
            shutil.rmtree(self._profile_dir(profile_id), ignore_errors=True)

    def environment_profile(self, profile_id: str) -> EnvironmentProfile:
        cfg = self._require_profile(profile_id)
        return EnvironmentProfile(
            driver_type=self.driver_type,
            env_id=cfg.profile_id,
            isolation_level=self.isolation_level,
            proxy=cfg.proxy,
            fingerprint=cfg.fingerprint,
        )

    def read_environment_profile(self, profile_id: str) -> EnvironmentProfile:
        return self.environment_profile(profile_id)

    def read_request_environment(self, profile_id: str) -> dict[str, object]:
        cfg = self._require_profile(profile_id)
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

    def _prune_dead_locked(self, profile_id: str) -> _RunningProcess | None:
        running = self._running.get(profile_id)
        if running is not None and not running.is_alive():
            self._running.pop(profile_id, None)
            return None
        return running

    def is_profile_closed(self, profile_id: str) -> bool:
        with self._lock:
            return self._prune_dead_locked(profile_id) is None

    def current_profile_endpoint(self, profile_id: str) -> str:
        with self._lock:
            running = self._prune_dead_locked(profile_id)
            return running.endpoint if running is not None else ""

    def publication_scene_is_closed(self, profile_id: str, endpoint: str | None) -> bool:
        with self._lock:
            running = self._prune_dead_locked(profile_id)
            if running is None:
                return True
            if endpoint and running.endpoint != endpoint:
                return True
            return False

    def _launch(
        self,
        profile_id: str,
        *,
        headless: bool,
        before_open: Callable[[], None],
    ) -> str:
        cfg = self._require_profile(profile_id)
        with self._lock:
            existing = self._prune_dead_locked(profile_id)
            if existing is not None:
                raise RuntimeError(f"local Chromium profile {profile_id} is already open")

        if not cfg.proxy.is_direct and (cfg.proxy.username or cfg.proxy.password):
            raise EnvironmentConfigError(
                "LocalBrowserDriver does not support authenticated proxies; use BitBrowser or an unauthenticated proxy"
            )

        before_open()

        binary = _discover_chromium_executable(
            self._executable_path,
            search_roots=self._search_roots,
        )
        cfg.user_data_dir.mkdir(parents=True, exist_ok=True)
        port_file = cfg.user_data_dir / "DevToolsActivePort"
        if port_file.exists():
            port_file.unlink()

        args = self._build_launch_args(binary, cfg, headless=headless)
        stderr_log = cfg.user_data_dir / "chromium-stderr.log"
        popen_kwargs: dict[str, Any] = {}
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        with open(stderr_log, "wb") as log_handle:
            process = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=log_handle,
                **popen_kwargs,
            )
        deadline = time.monotonic() + self._startup_timeout
        endpoint = ""
        while time.monotonic() < deadline:
            if process.poll() is not None:
                detail = self._read_stderr_tail(stderr_log)
                suffix = f": {detail}" if detail else ""
                raise RuntimeError(f"local Chromium exited unexpectedly with code {process.returncode}{suffix}")
            if port_file.exists():
                lines = port_file.read_text(encoding="utf-8", errors="ignore").splitlines()
                if lines and lines[0].strip().isdecimal():
                    endpoint = f"127.0.0.1:{lines[0].strip()}"
                    break
            time.sleep(0.05)

        if not endpoint:
            self._terminate_process(process)
            detail = self._read_stderr_tail(stderr_log)
            suffix = f": {detail}" if detail else ""
            raise TimeoutError(f"timed out waiting for local Chromium DevTools port ({profile_id}){suffix}")

        with self._lock:
            self._running[profile_id] = _RunningProcess(process, endpoint, cfg.user_data_dir)
        return endpoint

    def _build_launch_args(
        self,
        binary: str,
        cfg: LocalProfileConfig,
        *,
        headless: bool,
    ) -> list[str]:
        args = [
            binary,
            f"--user-data-dir={cfg.user_data_dir}",
            "--remote-debugging-address=127.0.0.1",
            "--remote-debugging-port=0",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            f"--user-agent={cfg.fingerprint.user_agent}",
        ]
        if self._no_sandbox:
            args.extend(["--no-sandbox", "--disable-dev-shm-usage"])
        if headless:
            args.append("--headless=new")
        if not cfg.proxy.is_direct and cfg.proxy.host and cfg.proxy.port:
            scheme = "socks5" if cfg.proxy.proxy_type == "socks5" else cfg.proxy.proxy_type
            args.append(f"--proxy-server={scheme}://{cfg.proxy.host}:{cfg.proxy.port}")
        return args

    @staticmethod
    def _read_stderr_tail(path: Path, max_bytes: int = 1024) -> str:
        try:
            raw = path.read_bytes()
        except OSError:
            return ""
        if not raw:
            return ""
        return raw[-max_bytes:].decode("utf-8", errors="replace").strip()

    def open_profile_for_check(
        self, profile_id: str, *, headless: bool = True, before_open: Callable[[], None] = lambda: None
    ) -> str:
        return self._launch(profile_id, headless=headless, before_open=before_open)

    def open_profile_for_publication(
        self, profile_id: str, *, headless: bool = False, before_open: Callable[[], None] = lambda: None
    ) -> str:
        return self._launch(profile_id, headless=headless, before_open=before_open)

    def open_profile_with_devtools(self, profile_id: str) -> str:
        existing = self.current_profile_endpoint(profile_id)
        if existing:
            return existing
        return self._launch(profile_id, headless=True, before_open=lambda: None)

    @staticmethod
    def _terminate_process(process: subprocess.Popen[bytes], timeout: float = 5.0) -> bool:
        if process.poll() is not None:
            return True
        process.terminate()
        try:
            process.wait(timeout=timeout)
            return True
        except subprocess.TimeoutExpired:
            process.kill()
            try:
                process.wait(timeout=2.0)
                return True
            except subprocess.TimeoutExpired:
                return False

    def close_profile_verified(
        self, profile_id: str, endpoint: str, *, timeout: float = 10.0, owned_only: bool = False
    ) -> bool:
        with self._lock:
            running = self._running.get(profile_id)
            if running is None:
                return True
            if owned_only and endpoint and running.endpoint != endpoint:
                return True
        stopped = self._terminate_process(running.process, timeout=timeout)
        if stopped:
            with self._lock:
                if self._running.get(profile_id) is running:
                    self._running.pop(profile_id, None)
        return stopped

    def close_all(self) -> None:
        with self._lock:
            entries = list(self._running.items())
        for profile_id, running in entries:
            self.close_profile_verified(profile_id, running.endpoint)


__all__ = ["DEFAULT_LOCAL_USER_AGENT", "LocalBrowserDriver", "LocalProfileConfig"]
