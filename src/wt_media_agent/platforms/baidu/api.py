"""Baidu (Baijiahao) atomic API SDK usable identically over DIRECT_API or BROWSER_API."""

from __future__ import annotations

import logging
from typing import Any, Callable, Mapping
from urllib.parse import urlencode

from wt_media_agent.platforms.baidu.rules import (
    APPINFO_URL,
    ARTICLE_LISTS_PATH,
    AUDIT_DETAIL_PATH,
    BAIJIAHAO_ORIGIN,
    CREATOR_HOME_REFERER,
    CREATOR_REFERER,
    PREVIEW_PATH,
    BaiduPublicationApiError,
    BaiduPublicationRateLimited,
    is_submission_id,
    logininfo_url,
    parse_baidu_creator_identity,
    parse_baidu_identity,
    read_public_work_id,
)
from wt_media_agent.platforms.core.api_client import BasePlatformApiClient, DirectHttpTransport, HttpTransport
from wt_media_agent.platforms.core.errors import MetricsError
from wt_media_agent.platforms.core.execution import AuthRequirement

logger = logging.getLogger(__name__)

BAIDU_API_ENDPOINTS = frozenset(
    {
        ("baijiahao.baidu.com", APPINFO_URL.removeprefix(BAIJIAHAO_ORIGIN)),
        ("baijiahao.baidu.com", AUDIT_DETAIL_PATH),
        ("baijiahao.baidu.com", ARTICLE_LISTS_PATH),
        ("baijiahao.baidu.com", PREVIEW_PATH),
        ("image.baidu.com", "/user/logininfo"),
    }
)
BAIDU_COOKIE_DOMAINS = frozenset({"baidu.com"})


def read_identity(fetch: Callable[[str], Mapping[str, Any]]) -> dict[str, object]:
    """Read Baidu Passport identity over any supplied HTTP or browser transport."""
    response = fetch(logininfo_url())
    status, payload = response.get("status"), response.get("json")
    if status == 401:
        return parse_baidu_identity({"status": {"code": 1}})
    if status == 429:
        return {"login_status": "rate_limited", "platform_account_id": ""}
    if status != 200 or not isinstance(payload, dict) or not {"status", "data"}.intersection(payload):
        return {"login_status": "environment_error", "platform_account_id": ""}
    return parse_baidu_identity(payload)


def read_creator_identity(fetch: Callable[[str], Mapping[str, Any]]) -> dict[str, object]:
    """Read Baijiahao creator profile via /builder/app/appinfo over any supplied transport."""
    response = fetch(APPINFO_URL)
    status, payload = response.get("status"), response.get("json")
    if status in (401, 403):
        return {
            "platform_account_id": "",
            "name": "",
            "avatar_url": "",
            "login_status": "expired",
            "message": "百家号登录状态已失效",
        }
    if status == 429:
        return {"login_status": "rate_limited", "platform_account_id": ""}
    if status != 200 or not isinstance(payload, dict):
        return {"login_status": "environment_error", "platform_account_id": ""}
    return parse_baidu_creator_identity(payload)


def read_submission(fetch: Callable[[str], Mapping[str, Any]], submission_id: str) -> dict[str, Any]:
    if not is_submission_id(submission_id):
        raise BaiduPublicationApiError("invalid original submission ID")
    url = BAIJIAHAO_ORIGIN + AUDIT_DETAIL_PATH + "?" + urlencode({"article_id": submission_id})
    response = fetch(url)
    if response.get("status") == 429:
        raise BaiduPublicationRateLimited("original submission query rate limited")
    body = response.get("json")
    data = body.get("data") if isinstance(body, dict) else None
    errno = body.get("errno") if isinstance(body, dict) else None
    if response.get("status") != 200 or type(errno) is not int or errno != 0 or not isinstance(data, dict):
        logger.info(
            "baidu_publication_detail rejected http_status=%s errno=%s",
            response.get("status"),
            errno if type(errno) is int else None,
        )
        raise BaiduPublicationApiError("original submission detail unavailable")
    if data.get("id") != submission_id:
        raise BaiduPublicationApiError("original submission detail ID differs")
    return data


def read_work_url(fetch: Callable[[str], Mapping[str, Any]], target: str, work_id: str) -> str:
    response = fetch(target)
    location = response.get("location")
    if response.get("status") not in (301, 302, 303, 307, 308) or read_public_work_id(location) != work_id:
        raise BaiduPublicationApiError("public redirect does not confirm the expected work ID")
    return str(location)


