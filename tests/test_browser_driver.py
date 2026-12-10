from __future__ import annotations

from pathlib import Path
import unittest
from unittest.mock import Mock

from wt_media_agent.drivers.browser import (
    BitBrowserClient,
    BitBrowserDriver,
    BrowserFingerprint,
    BrowserRuntimeDriver,
    DriverType,
    EnvironmentConfigError,
    EnvironmentProfile,
    IsolationLevel,
    LocalBrowserDriver,
    LocalProfileConfig,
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

    def test_local_browser_driver_exposes_environment_and_blocks_phase3_launch(self) -> None:
        driver = LocalBrowserDriver()
        driver.register_profile(
            LocalProfileConfig(
                profile_id="local-1",
                user_data_dir=Path("/tmp/local-1"),
                proxy=ProxyConfig(proxy_type="http", host="127.0.0.1", port=7890),
            )
        )
        env = driver.environment_profile("local-1")
        self.assertEqual(env.driver_type, DriverType.LOCAL_CHROMIUM)
        self.assertEqual(env.proxy.to_url(), "http://127.0.0.1:7890")
        with self.assertRaises(NotImplementedError):
            driver.open_profile_for_check("local-1", headless=True)


if __name__ == "__main__":
    unittest.main()
