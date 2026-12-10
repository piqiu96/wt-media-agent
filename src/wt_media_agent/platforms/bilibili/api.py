"""Bilibili atomic API SDK usable identically over DIRECT_API or BROWSER_API."""

from __future__ import annotations

from typing import Any, Callable, Mapping
from urllib.parse import urlencode

from wt_media_agent.platforms.bilibili.rules import (
    CREATOR_ORIGIN,
    DETAIL_PATH,
    NAV_URL,
    SPI_URL,
    VIEW_URL,
    BilibiliPublicationError,
    identify_bilibili,
    parse_bilibili_metrics,
    response_data,
    submission_id,
)
from wt_media_agent.platforms.core.api_client import BasePlatformApiClient, DirectHttpTransport, HttpTransport
from wt_media_agent.platforms.core.errors import MetricsError
from wt_media_agent.platforms.core.execution import AuthRequirement
from wt_media_agent.services.browser.http import ProfileHttpError

BILIBILI_API_ENDPOINTS = frozenset(
    {
        ("api.bilibili.com", "/x/web-interface/nav"),
        ("api.bilibili.com", "/x/web-interface/view"),
        ("api.bilibili.com", "/x/frontend/finger/spi"),
        ("member.bilibili.com", DETAIL_PATH),
    }
)
BILIBILI_COOKIE_DOMAINS = frozenset({"bilibili.com", "biliapi.net", "biliapi.com"})


def read_submission(fetch: Callable[[str], Mapping[str, Any]], aid: str) -> dict[str, Any] | None:
    aid = submission_id(aid)
    response = fetch(CREATOR_ORIGIN + DETAIL_PATH + "?" + urlencode({"aid": aid}))
    body = response.get("json") if isinstance(response, dict) else None
    status = response.get("status") if isinstance(response, dict) else None
    code = body.get("code") if isinstance(body, dict) else None
    if status == 200 and code == -404:
        return None
    if status != 200 or type(code) is not int or code != 0:
        raise BilibiliPublicationError(
            f'B 站单稿详情读取失败，HTTP {status if type(status) is int else "未知"}，平台码 {code if type(code) is int else "未知"}'
        )
    row = response_data(response).get("archive")
    if not isinstance(row, dict) or submission_id(row.get("aid")) != aid:
        raise BilibiliPublicationError("B 站单稿详情返回的稿件 ID 不匹配")
    return row


class BilibiliApi(BasePlatformApiClient):
    """Atomic Bilibili SDK usable standalone or by higher-level adapters."""

    def __init__(self, transport: HttpTransport) -> None:
        super().__init__(transport)

    @classmethod
    def from_environment(
        cls,
        environment: Mapping[str, Any] | None,
        *,
        auth: AuthRequirement = AuthRequirement.ACCOUNT_READ,
        session_factory=None,
        proxy_resolver=None,
        jitter_range: tuple[float, float] = (0.0, 0.0),
    ) -> BilibiliApi:
        headers = {"Referer": CREATOR_ORIGIN + "/"} if auth != AuthRequirement.ANONYMOUS else {"Referer": "https://www.bilibili.com/"}
        if session_factory is not None:
            session = session_factory(
                environment,
                allowed_endpoints=BILIBILI_API_ENDPOINTS,
                cookie_domains=BILIBILI_COOKIE_DOMAINS,
                headers=headers,
            )
            return cls(session)
        transport = DirectHttpTransport(
            environment,
            allowed_endpoints=BILIBILI_API_ENDPOINTS,
            cookie_domains=BILIBILI_COOKIE_DOMAINS,
            auth=auth,
            headers=headers,
            proxy_resolver=proxy_resolver,
            jitter_range=jitter_range,
        )
        return cls(transport)

    def read_identity(self) -> dict[str, object]:
        response = self.transport.get_json(NAV_URL)
        return identify_bilibili([], response.get("json") if response.get("status") == 200 else None)

    def read_submission(self, aid: str) -> dict[str, Any] | None:
        return read_submission(self.transport.get_json, aid)

    def fetch_visitor_buvid(self) -> list[dict[str, str]]:
        """Fetch anonymous visitor buvid3/buvid4 tokens via Bilibili SPI endpoint (no login cookies)."""
        try:
            response = self.transport.get_json(SPI_URL, headers={"Referer": "https://www.bilibili.com/"})
        except ProfileHttpError:
            return []
        body = response.get("json")
        if response.get("status") != 200 or not isinstance(body, dict) or body.get("code") != 0:
            return []
        data = body.get("data")
        if not isinstance(data, dict):
            return []
        cookies: list[dict[str, str]] = []
        for api_key, cookie_name in (("b_3", "buvid3"), ("b_4", "buvid4")):
            val = data.get(api_key)
            if isinstance(val, str) and val.strip():
                cookies.append({"name": cookie_name, "value": val.strip(), "domain": ".bilibili.com", "path": "/"})
        return cookies

    def read_public_metrics(self, aid: str, uid: str) -> dict[str, int]:
        try:
            response = self.transport.get_json(VIEW_URL + "?" + urlencode({"aid": aid}), headers={"Referer": "https://www.bilibili.com/"})
        except ProfileHttpError:
            raise MetricsError("unavailable") from None
        status = response.get("status")
        if status in (412, 429):
            raise MetricsError("rate_limited")
        if status != 200:
            raise MetricsError("unavailable")
        return parse_bilibili_metrics(aid, uid, response.get("json"))


class BilibiliPublicationClient:
    """Read-only Bilibili protocol client backed by DirectHttpTransport."""

    def __init__(self, environment: Mapping[str, Any], *, session_factory=None) -> None:
        if session_factory is None:
            self.session = DirectHttpTransport(
                environment,
                allowed_endpoints=BILIBILI_API_ENDPOINTS,
                cookie_domains=BILIBILI_COOKIE_DOMAINS,
                auth=AuthRequirement.ACCOUNT_READ,
                headers={"Referer": CREATOR_ORIGIN + "/"},
            )
        else:
            self.session = session_factory(
                environment,
                allowed_endpoints=BILIBILI_API_ENDPOINTS,
                cookie_domains=BILIBILI_COOKIE_DOMAINS,
                headers={"Referer": CREATOR_ORIGIN + "/"},
            )
        self._api = BilibiliApi(self.session)

    def read_identity(self) -> dict[str, object]:
        return self._api.read_identity()

    def read_submission(self, aid: str) -> dict[str, Any] | None:
        return self._api.read_submission(aid)

    def close(self) -> None:
        self._api.close()