def read_metrics_row(
    fetch: Callable[[str], Mapping[str, Any]], title: str, submission_id: str, work_id: str
) -> dict[str, Any]:
    """Search creator article list by title and match exact submission_id + work_id."""
    number = 1
    last_page = None
    while last_page is None or number <= last_page:
        query = urlencode({"currentPage": number, "pageSize": 10, "type": "video", "search": title})
        response = fetch(BAIJIAHAO_ORIGIN + ARTICLE_LISTS_PATH + "?" + query)
        body = response.get("json")
        if (
            response.get("status") != 200
            or not isinstance(body, dict)
            or type(body.get("errno")) is not int
            or body["errno"] != 0
        ):
            break
        data = body.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("list"), list):
            break
        matches = [row for row in data["list"] if isinstance(row, dict) and row.get("id") == submission_id]
        if matches:
            row = matches[0]
            if len(matches) != 1 or row.get("article_id") != submission_id or row.get("nid") != work_id:
                raise MetricsError("identity_mismatch")
            if (
                row.get("type") != "video"
                or row.get("status") != "publish"
                or type(row.get("is_published")) is not int
                or row["is_published"] != 1
            ):
                break
            return row
        page = data.get("page")
        if (
            not isinstance(page, dict)
            or page.get("currentPage") != number
            or type(page.get("totalPage")) is not int
            or page["totalPage"] <= number
        ):
            break
        last_page = page["totalPage"] if last_page is None else min(last_page, page["totalPage"])
        number += 1
    raise MetricsError("invalid_response")


class BaiduApi(BasePlatformApiClient):
    """Atomic Baidu (Baijiahao) SDK usable standalone or by higher-level adapters."""

    def __init__(self, transport: HttpTransport) -> None:
        super().__init__(transport)

    @classmethod
    def from_environment(
        cls,
        environment: Mapping[str, Any],
        *,
        session_factory=None,
        proxy_resolver=None,
    ) -> BaiduApi:
        if session_factory is not None:
            session = session_factory(
                environment,
                allowed_endpoints=BAIDU_API_ENDPOINTS,
                cookie_domains=BAIDU_COOKIE_DOMAINS,
                headers={"Referer": CREATOR_REFERER},
            )
            return cls(session)
        transport = DirectHttpTransport(
            environment,
            allowed_endpoints=BAIDU_API_ENDPOINTS,
            cookie_domains=BAIDU_COOKIE_DOMAINS,
            auth=AuthRequirement.ACCOUNT_READ,
            headers={"Referer": CREATOR_REFERER},
            proxy_resolver=proxy_resolver,
        )
        return cls(transport)

    def read_identity(self) -> dict[str, object]:
        return read_identity(self.transport.get_json)

    def read_creator_identity(self) -> dict[str, object]:
        return read_creator_identity(
            lambda url: self.transport.get_json(url, headers={"Referer": CREATOR_HOME_REFERER})
        )

    def read_submission(self, submission_id: str) -> dict[str, Any]:
        return read_submission(self.transport.get_json, submission_id)

    def read_work_url(self, target: str, work_id: str) -> str:
        return read_work_url(self.transport.get_json, target, work_id)

    def read_metrics_row(self, title: str, submission_id: str, work_id: str) -> dict[str, Any]:
        return read_metrics_row(self.transport.get_json, title, submission_id, work_id)


class BaiduPublicationClient:
    """Read-only Baidu protocol client backed by DirectHttpTransport (ProfileHttpSession compatible)."""

    def __init__(self, environment: Mapping[str, Any], *, session_factory=None) -> None:
        if session_factory is None:
            self.session = DirectHttpTransport(
                environment,
                allowed_endpoints=BAIDU_API_ENDPOINTS,
                cookie_domains=BAIDU_COOKIE_DOMAINS,
                auth=AuthRequirement.ACCOUNT_READ,
                headers={"Referer": CREATOR_REFERER},
            )
        else:
            self.session = session_factory(
                environment,
                allowed_endpoints=BAIDU_API_ENDPOINTS,
                cookie_domains=BAIDU_COOKIE_DOMAINS,
                headers={"Referer": CREATOR_REFERER},
            )
        self._api = BaiduApi(self.session)

    def read_identity(self) -> dict[str, object]:
        return self._api.read_identity()

    def read_creator_identity(self) -> dict[str, object]:
        return self._api.read_creator_identity()

    def read_submission(self, submission_id: str) -> dict[str, Any]:
        return self._api.read_submission(submission_id)

    def read_work_url(self, target: str, work_id: str) -> str:
        return self._api.read_work_url(target, work_id)

    def read_metrics_row(self, title: str, submission_id: str, work_id: str) -> dict[str, Any]:
        return self._api.read_metrics_row(title, submission_id, work_id)

    def close(self) -> None:
        self._api.close()
