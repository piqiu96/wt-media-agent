"""Bilibili atomic API SDK usable identically over DIRECT_API or BROWSER_API."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import Any, Callable, Mapping
from urllib.parse import urlencode

from wt_media_agent.platforms.bilibili.rules import (
    CREATOR_ORIGIN,
    DETAIL_PATH,
    NAV_URL,
    SPI_URL,
    VIEW_URL,
    BilibiliPublicationError,
    decimal_id,
    identify_bilibili,
    parse_bilibili_metrics,
    response_data,
    submission_id,
    work_url,
)
from wt_media_agent.platforms.bilibili.wbi import WbiKeyCache, extract_wbi_keys, sign_wbi_params
from wt_media_agent.platforms.core.api_client import BasePlatformApiClient, DirectHttpTransport, HttpTransport
from wt_media_agent.platforms.core.errors import InteractionBrowserError, MetricsError, PlatformApiError, ProfileHttpError
from wt_media_agent.platforms.core.execution import AuthRequirement
from wt_media_agent.runtime.constants import PLATFORM_COOKIE_DOMAINS, PlatformId

REPLY_WBI_MAIN_URL = "https://api.bilibili.com/x/v2/reply/wbi/main"
REPLY_SUB_URL = "https://api.bilibili.com/x/v2/reply/reply"
REPLY_ADD_URL = "https://api.bilibili.com/x/v2/reply/add"
REPLY_TOP_URL = "https://api.bilibili.com/x/v2/reply/top"
REPLY_DEL_URL = "https://api.bilibili.com/x/v2/reply/del"
ARCHIVE_LIKE_URL = "https://api.bilibili.com/x/web-interface/archive/like"
FAV_DEAL_URL = "https://api.bilibili.com/x/v3/fav/resource/deal"
CREATOR_ARCHIVES_URL = "https://member.bilibili.com/x/web/archives"
CREATOR_REPLIES_URL = "https://member.bilibili.com/x/web/replies"

BILIBILI_API_ENDPOINTS = frozenset(
    {
        ("api.bilibili.com", "/x/web-interface/nav"),
        ("api.bilibili.com", "/x/web-interface/view"),
        ("api.bilibili.com", "/x/frontend/finger/spi"),
        ("api.bilibili.com", "/x/v2/reply/wbi/main"),
        ("api.bilibili.com", "/x/v2/reply/reply"),
        ("api.bilibili.com", "/x/v2/reply/add"),
        ("api.bilibili.com", "/x/v2/reply/top"),
        ("api.bilibili.com", "/x/v2/reply/del"),
        ("api.bilibili.com", "/x/web-interface/archive/like"),
        ("api.bilibili.com", "/x/v3/fav/resource/deal"),
        ("member.bilibili.com", DETAIL_PATH),
        ("member.bilibili.com", "/x/web/archives"),
        ("member.bilibili.com", "/x/web/replies"),
    }
)
BILIBILI_COOKIE_DOMAINS = frozenset(PLATFORM_COOKIE_DOMAINS[PlatformId.BILIBILI])

_WBI_CACHE = WbiKeyCache()
_AUTH_CODES = frozenset({-101, -111})
_RISK_CODES = frozenset({-412, -352, -509, -799, 12015, 12016, 12051, 12052})
_TARGET_CODES = frozenset({-404, 12002, 12006, 12022})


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


def _extract_rpid(item: Mapping[str, Any]) -> str:
    raw = item.get("rpid_str") if item.get("rpid_str") is not None else item.get("rpid")
    value = str(raw) if type(raw) in (str, int) else ""
    return value if decimal_id(value) else ""


def _parse_comment_row(
    item: Mapping[str, Any],
    *,
    is_pinned: bool,
    reply_status: str,
    parent_id: str | None = None,
) -> dict[str, Any] | None:
    rpid = _extract_rpid(item)
    if not rpid:
        return None
    member = item.get("member") if isinstance(item.get("member"), Mapping) else {}
    content_obj = item.get("content") if isinstance(item.get("content"), Mapping) else {}
    author = str(member.get("uname") or "").strip()[:255]
    message = str(content_obj.get("message") or "").strip()
    ctime = item.get("ctime")
    if not author or not message or type(ctime) is not int or ctime <= 0:
        return None
    commented_at = datetime.fromtimestamp(ctime, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    row: dict[str, Any] = {
        "platform_comment_id": rpid,
        "author_name": author,
        "content": message,
        "commented_at": commented_at,
        "is_pinned": is_pinned,
        "reply_status": reply_status,
    }
    if parent_id:
        row["extra_json"] = {"parent_comment_id": parent_id}
    return row


def _check_interaction_response(
    response: Mapping[str, Any],
    *,
    is_write: bool,
    allow_codes: frozenset[int] = frozenset(),
) -> dict[str, Any]:
    status = response.get("status")
    body = response.get("json")
    if status in (401, 403):
        raise InteractionBrowserError("awaiting_human", "B 站要求登录或登录已失效", auth_refreshable=True)
    if status in (412, 429):
        raise InteractionBrowserError("awaiting_human", "B 站触发访问风控或频控")
    if status != 200 or not isinstance(body, dict) or type(body.get("code")) is not int:
        if is_write:
            raise InteractionBrowserError("result_uncertain", "B 站写操作响应异常，结果待人工核实")
        raise InteractionBrowserError("page_not_ready", "B 站评论接口返回异常")
    code = body["code"]
    if code == 0 or code in allow_codes:
        return body
    if code in _AUTH_CODES:
        raise InteractionBrowserError("awaiting_human", "B 站登录状态或 CSRF 校验已失效", auth_refreshable=True)
    if code in _RISK_CODES:
        raise InteractionBrowserError("awaiting_human", "B 站接口触发风控验证，请人工处理")
    if code in _TARGET_CODES:
        raise InteractionBrowserError("invalid_target", "目标作品或评论不存在或已关闭评论")
    if is_write:
        raise InteractionBrowserError("platform_action_failed", f"B 站互动接口拒绝请求 (code={code})")
    raise InteractionBrowserError("page_not_ready", f"B 站评论读取失败 (code={code})")


class BilibiliApi(BasePlatformApiClient):
    """Atomic Bilibili SDK usable standalone or by higher-level adapters."""

    def __init__(self, transport: HttpTransport, *, cache_key: str = "default") -> None:
        super().__init__(transport)
        self._cache_key = cache_key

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
        headers = (
            {"Referer": CREATOR_ORIGIN + "/"}
            if auth != AuthRequirement.ANONYMOUS
            else {"Referer": "https://www.bilibili.com/"}
        )
        cache_key = str((environment or {}).get("host") or "default")
        if session_factory is not None:
            session = session_factory(
                environment,
                allowed_endpoints=BILIBILI_API_ENDPOINTS,
                cookie_domains=BILIBILI_COOKIE_DOMAINS,
                headers=headers,
            )
            return cls(session, cache_key=cache_key)
        transport = DirectHttpTransport(
            environment,
            allowed_endpoints=BILIBILI_API_ENDPOINTS,
            cookie_domains=BILIBILI_COOKIE_DOMAINS,
            auth=auth,
            headers=headers,
            proxy_resolver=proxy_resolver,
            jitter_range=jitter_range,
        )
        return cls(transport, cache_key=cache_key)

    def read_identity(self) -> dict[str, object]:
        response = self.transport.get_json(NAV_URL)
        payload = response.get("json") if response.get("status") == 200 else None
        keys = extract_wbi_keys(payload if isinstance(payload, Mapping) else None)
        if keys is not None:
            _WBI_CACHE.set(keys, self._cache_key)
        return identify_bilibili([], payload)

    def read_wbi_keys(self, *, force_refresh: bool = False) -> tuple[str, str]:
        if not force_refresh:
            cached = _WBI_CACHE.get(self._cache_key)
            if cached is not None:
                return cached
        response = self.transport.get_json(NAV_URL, headers={"Referer": "https://www.bilibili.com/"})
        payload = response.get("json") if response.get("status") == 200 else None
        keys = extract_wbi_keys(payload if isinstance(payload, Mapping) else None)
        if keys is None:
            raise InteractionBrowserError("page_not_ready", "未能获取 B 站 WBI 签名密钥")
        _WBI_CACHE.set(keys, self._cache_key)
        return keys

    def _require_csrf(self, csrf: str | None = None) -> str:
        token = (csrf or "").strip()
        if not token and hasattr(self.transport, "cookie_value"):
            token = str(self.transport.cookie_value("bili_jct") or "").strip()
        if not token:
            raise InteractionBrowserError("awaiting_human", "缺少 B 站写操作凭证 (bili_jct)", auth_refreshable=True)
        return token

    def _video_headers(self, aid: str) -> dict[str, str]:
        return {
            "Origin": "https://www.bilibili.com",
            "Referer": work_url(aid),
        }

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
            response = self.transport.get_json(
                VIEW_URL + "?" + urlencode({"aid": aid}),
                headers={"Referer": "https://www.bilibili.com/"},
            )
        except ProfileHttpError:
            raise MetricsError("unavailable") from None
        status = response.get("status")
        if status in (412, 429):
            raise MetricsError("rate_limited")
        if status != 200:
            raise MetricsError("unavailable")
        return parse_bilibili_metrics(aid, uid, response.get("json"))

    def read_creator_archives(self, *, pn: int = 1, ps: int = 20, status: str = "pubed") -> dict[str, dict[str, int]]:
        """Batch-read published archive metrics via creator endpoint (avoids per-video public rate limits)."""
        query = urlencode({"status": status, "pn": pn, "ps": ps})
        try:
            response = self.transport.get_json(
                CREATOR_ARCHIVES_URL + "?" + query,
                headers={"Referer": CREATOR_ORIGIN + "/platform/upload-manager/article"},
            )
        except (ProfileHttpError, PlatformApiError):
            raise MetricsError("unavailable") from None
        http_status = response.get("status")
        if http_status in (401, 403):
            raise MetricsError("auth_expired")
        if http_status in (412, 429):
            raise MetricsError("rate_limited")
        body = response.get("json")
        code = body.get("code") if isinstance(body, Mapping) else None
        if code in _AUTH_CODES:
            raise MetricsError("auth_expired")
        if code in _RISK_CODES:
            raise MetricsError("rate_limited")
        if http_status != 200 or not isinstance(body, Mapping) or code != 0:
            raise MetricsError("unavailable")
        data = body.get("data") if isinstance(body.get("data"), Mapping) else {}
        audits = data.get("arc_audits") or []
        results: dict[str, dict[str, int]] = {}
        if not isinstance(audits, list):
            return results
        fields = ("view", "like", "favorite", "coin", "reply", "danmaku")
        for item in audits:
            if not isinstance(item, Mapping):
                continue
            stat = item.get("stat")
            archive = item.get("Archive") if isinstance(item.get("Archive"), Mapping) else {}
            raw_aid = (stat.get("aid") if isinstance(stat, Mapping) else None) or archive.get("aid")
            aid = str(raw_aid) if type(raw_aid) in (str, int) else ""
            if not decimal_id(aid) or not isinstance(stat, Mapping):
                continue
            if any(type(stat.get(k)) is not int or not 0 <= stat[k] <= 9007199254740991 for k in fields):
                continue
            results[aid] = {k: stat[k] for k in fields}
        return results

    def read_account_comments_page(self, owner_uid: str, *, pn: int = 1, ps: int = 20) -> dict[str, list[dict[str, Any]]]:
        """Pull 1 page of recent comments across the account's works via creator inbox `/x/web/replies`."""
        query = urlencode({"order": "ctime", "filter": -1, "is_hidden": 0, "type": 1, "pn": pn, "ps": ps})
        try:
            response = self.transport.get_json(
                CREATOR_REPLIES_URL + "?" + query,
                headers={"Referer": CREATOR_ORIGIN + "/platform/comment/article"},
            )
        except (ProfileHttpError, PlatformApiError):
            raise InteractionBrowserError("page_not_ready", "B 站创作者评论列表接口暂时不可达") from None
        body = _check_interaction_response(response, is_write=False)
        data = body.get("data") if isinstance(body.get("data"), Mapping) else {}
        items = data.get("data") if isinstance(data.get("data"), list) else (data.get("replies") if isinstance(data.get("replies"), list) else [])
        grouped: dict[str, list[dict[str, Any]]] = {}
        seen_per_aid: dict[str, set[str]] = {}
        for item in items:
            if not isinstance(item, Mapping):
                continue
            raw_oid = item.get("oid")
            aid = str(raw_oid) if type(raw_oid) in (str, int) else ""
            if not decimal_id(aid):
                continue
            rpid = _extract_rpid(item)
            if not rpid:
                continue
            seen = seen_per_aid.setdefault(aid, set())
            if rpid in seen:
                continue
            replier_mid = str(item.get("mid") or (item.get("member") or {}).get("mid") or "")
            # Build uniform comment row from creator inbox item shape
            author = str(item.get("replier") or (item.get("member") or {}).get("uname") or "").strip()[:255]
            message = str(item.get("message") or (item.get("content") or {}).get("message") or "").strip()
            ctime = item.get("ctime")
            if not author or not message or type(ctime) is not int or ctime <= 0:
                continue
            commented_at = datetime.fromtimestamp(ctime, tz=timezone.utc).isoformat().replace("+00:00", "Z")
            reply_status = "replied" if (replier_mid == owner_uid or bool(item.get("up_replied"))) else "unreplied"
            is_pinned = bool(item.get("is_top") or item.get("top"))
            row: dict[str, Any] = {
                "platform_comment_id": rpid,
                "author_name": author,
                "content": message,
                "commented_at": commented_at,
                "is_pinned": is_pinned,
                "reply_status": reply_status,
            }
            raw_root = item.get("root") or item.get("parent")
            parent_id = str(raw_root) if type(raw_root) in (str, int) and str(raw_root) not in ("0", "") else ""
            if parent_id and decimal_id(parent_id) and parent_id != rpid:
                row["extra_json"] = {"parent_comment_id": parent_id}
            seen.add(rpid)
            grouped.setdefault(aid, []).append(row)
        return grouped

    def read_comments(
        self,
        aid: str,
        owner_uid: str,
        *,
        max_pages: int = 10,
        max_sub_pages: int = 3,
    ) -> dict[str, Any]:
        """Read work comments & replies via WBI-signed `/x/v2/reply/wbi/main` into Cloud schema."""
        try:
            clean_aid = submission_id(aid)
        except BilibiliPublicationError:
            raise InteractionBrowserError("invalid_target", "B 站作品 ID 无效") from None
        if not decimal_id(owner_uid):
            raise InteractionBrowserError("invalid_target", "B 站原作者 UID 无效")

        img_key, sub_key = self.read_wbi_keys()
        headers = self._video_headers(clean_aid)
        comments: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        offset = ""
        complete = True

        def append_root(item: Mapping[str, Any], *, pinned: bool) -> None:
            nonlocal complete
            rpid = _extract_rpid(item)
            if not rpid or rpid in seen_ids:
                return
            sub_items: list[Mapping[str, Any]] = [
                child for child in (item.get("replies") or ()) if isinstance(child, Mapping)
            ]
            rcount = item.get("rcount") if type(item.get("rcount")) is int else len(sub_items)
            sub_complete = True
            if rcount > len(sub_items):
                fetched_subs, sub_complete = self._read_sub_replies(
                    clean_aid, rpid, headers=headers, max_pages=max_sub_pages
                )
                if fetched_subs:
                    sub_items = fetched_subs
            owner_replied = any(
                str((child.get("member") or {}).get("mid") or "") == owner_uid
                for child in sub_items
                if isinstance(child.get("member"), Mapping)
            )
            if owner_replied:
                reply_status = "replied"
            elif sub_complete:
                reply_status = "unreplied"
            else:
                complete = False
                reply_status = "unreplied"
            row = _parse_comment_row(item, is_pinned=pinned, reply_status=reply_status)
            if row is None:
                complete = False
                return
            seen_ids.add(rpid)
            comments.append(row)
            for child in sub_items:
                child_id = _extract_rpid(child)
                if not child_id or child_id in seen_ids:
                    continue
                child_member = child.get("member") if isinstance(child.get("member"), Mapping) else {}
                child_mid = str(child_member.get("mid") or "")
                child_status = "replied" if child_mid == owner_uid else "unreplied"
                child_row = _parse_comment_row(child, is_pinned=False, reply_status=child_status, parent_id=rpid)
                if child_row is not None:
                    seen_ids.add(child_id)
                    comments.append(child_row)

        for page_index in range(max_pages):
            params = sign_wbi_params(
                {
                    "oid": clean_aid,
                    "type": 1,
                    "mode": 3,
                    "plat": 1,
                    "seek_rpid": "",
                    "web_location": "1315875",
                    "pagination_str": json.dumps({"offset": offset}, separators=(",", ":")),
                },
                img_key,
                sub_key,
            )
            try:
                response = self.transport.get_json(REPLY_WBI_MAIN_URL + "?" + urlencode(params), headers=headers)
            except (ProfileHttpError, PlatformApiError):
                raise InteractionBrowserError("page_not_ready", "B 站评论接口暂时不可达") from None
            body = _check_interaction_response(response, is_write=False)
            data = body.get("data")
            if not isinstance(data, Mapping):
                raise InteractionBrowserError("page_not_ready", "B 站评论接口缺少 data 字段")
            if page_index == 0:
                top_container = data.get("top") if isinstance(data.get("top"), Mapping) else {}
                upper_top = top_container.get("upper")
                if not isinstance(upper_top, Mapping):
                    upper_container = data.get("upper") if isinstance(data.get("upper"), Mapping) else {}
                    upper_top = upper_container.get("top")
                if isinstance(upper_top, Mapping):
                    append_root(upper_top, pinned=True)
            replies = data.get("replies") or []
            if isinstance(replies, list):
                for item in replies:
                    if isinstance(item, Mapping):
                        append_root(item, pinned=False)
            cursor = data.get("cursor") if isinstance(data.get("cursor"), Mapping) else {}
            is_end = cursor.get("is_end") is True
            pagination_reply = (
                cursor.get("pagination_reply") if isinstance(cursor.get("pagination_reply"), Mapping) else {}
            )
            next_offset = str(pagination_reply.get("next_offset") or "")
            if is_end or not next_offset or next_offset == offset:
                break
            offset = next_offset
        else:
            complete = False

        return {"comments": comments, "complete": complete}

    def _read_sub_replies(
        self,
        aid: str,
        root_rpid: str,
        *,
        headers: Mapping[str, str],
        max_pages: int,
    ) -> tuple[list[Mapping[str, Any]], bool]:
        collected: list[Mapping[str, Any]] = []
        for pn in range(1, max_pages + 1):
            query = urlencode({"type": 1, "oid": aid, "root": root_rpid, "pn": pn, "ps": 20})
            try:
                response = self.transport.get_json(REPLY_SUB_URL + "?" + query, headers=headers)
            except (ProfileHttpError, PlatformApiError):
                return collected, False
            if response.get("status") != 200:
                return collected, False
            body = response.get("json")
            if not isinstance(body, Mapping) or body.get("code") != 0:
                return collected, False
            data = body.get("data") if isinstance(body.get("data"), Mapping) else {}
            rows = data.get("replies") or []
            if isinstance(rows, list):
                collected.extend(r for r in rows if isinstance(r, Mapping))
            page_info = data.get("page") if isinstance(data.get("page"), Mapping) else {}
            total = page_info.get("count") if type(page_info.get("count")) is int else len(collected)
            if not rows or len(collected) >= total:
                return collected, True
        return collected, False

    def post_comment(
        self,
        aid: str,
        content: str,
        *,
        root_rpid: str | None = None,
        parent_rpid: str | None = None,
        csrf: str | None = None,
    ) -> dict[str, str]:
        """Post a top-level comment or reply via `/x/v2/reply/add`."""
        try:
            clean_aid = submission_id(aid)
        except BilibiliPublicationError:
            raise InteractionBrowserError("invalid_target", "B 站作品 ID 无效") from None
        if not isinstance(content, str) or not content.strip():
            raise InteractionBrowserError("invalid_target", "评论正文不能为空")
        token = self._require_csrf(csrf)
        form: dict[str, Any] = {
            "type": 1,
            "oid": clean_aid,
            "message": content,
            "plat": 1,
            "csrf": token,
        }
        if root_rpid:
            if not decimal_id(root_rpid):
                raise InteractionBrowserError("invalid_target", "目标评论 ID 无效")
            form["root"] = root_rpid
            form["parent"] = parent_rpid if parent_rpid and decimal_id(parent_rpid) else root_rpid
        try:
            response = self.transport.post_form(REPLY_ADD_URL, form, headers=self._video_headers(clean_aid))
        except (ProfileHttpError, PlatformApiError):
            raise InteractionBrowserError("result_uncertain", "B 站评论提交后响应丢失，结果待人工核实") from None
        body = _check_interaction_response(response, is_write=True)
        data = body.get("data") if isinstance(body.get("data"), Mapping) else {}
        rpid = _extract_rpid(data)
        if not rpid:
            raise InteractionBrowserError("result_uncertain", "B 站评论提交未返回可确认的新评论 ID")
        return {"platform_comment_id": rpid}

    def pin_comment(self, aid: str, rpid: str, *, pinned: bool = True, csrf: str | None = None) -> dict[str, Any]:
        try:
            clean_aid = submission_id(aid)
        except BilibiliPublicationError:
            raise InteractionBrowserError("invalid_target", "B 站作品 ID 无效") from None
        if not decimal_id(rpid):
            raise InteractionBrowserError("invalid_target", "目标评论 ID 无效")
        token = self._require_csrf(csrf)
        form = {
            "type": 1,
            "oid": clean_aid,
            "rpid": rpid,
            "action": 1 if pinned else 0,
            "csrf": token,
        }
        try:
            response = self.transport.post_form(REPLY_TOP_URL, form, headers=self._video_headers(clean_aid))
        except (ProfileHttpError, PlatformApiError):
            raise InteractionBrowserError("result_uncertain", "B 站置顶操作提交后响应丢失，结果待人工核实") from None
        _check_interaction_response(response, is_write=True)
        return {}

    def delete_comment(self, aid: str, rpid: str, *, csrf: str | None = None) -> dict[str, Any]:
        try:
            clean_aid = submission_id(aid)
        except BilibiliPublicationError:
            raise InteractionBrowserError("invalid_target", "B 站作品 ID 无效") from None
        if not decimal_id(rpid):
            raise InteractionBrowserError("invalid_target", "目标评论 ID 无效")
        token = self._require_csrf(csrf)
        form = {
            "type": 1,
            "oid": clean_aid,
            "rpid": rpid,
            "csrf": token,
        }
        try:
            response = self.transport.post_form(REPLY_DEL_URL, form, headers=self._video_headers(clean_aid))
        except (ProfileHttpError, PlatformApiError):
            raise InteractionBrowserError("result_uncertain", "B 站删评操作提交后响应丢失，结果待人工核实") from None
        _check_interaction_response(response, is_write=True)
        return {}

    def like_work(self, aid: str, *, csrf: str | None = None) -> dict[str, Any]:
        try:
            clean_aid = submission_id(aid)
        except BilibiliPublicationError:
            raise InteractionBrowserError("invalid_target", "B 站作品 ID 无效") from None
        token = self._require_csrf(csrf)
        form = {"aid": clean_aid, "like": 1, "csrf": token}
        try:
            response = self.transport.post_form(ARCHIVE_LIKE_URL, form, headers=self._video_headers(clean_aid))
        except (ProfileHttpError, PlatformApiError):
            raise InteractionBrowserError("result_uncertain", "B 站点赞操作提交后响应丢失，结果待人工核实") from None
        # code 65006 means already liked — idempotent success.
        _check_interaction_response(response, is_write=True, allow_codes=frozenset({65006}))
        return {}

    def favorite_work(self, aid: str, folder_id: str, *, csrf: str | None = None) -> dict[str, Any]:
        try:
            clean_aid = submission_id(aid)
        except BilibiliPublicationError:
            raise InteractionBrowserError("invalid_target", "B 站作品 ID 无效") from None
        if not decimal_id(folder_id):
            raise InteractionBrowserError("invalid_target", "收藏夹 ID 无效")
        token = self._require_csrf(csrf)
        form = {"rid": clean_aid, "type": 2, "add_media_ids": folder_id, "csrf": token}
        try:
            response = self.transport.post_form(FAV_DEAL_URL, form, headers=self._video_headers(clean_aid))
        except (ProfileHttpError, PlatformApiError):
            raise InteractionBrowserError("result_uncertain", "B 站收藏操作提交后响应丢失，结果待人工核实") from None
        _check_interaction_response(response, is_write=True)
        return {}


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
