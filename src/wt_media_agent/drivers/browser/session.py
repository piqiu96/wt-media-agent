"""One local browser CDP connection; disconnect never proves scene closure."""

from __future__ import annotations

from contextlib import contextmanager
from urllib.parse import urlsplit


class BrowserSession:
    def __init__(self, endpoint, *, playwright_factory=None, close_page_on_exit=False, connect_timeout_ms=30000):
        parsed = urlsplit("http://" + endpoint)
        if (
            parsed.hostname not in ("127.0.0.1", "localhost", "::1")
            or not parsed.port
            or parsed.username
            or parsed.password
            or parsed.path
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("browser endpoint must be a local host and port")
        self.endpoint = "http://" + endpoint
        self._factory = playwright_factory
        self._close_page_on_exit = close_page_on_exit
        self._connect_timeout_ms = connect_timeout_ms
        self._runtime = None
        self.page = None

    @classmethod
    def for_publication(cls, endpoint, *, playwright_factory=None):
        return cls(endpoint, playwright_factory=playwright_factory, close_page_on_exit=True)

    def __enter__(self):
        if self._factory is None:
            from playwright.sync_api import sync_playwright

            self._factory = sync_playwright
        manager = self._factory()
        try:
            playwright = manager.start()
            self._runtime = playwright
            browser = playwright.chromium.connect_over_cdp(
                self.endpoint, is_local=True, timeout=self._connect_timeout_ms
            )
            if len(browser.contexts) != 1:
                raise RuntimeError("expected the existing browser default context")
            self.page = browser.contexts[0].new_page()
            return self
        except BaseException:
            try:
                self.close()
            except Exception:
                pass  # Cleanup must not hide the failed connection.
            raise

    def retain_page(self):
        if self.page is None or self.page.is_closed():
            raise RuntimeError("publication editor is unavailable")
        self._close_page_on_exit = False

    def close(self):
        runtime, self._runtime = self._runtime, None
        if runtime is not None:
            runtime.stop()  # disconnect; retain editor for reconciliation

    def __exit__(self, exc_type, *_):
        if self._close_page_on_exit:
            try:
                self.page.close()
            except Exception:
                pass
        if exc_type is None and not self._close_page_on_exit:
            self.close()
        else:
            try:
                self.close()
            except Exception:
                pass  # Preserve the original platform failure for diagnosis.


class ProfileWindowOccupied(RuntimeError):
    pass


class ProfileReadSession:
    """Read the Profile under the caller's operation lock and own only scenes opened here."""

    def __init__(
        self,
        driver,
        profile_id,
        *,
        before_open=lambda: None,
        opened=lambda endpoint: None,
        api_first=False,
        reuse_existing=False,
        protect_owned=False,
        headless=False,
    ):
        self.driver = driver
        self.bitbrowser = driver
        self.profile_id = profile_id
        self.closed = False
        self.browser_used = False
        self._opening_attempted = False
        self._api_first = api_first
        self._reuse_existing = reuse_existing
        self._protect_owned = protect_owned
        self._headless = headless
        self._before_open = before_open
        self._opened = opened

    @property
    def untouched(self):
        return self._api_first and not self._opening_attempted

    def __enter__(self):
        if self._api_first:
            return self
        self.closed = self.driver.is_profile_closed(self.profile_id) is True
        if not self.closed:
            raise RuntimeError("original Profile is occupied")
        return self

    def read_environment(self):
        return self.driver.read_request_environment(self.profile_id)

    @contextmanager
    def browser(self):
        if self._opening_attempted:
            raise RuntimeError("read browser cannot be reopened")
        if self._api_first and self.driver.is_profile_closed(self.profile_id) is not True:
            if self._reuse_existing:
                endpoint = self.driver.current_profile_endpoint(self.profile_id)
                if endpoint:
                    self.browser_used = True
                    yield endpoint  # Read only; the operator still owns the window.
                    return
            raise ProfileWindowOccupied("original Profile is occupied")

        def before_open():
            self._before_open()
            self._opening_attempted = True
            self.closed = False  # Invalidate even if the actual open reply is lost.

        options = {"headless": True} if self._headless else {}
        endpoint = self.driver.open_profile_for_check(self.profile_id, before_open=before_open, **options)
        self.browser_used = True
        try:
            self._opened(endpoint)
            yield endpoint
        finally:
            options = {"owned_only": True} if self._protect_owned else {}
            self.closed = self.driver.close_profile_verified(self.profile_id, endpoint, **options) is True

    def __exit__(self, exc_type, *_):
        if exc_type is None and not self._api_first and not self._opening_attempted:
            self.closed = False
            self.closed = self.driver.is_profile_closed(self.profile_id) is True
