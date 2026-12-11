from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from wt_media_agent.drivers.browser import (
    BitBrowserClient,
    BitBrowserDriver,
    BrowserFingerprint,
    BrowserRuntimeDriver,
    BrowserSession,
    DriverType,
    EnvironmentConfigError,
    EnvironmentProfile,
    IsolationLevel,
    LocalBrowserDriver,
    LocalProfileConfig,
    ProfileReadSession,
    ProxyConfig,
)


class BrowserDriverAbstractionTests(unittest.TestCase):
    def test_bitbrowser_and_local_driver_conform_to_protocol(self) -> None:
        bit = BitBrowserClient("http://127.0.0.1:54345", transport=Mock())
        local = LocalBrowserDriver()
        self.assertIs(BitBrowserDriver, BitBrowserClient)
        self.assertIsInstance(bit, BrowserRuntimeDriver)
        self.assertIsInstance(local, BrowserRuntimeDriver)
        self.assertEqual(bit.driver_type, DriverType.BITBROWSER)
        self.assertEqual(bit.isolation_level, IsolationLevel.ISOLATED_FINGERPRINT)
        self.assertEqual(local.driver_type, DriverType.LOCAL_CHROMIUM)
        self.assertEqual(local.isolation_level, IsolationLevel.LOCAL_PROFILE)

    def test_proxy_config_supports_direct_and_authenticated_schemes(self) -> None:
        self.assertIsNone(ProxyConfig(proxy_type="direct").to_url())
        self.assertIsNone(ProxyConfig(proxy_type="noproxy").to_url())
        self.assertEqual(
            ProxyConfig(proxy_type="socks5", host="127.0.0.1", port=1080, username="u@1", password="p:2").to_url(),
            "socks5h://u%401:p%3A2@127.0.0.1:1080",
        )
        with self.assertRaises(EnvironmentConfigError):
            ProxyConfig(proxy_type="ftp", host="127.0.0.1", port=21).to_url()
        with self.assertRaises(EnvironmentConfigError):
            ProxyConfig(proxy_type="http", host="", port=8080).to_url()

    def test_environment_profile_extracts_fingerprint_headers_and_proxy(self) -> None:
        profile = EnvironmentProfile.from_raw(
            "prof-1",
            {
                "proxyType": "http",
                "host": "10.0.0.2",
                "port": 8080,
                "browserFingerPrint": {
                    "userAgent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
                    "languages": "zh-CN,zh;q=0.9",
                },
                "cookie": '[{"name": "BDUSS", "value": "secret", "domain": ".baidu.com"}]',
            },
            require_cookies=True,
        )
        self.assertEqual(profile.proxy.to_url(), "http://10.0.0.2:8080")
        headers = profile.fingerprint.to_headers({"Referer": "https://baijiahao.baidu.com/"})
        self.assertEqual(headers["Sec-CH-UA"], '"Chromium";v="131", "Google Chrome";v="131"')
        self.assertEqual(headers["Sec-CH-UA-Platform"], '"macOS"')
        self.assertEqual(headers["Accept-Language"], "zh-CN,zh;q=0.9")
        self.assertEqual(len(profile.raw_cookies), 1)

    def test_local_browser_driver_crud_and_real_headless_chromium_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            driver = LocalBrowserDriver(root_dir=Path(tmp))
            profile_id = driver.create_profile(
                {
                    "id": "local-real-1",
                    "name": "本地无头测试",
                    "proxyType": "noproxy",
                }
            )
            self.assertEqual(profile_id, "local-real-1")
            snap = driver.scan_profiles()
            self.assertEqual(len(snap.profiles), 1)
            self.assertEqual(snap.profiles[0].bit_profile_id, "local-real-1")

            driver.update_profile(profile_id, {"name": "更新名称"})
            self.assertEqual(driver.scan_profiles().profiles[0].name, "更新名称")
            self.assertTrue(driver.is_profile_closed(profile_id))

            session = ProfileReadSession(driver, profile_id, api_first=True, protect_owned=True, headless=True)
            try:
                with session.browser() as endpoint:
                    self.assertTrue(endpoint.startswith("127.0.0.1:"))
                    self.assertFalse(driver.is_profile_closed(profile_id))
                    self.assertEqual(driver.current_profile_endpoint(profile_id), endpoint)
                    with BrowserSession(endpoint) as bs:
                        bs.page.goto("about:blank")
                        self.assertEqual(bs.page.url, "about:blank")
                        bs.page.close()
                self.assertTrue(session.closed)
                self.assertTrue(driver.is_profile_closed(profile_id))
            finally:
                driver.close_all()

            driver.delete_profile(profile_id)
            self.assertEqual(len(driver.scan_profiles().profiles), 0)


if __name__ == "__main__":
    unittest.main()
