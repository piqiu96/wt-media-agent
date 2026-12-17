"""Baidu (Baijiahao) atomic API SDK usable identically over DIRECT_API or BROWSER_API."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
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
    parse_baidu_identity,
    read_public_work_id,
)
from wt_media_agent.platforms.core.api_client import BasePlatformApiClient, DirectHttpTransport, HttpTransport
from wt_media_agent.platforms.core.errors import InteractionBrowserError, MetricsError, PlatformApiError, ProfileHttpError
from wt_media_agent.platforms.core.execution import AuthRequirement
from wt_media_agent.runtime.constants import PLATFORM_COOKIE_DOMAINS, PlatformId

logger = logging.getLogger(__name__)

COMMENT_LIST_PATH = "/pcui/comment/list"
COMMENT_REPLY_PATH = "/pcui/comment/reply"
COMMENT_TOP_PATH = "/pcui/comment/top"
COMMENT_DELETE_PATH = "/pcui/comment/delete"
COMMENT_REFERER = BAIJIAHAO_ORIGIN + "/builder/rc/comment"
_BAIDU_TZ = timezone(timedelta(hours=8))

BAIDU_API_ENDPOINTS = frozenset(
    {
        ("baijiahao.baidu.com", APPINFO_URL.removeprefix(BAIJIAHAO_ORIGIN)),
        ("baijiahao.baidu.com", AUDIT_DETAIL_PATH),
        ("baijiahao.baidu.com", ARTICLE_LISTS_PATH),
        ("baijiahao.baidu.com", PREVIEW_PATH),
        ("baijiahao.baidu.com", COMMENT_LIST_PATH),
        ("baijiahao.baidu.com", COMMENT_REPLY_PATH),
        ("baijiahao.baidu.com", COMMENT_TOP_PATH),
        ("baijiahao.baidu.com", COMMENT_DELETE_PATH),
    }
)
BAIDU_COOKIE_DOMAINS = frozenset(PLATFORM_COOKIE_DOMAINS[PlatformId.BAIDU])
_BAIDU_AUTH_ERRNOS = frozenset({10000101, 10000105, 20040001, 401, 403})


def read_identity(fetch: Callable[[str], Mapping[str, Any]]) -> dict[str, object]:
    """Read Baijiahao creator identity via `/builder/app/appinfo` over any supplied transport."""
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
    return parse_baidu_identity(payload)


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


def _parse_baidu_timestamp(raw: object) -> str | None:
    if type(raw) is int and raw > 0:
        return datetime.fromtimestamp(raw, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    if isinstance(raw, str):
        text = raw.strip()
        if text.isdecimal() and int(text) > 0:
            return datetime.fromtimestamp(int(text), tz=timezone.utc).isoformat().replace("+00:00", "Z")
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S"):
            try:
                dt = datetime.strptime(text, fmt).replace(tzinfo=_BAIDU_TZ)
                return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            except ValueError:
                continue
        try:
            dt = datetime.fromisoformat(text)
            if dt.utcoffset() is None:
                dt = dt.replace(tzinfo=_BAIDU_TZ)
            return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        except ValueError:
            return None
    return None


def _check_baidu_interaction_response(response: Mapping[str, Any], *, is_write: bool) -> dict[str, Any]:
    status = response.get("status")
    body = response.get("json")
    if status in (401, 403) or (isinstance(status, int) and 300 <= status < 400):
        raise InteractionBrowserError(
            "awaiting_human",
            "百家号登录状态已失效或需要重新登录",
            auth_refreshable=True,
        )
    if status == 429:
        raise InteractionBrowserError("awaiting_human", "百家号触发访问频控，请稍后再试")
    if status != 200 or not isinstance(body, dict) or type(body.get("errno")) is not int:
        if is_write:
            raise InteractionBrowserError("result_uncertain", "百家号写操作响应异常，结果待人工核实")
        raise InteractionBrowserError("page_not_ready", "百家号评论接口返回异常")
    errno = body["errno"]
    if errno == 0:
        return body
    if errno in _BAIDU_AUTH_ERRNOS:
        raise InteractionBrowserError("awaiting_human", "百家号登录态失效，请重新登录", auth_refreshable=True)
    if is_write:
        raise InteractionBrowserError("platform_action_failed", f"百家号互动接口拒绝请求 (errno={errno})")
    raise InteractionBrowserError("page_not_ready", f"百家号评论接口读取失败 (errno={errno})")


def _baidu_comment_id(row: Mapping[str, Any]) -> str:
    for key in ("reply_id", "comment_id", "id"):
        val = row.get(key)
        text = str(val).strip() if type(val) in (str, int) else ""
        if text and is_submission_id(text):
            return text
    return ""


def _baidu_row_matches_work(row: Mapping[str, Any], article_id: str, work_id: str) -> bool:
    row_article = str(row.get("article_id") or "").strip()
    row_nid = str(row.get("nid") or row.get("thread_id") or "").strip()
    if row_nid.startswith("sv_"):
        row_nid = row_nid[3:]
    if article_id:
        if row_article:
            return row_article == article_id
        if row_nid:
            return row_nid == work_id
        return True
    # Without server-side article_id filtering, require explicit nid == work_id match.
    return bool(row_nid and work_id and row_nid == work_id)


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
        return read_identity(
            lambda url: self.transport.get_json(url, headers={"Referer": CREATOR_HOME_REFERER})
        )

    def read_submission(self, submission_id: str) -> dict[str, Any]:
        return read_submission(self.transport.get_json, submission_id)

    def read_work_url(self, target: str, work_id: str) -> str:
        return read_work_url(self.transport.get_json, target, work_id)

    def read_metrics_row(self, title: str, submission_id: str, work_id: str) -> dict[str, Any]:
        return read_metrics_row(self.transport.get_json, title, submission_id, work_id)

    def read_account_metrics_page(self, *, page: int = 1, page_size: int = 20) -> dict[str, dict[str, int]]:
        """Batch-read 1 page of published video metrics via `/pcui/article/lists` (1 request per account)."""
        query = urlencode({"currentPage": page, "pageSize": page_size, "type": "video"})
        try:
            response = self.transport.get_json(BAIJIAHAO_ORIGIN + ARTICLE_LISTS_PATH + "?" + query)
        except (ProfileHttpError, PlatformApiError):
            raise MetricsError("unavailable") from None
        status = response.get("status")
        if status in (401, 403) or (isinstance(status, int) and 300 <= status < 400):
            raise MetricsError("auth_expired")
        if status == 429:
            raise MetricsError("rate_limited")
        body = response.get("json")
        errno = body.get("errno") if isinstance(body, Mapping) else None
        if errno in _BAIDU_AUTH_ERRNOS:
            raise MetricsError("auth_expired")
        if status != 200 or not isinstance(body, Mapping) or errno != 0:
            raise MetricsError("unavailable")
        data = body.get("data") if isinstance(body.get("data"), Mapping) else {}
        rows = data.get("list") if isinstance(data.get("list"), list) else []
        results: dict[str, dict[str, int]] = {}
        mapping = {
            "view": "read_amount",
            "like": "like_amount",
            "favorite": "collection_amount",
            "reply": "comment_amount",
        }
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            sub_id = str(row.get("article_id") or row.get("id") or "").strip()
            nid = str(row.get("nid") or "").strip()
            if nid.startswith("sv_"):
                nid = nid[3:]
            counts: dict[str, int] = {}
            for dst, src in mapping.items():
                raw = row.get(src)
                if type(raw) is int and 0 <= raw <= 9007199254740991:
                    counts[dst] = raw
                elif isinstance(raw, str) and raw.isdecimal():
                    counts[dst] = int(raw)
            if "view" not in counts:
                continue
            if sub_id:
                results[sub_id] = counts
            if nid:
                results[nid] = counts
        return results

    def read_account_comments_page(
        self,
        owner_uid: str,
        *,
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, list[dict[str, Any]]]:
        """Pull 1 page of recent comments across the account's works via `/pcui/comment/list`."""
        url = BAIJIAHAO_ORIGIN + COMMENT_LIST_PATH + "?" + urlencode({"page": page, "size": page_size})
        try:
            response = self.transport.get_json(url, headers={"Referer": COMMENT_REFERER})
        except (ProfileHttpError, PlatformApiError):
            raise InteractionBrowserError("page_not_ready", "百家号评论列表接口暂时不可达") from None
        body = _check_baidu_interaction_response(response, is_write=False)
        data = body.get("data") if isinstance(body.get("data"), Mapping) else {}
        raw_list = data.get("reply_list")
        if raw_list is None:
            raw_list = data.get("list") or []
        if not isinstance(raw_list, list):
            return {}
        grouped: dict[str, list[dict[str, Any]]] = {}
        seen_per_key: dict[str, set[str]] = {}
        for item in raw_list:
            if not isinstance(item, Mapping):
                continue
            article_id = str(item.get("article_id") or "").strip()
            nid = str(item.get("nid") or item.get("thread_id") or "").strip()
            if nid.startswith("sv_"):
                nid = nid[3:]
            key = article_id or nid
            if not key:
                continue
            cid = _baidu_comment_id(item)
            if not cid:
                continue
            seen = seen_per_key.setdefault(key, set())
            if cid in seen:
                continue
            author = str(item.get("uname") or item.get("author_name") or item.get("user_name") or "").strip()[:255]
            content = str(item.get("content") or item.get("reply_content") or "").strip()
            when = _parse_baidu_timestamp(
                item.get("create_time") or item.get("ctime") or item.get("comment_time") or item.get("time")
            )
            if not author or not content or not when:
                continue
            is_pinned = bool(item.get("is_top") or item.get("is_pinned"))
            has_author_reply = bool(
                item.get("is_author_replied")
                or item.get("author_replied")
                or item.get("reply_status") == "replied"
            )
            row: dict[str, Any] = {
                "platform_comment_id": cid,
                "author_name": author,
                "content": content,
                "commented_at": when,
                "is_pinned": is_pinned,
                "reply_status": "replied" if has_author_reply else "unreplied",
            }
            parent_id = str(item.get("parent_id") or item.get("parent_reply_id") or "").strip()
            if parent_id and is_submission_id(parent_id) and parent_id != cid:
                row["extra_json"] = {"parent_comment_id": parent_id}
            seen.add(cid)
            grouped.setdefault(key, []).append(row)
            if article_id and nid and nid != article_id:
                grouped.setdefault(nid, []).append(row)
        return grouped

    def read_comments(
        self,
        article_id: str,
        work_id: str,
        owner_uid: str,
        *,
        max_pages: int = 10,
        page_size: int = 20,
    ) -> dict[str, Any]:
        """Read Baijiahao creator comments via `/pcui/comment/list?page=&size=` into Cloud schema."""
        if not is_submission_id(work_id) or (article_id and not is_submission_id(article_id)):
            raise InteractionBrowserError("invalid_target", "百家号作品或投稿 ID 无效")
        comments: list[dict[str, Any]] = []
        seen: set[str] = set()
        complete = True
        pinned_seen = False

        for page in range(1, max_pages + 1):
            params: dict[str, Any] = {"page": page, "size": page_size}
            if article_id:
                params["article_id"] = article_id
            url = BAIJIAHAO_ORIGIN + COMMENT_LIST_PATH + "?" + urlencode(params)
            try:
                response = self.transport.get_json(url, headers={"Referer": COMMENT_REFERER})
            except (ProfileHttpError, PlatformApiError):
                raise InteractionBrowserError("page_not_ready", "百家号评论接口暂时不可达") from None
            body = _check_baidu_interaction_response(response, is_write=False)
            data = body.get("data")
            if not isinstance(data, Mapping):
                raise InteractionBrowserError("page_not_ready", "百家号评论接口缺少 data 字段")
            raw_list = data.get("reply_list")
            if raw_list is None:
                raw_list = data.get("list") or []
            if not isinstance(raw_list, list):
                raise InteractionBrowserError("page_not_ready", "百家号评论列表结构异常")
            for item in raw_list:
                if not isinstance(item, Mapping):
                    continue
                if not _baidu_row_matches_work(item, article_id, work_id):
                    continue
                cid = _baidu_comment_id(item)
                if not cid or cid in seen:
                    continue
                author = str(item.get("uname") or item.get("author_name") or item.get("user_name") or "").strip()[:255]
                content = str(item.get("content") or item.get("reply_content") or "").strip()
                when = _parse_baidu_timestamp(
                    item.get("create_time") or item.get("ctime") or item.get("comment_time") or item.get("time")
                )
                if not author or not content or not when:
                    complete = False
                    continue
                is_pinned = bool(item.get("is_top") or item.get("is_pinned")) and not pinned_seen
                if is_pinned:
                    pinned_seen = True
                has_author_reply = bool(
                    item.get("is_author_replied")
                    or item.get("author_replied")
                    or item.get("reply_status") == "replied"
                    or (
                        isinstance(item.get("sub_reply_list"), list)
                        and any(
                            str(sub.get("app_id") or sub.get("uid") or "") == owner_uid
                            for sub in item["sub_reply_list"]
                            if isinstance(sub, Mapping)
                        )
                    )
                )
                row: dict[str, Any] = {
                    "platform_comment_id": cid,
                    "author_name": author,
                    "content": content,
                    "commented_at": when,
                    "is_pinned": is_pinned,
                    "reply_status": "replied" if has_author_reply else "unreplied",
                }
                parent_id = str(item.get("parent_id") or item.get("parent_reply_id") or "").strip()
                if parent_id and is_submission_id(parent_id) and parent_id != cid:
                    row["extra_json"] = {"parent_comment_id": parent_id}
                seen.add(cid)
                comments.append(row)
            if len(raw_list) < page_size:
                break
        else:
            complete = False

        return {"comments": comments, "complete": complete}

    def reply_comment(
        self,
        article_id: str,
        work_id: str,
        comment_id: str | None,
        content: str,
    ) -> dict[str, str]:
        if not is_submission_id(work_id) or (article_id and not is_submission_id(article_id)):
            raise InteractionBrowserError("invalid_target", "百家号作品或投稿 ID 无效")
        if not isinstance(content, str) or not content.strip():
            raise InteractionBrowserError("invalid_target", "评论或回复正文不能为空")
        form: dict[str, Any] = {"content": content, "nid": "sv_" + work_id}
        if article_id:
            form["article_id"] = article_id
        if comment_id is not None:
            if not is_submission_id(comment_id):
                raise InteractionBrowserError("invalid_target", "百家号目标评论 ID 无效")
            form["reply_id"] = comment_id
        try:
            response = self.transport.post_form(
                BAIJIAHAO_ORIGIN + COMMENT_REPLY_PATH,
                form,
                headers={"Referer": COMMENT_REFERER, "Origin": BAIJIAHAO_ORIGIN},
            )
        except (ProfileHttpError, PlatformApiError):
            raise InteractionBrowserError("result_uncertain", "百家号评论提交后响应丢失，结果待人工核实") from None
        body = _check_baidu_interaction_response(response, is_write=True)
        data = body.get("data") if isinstance(body.get("data"), Mapping) else {}
        new_id = _baidu_comment_id(data)
        if not new_id:
            raise InteractionBrowserError("result_uncertain", "百家号评论提交未返回可确认的新评论 ID")
        return {"platform_comment_id": new_id}

    def pin_comment(self, article_id: str, comment_id: str, *, pinned: bool = True) -> dict[str, Any]:
        if not is_submission_id(comment_id):
            raise InteractionBrowserError("invalid_target", "百家号目标评论 ID 无效")
        form: dict[str, Any] = {"reply_id": comment_id, "is_top": 1 if pinned else 0}
        if article_id:
            form["article_id"] = article_id
        try:
            response = self.transport.post_form(
                BAIJIAHAO_ORIGIN + COMMENT_TOP_PATH,
                form,
                headers={"Referer": COMMENT_REFERER, "Origin": BAIJIAHAO_ORIGIN},
            )
        except (ProfileHttpError, PlatformApiError):
            raise InteractionBrowserError("result_uncertain", "百家号置顶操作提交后响应丢失，结果待人工核实") from None
        _check_baidu_interaction_response(response, is_write=True)
        return {}

    def delete_comment(self, article_id: str, comment_id: str) -> dict[str, Any]:
        if not is_submission_id(comment_id):
            raise InteractionBrowserError("invalid_target", "百家号目标评论 ID 无效")
        form: dict[str, Any] = {"reply_id": comment_id}
        if article_id:
            form["article_id"] = article_id
        try:
            response = self.transport.post_form(
                BAIJIAHAO_ORIGIN + COMMENT_DELETE_PATH,
                form,
                headers={"Referer": COMMENT_REFERER, "Origin": BAIJIAHAO_ORIGIN},
            )
        except (ProfileHttpError, PlatformApiError):
            raise InteractionBrowserError("result_uncertain", "百家号删评操作提交后响应丢失，结果待人工核实") from None
        _check_baidu_interaction_response(response, is_write=True)
        return {}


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

    def read_submission(self, submission_id: str) -> dict[str, Any]:
        return self._api.read_submission(submission_id)

    def read_work_url(self, target: str, work_id: str) -> str:
        return self._api.read_work_url(target, work_id)

    def read_metrics_row(self, title: str, submission_id: str, work_id: str) -> dict[str, Any]:
        return self._api.read_metrics_row(title, submission_id, work_id)

    def close(self) -> None:
        self._api.close()
