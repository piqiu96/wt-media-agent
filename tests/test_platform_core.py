from __future__ import annotations

import unittest
from unittest.mock import Mock

from wt_media_agent.drivers.browser.protocol import EnvironmentConfigError
from wt_media_agent.platforms.core import (
    AuthRequirement,
    BasePlatformApiClient,
    BrowserPageTransport,
    DirectHttpTransport,
    DomOperator,
    DomSelectorBroken,
    ExecutionMode,
    PlatformAuthError,
    PlatformEntry,
    PlatformManifest,
    PlatformRegistry,
    ProfileProxyResolver,
    run_api_first,
)
from wt_media_agent.platforms.core.dom_operator import SelectorSpec
from wt_media_agent.services.browser.http import ProfileHttpError


class FakeSession:
    def __init__(self, *, trust_env: bool = True) -> None:
        self.trust_env = trust_env
        self.cookies = Mock()
        self.calls: list[tuple[str, str, dict]] = []
        self.next_response = Mock(status_code=200, content=b'{"ok":true}', headers={})
        self.next_response.json.return_value = {"ok": True}

    def get(self, url: str, **kwargs):
        self.calls.append(("GET", url, kwargs))
        return self.next_response

    def post(self, url: str, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return self.next_response

    def close(self) -> None:
        return None


class PlatformCoreTests(unittest.TestCase):
    def test_proxy_resolver_enforces_account_policy_and_anonymous_borrowing(self) -> None:
        resolver = ProfileProxyResolver(reject_direct_for_account=True)
        with self.assertRaises(EnvironmentConfigError):
            resolver.resolve(AuthRequirement.ACCOUNT_READ, {"proxyType": "direct"})
        anon_direct = resolver.resolve(AuthRequirement.ANONYMOUS, {"proxyType": "direct"})
        self.assertTrue(anon_direct.is_direct)
        anon_borrowed = resolver.resolve(
            AuthRequirement.ANONYMOUS, {"proxyType": "http", "host": "10.0.0.1", "port": 8080}
        )
        self.assertEqual(anon_borrowed.proxy_url, "http://10.0.0.1:8080")
        self.assertEqual(anon_borrowed.source, "profile_proxy_anonymous")

    def test_direct_http_transport_supports_get_post_form_and_post_json(self) -> None:
        created: list[FakeSession] = []

        def factory(*, trust_env: bool):
            sess = FakeSession(trust_env=trust_env)
            created.append(sess)
            return sess

        env = {
            "proxyType": "http",
            "host": "127.0.0.1",
            "port": 8080,
            "browserFingerPrint": {"userAgent": "Mozilla/5.0 (Macintosh) Chrome/131.0.0.0"},
            "cookie": [{"name": "SESSDATA", "value": "x", "domain": ".bilibili.com"}],
        }
        transport = DirectHttpTransport(
            env,
            allowed_endpoints={("api.bilibili.com", "/x/test")},
            cookie_domains={"bilibili.com"},
            auth=AuthRequirement.ACCOUNT_WRITE,
            session_factory=factory,
        )
        self.assertFalse(created[0].trust_env)
        self.assertEqual(transport.get_json("https://api.bilibili.com/x/test")["json"], {"ok": True})
        self.assertEqual(transport.post_form("https://api.bilibili.com/x/test", {"a": "1"})["json"], {"ok": True})
        self.assertEqual(transport.post_json("https://api.bilibili.com/x/test", {"b": 2})["json"], {"ok": True})
        self.assertEqual([c[0] for c in created[0].calls], ["GET", "POST", "POST"])
        self.assertEqual(created[0].calls[0][2]["impersonate"], "chrome")
        self.assertEqual(created[0].calls[0][2]["proxy"], "http://127.0.0.1:8080")
        with self.assertRaises(ProfileHttpError):
            transport.get_json("https://evil.example/x/test")
        transport.close()

    def test_direct_http_transport_anonymous_uses_chrome_ua_without_account_cookies(self) -> None:
        created: list[FakeSession] = []
        transport = DirectHttpTransport(
            {"proxyType": "http", "host": "10.0.0.5", "port": 3128, "cookie": [{"name": "SESSDATA", "value": "secret", "domain": ".bilibili.com"}]},
            allowed_endpoints={("api.bilibili.com", "/x/web-interface/view")},
            cookie_domains={"bilibili.com"},
            auth=AuthRequirement.ANONYMOUS,
            session_factory=lambda *, trust_env: created.append(FakeSession(trust_env=trust_env)) or created[-1],
        )
        # Login cookies must NOT be loaded in ANONYMOUS mode!
        created[0].cookies.set.assert_not_called()
        self.assertIn("Chrome/", transport.headers["User-Agent"])
        self.assertEqual(transport.proxy, "http://10.0.0.5:3128")
        transport.close()

    def test_browser_page_transport_adapts_same_base_api_client(self) -> None:
        page = Mock()
        resp = Mock(status=200, headers={})
        resp.json.return_value = {"code": 0}
        page.request.get.return_value = resp
        page.request.post.return_value = resp

        with BasePlatformApiClient(BrowserPageTransport(page, default_headers={"Referer": "https://example.com/"})) as api:
            self.assertEqual(api.transport.get_json("https://example.com/a")["json"], {"code": 0})
            self.assertEqual(api.transport.post_form("https://example.com/b", {"k": "v"})["json"], {"code": 0})
            self.assertEqual(api.transport.post_json("https://example.com/c", {"k": "v"})["json"], {"code": 0})

    def test_run_api_first_and_dom_operator_structured_error(self) -> None:
        result, mode = run_api_first(
            try_api=lambda: (_ for _ in ()).throw(PlatformAuthError()),
            try_browser_api=lambda: {"uid": "1"},
            fallback_on=(PlatformAuthError,),
        )
        self.assertEqual((result, mode), ({"uid": "1"}, ExecutionMode.BROWSER_API))

        page = Mock()
        loc = Mock()
        loc.count.return_value = 0
        page.locator.return_value = loc
        op = DomOperator(page, platform="baidu", page_name="publish")
        with self.assertRaises(DomSelectorBroken) as caught:
            op.locate_unique(SelectorSpec("SUBMIT_BTN", ("#submit", "button.submit")))
        self.assertEqual(caught.exception.selector_name, "SUBMIT_BTN")
        self.assertEqual(caught.exception.platform, "baidu")

    def test_registry_lookup(self) -> None:
        reg = PlatformRegistry()
        reg.register(
            PlatformEntry(
                manifest=PlatformManifest(
                    platform_id="bilibili",
                    cookie_domains=("bilibili.com",),
                    login_url="https://www.bilibili.com/",
                    default_modes={"metrics": (ExecutionMode.DIRECT_API,)},
                )
            )
        )
        self.assertEqual(reg.login_url("bilibili"), "https://www.bilibili.com/")
        self.assertEqual(reg.cookie_domains("bilibili"), ("bilibili.com",))
        with self.assertRaises(ValueError):
            reg.get("unknown")


if __name__ == "__main__":
    unittest.main()
