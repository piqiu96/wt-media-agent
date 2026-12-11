"""Xiaohongshu (RED) atomic API SDK usable identically over DIRECT_API or BROWSER_API."""

from __future__ import annotations

from typing import Any, Mapping
from urllib.parse import urlencode

from wt_media_agent.platforms.core.api_client import BasePlatformApiClient, DirectHttpTransport, HttpTransport
from wt_media_agent.platforms.core.errors import InteractionBrowserError, MetricsError, PlatformApiError, ProfileHttpError
from wt_media_agent.platforms.core.execution import AuthRequirement
from wt_media_agent.platforms.xhs.rules import (
    COMMENT_DELETE_URL,
    COMMENT_LIST_URL,
    COMMENT_REPLY_URL,
    CREATOR_ME_URL,
    NOTE_LIST_URL,
    XHS_CREATOR_ORIGIN,
    XhsApiError,
    is_note_id,
    is_xhs_id,
    parse_xhs_creator_identity,
    parse_xhs_note_metrics,
    parse_xhs_timestamp,
)

from wt_media_agent.runtime.constants import PLATFORM_COOKIE_DOMAINS, PlatformId

XHS_API_ENDPOINTS = frozenset(
    {
        ("creator.xiaohongshu.com", "/api/galaxy/user/me"),
        ("creator.xiaohongshu.com", "/api/galaxy/creator/note/user/posted"),
        ("creator.xiaohongshu.com", "/api/galaxy/creator/comment/list"),
        ("creator.xiaohongshu.com", "/api/galaxy/creator/comment/reply"),
        ("creator.xiaohongshu.com", "/api/galaxy/creator/comment/delete"),
    }
)
XHS_COOKIE_DOMAINS = frozenset(PLATFORM_COOKIE_DOMAINS[PlatformId.XHS])


def _check_xhs_response(response: Mapping[str, Any], *, is_write: bool) -> dict[str, Any]:
    status = response.get("status")
    body = response.get("json")
    if status in (401, 403):
        raise InteractionBrowserError("awaiting_human", "小红书登录状态已失效，请重新登录", auth_refreshable=True)
    if status in (412, 429, 461):
        raise InteractionBrowserError("awaiting_human", "小红书触发安全验证或风控频控")
    if status != 200 or not isinstance(body, dict):
        if is_write:
            raise InteractionBrowserError("result_uncertain", "小红书写操作响应异常，结果待人工核实")
        raise InteractionBrowserError("page_not_ready", "小红书创作者接口响应异常")
    if body.get("code") in (-100, -101, 401, 403):
        raise InteractionBrowserError("awaiting_human", "小红书登录状态已失效", auth_refreshable=True)
    if body.get("success") is False or (type(body.get("code")) is int and body["code"] != 0):
        if is_write:
            raise InteractionBrowserError("platform_action_failed", f"小红书接口拒绝请求 (code={body.get('code')})")
        raise InteractionBrowserError("page_not_ready", f"小红书接口读取失败 (code={body.get('code')})")
    return body


class XhsApi(BasePlatformApiClient):
    """Atomic Xiaohongshu creator SDK usable over DirectHttpTransport or BrowserPageTransport."""

    def __init__(self, transport: HttpTransport) -> None:
        super().__init__(transport)

    @classmethod
    def from_environment(
        cls,
        environment: Mapping[str, Any],
        *,
        session_factory=None,
        proxy_resolver=None,
    ) -> XhsApi:
        headers = {"Referer": XHS_CREATOR_ORIGIN + "/", "Origin": XHS_CREATOR_ORIGIN}
        if session_factory is not None:
            session = session_factory(
                environment,
                allowed_endpoints=XHS_API_ENDPOINTS,
                cookie_domains=XHS_COOKIE_DOMAINS,
                headers=headers,
            )
            return cls(session)
        transport = DirectHttpTransport(
            environment,
            allowed_endpoints=XHS_API_ENDPOINTS,
            cookie_domains=XHS_COOKIE_DOMAINS,
            auth=AuthRequirement.ACCOUNT_READ,
            headers=headers,
            proxy_resolver=proxy_resolver,
        )
        return cls(transport)

    def read_identity(self) -> dict[str, object]:
        response = self.transport.get_json(CREATOR_ME_URL, headers={"Referer": XHS_CREATOR_ORIGIN + "/"})
        if response.get("status") in (401, 403):
            return parse_xhs_creator_identity({"code": 401, "success": False})
        if response.get("status") in (412, 429, 461):
            return {"login_status": "rate_limited", "platform_account_id": "", "name": "", "avatar_url": ""}
        if response.get("status") != 200:
            return {"login_status": "environment_error", "platform_account_id": "", "name": "", "avatar_url": ""}
        return parse_xhs_creator_identity(response.get("json"))

    def read_notes(self, *, page: int = 0, tab: int = 0) -> list[dict[str, Any]]:
        query = urlencode({"tab": tab, "page": page})
        try:
            response = self.transport.get_json(NOTE_LIST_URL + "?" + query)
        except (ProfileHttpError, PlatformApiError) as exc:
            raise XhsApiError("小红书作品列表接口不可达") from exc
        if response.get("status") in (412, 429, 461):
            raise MetricsError("rate_limited")
        body = response.get("json")
        if response.get("status") != 200 or not isinstance(body, Mapping) or body.get("success") is False:
            raise XhsApiError("小红书作品列表读取失败")
        data = body.get("data") if isinstance(body.get("data"), Mapping) else {}
        notes = data.get("notes") or []
        return [n for n in notes if isinstance(n, dict)]

    def read_note_metrics(self, note_id: str, *, max_pages: int = 5) -> dict[str, int]:
        if not is_note_id(note_id):
            raise MetricsError("identity_mismatch")
        for page in range(max_pages):
            try:
                notes = self.read_notes(page=page)
            except XhsApiError:
                raise MetricsError("unavailable") from None
            for row in notes:
                if str(row.get("id") or row.get("note_id") or "") == note_id:
                    return parse_xhs_note_metrics(row)
            if not notes:
                break
        raise MetricsError("work_deleted")

    def read_comments(self, note_id: str, owner_uid: str, *, max_pages: int = 10) -> dict[str, Any]:
        if not is_note_id(note_id):
            raise InteractionBrowserError("invalid_target", "小红书笔记 ID 无效")
        comments: list[dict[str, Any]] = []
        seen: set[str] = set()
        complete = True
        cursor = ""
        for _ in range(max_pages):
            params = {"note_id": note_id, "cursor": cursor}
            try:
                response = self.transport.get_json(COMMENT_LIST_URL + "?" + urlencode(params))
            except (ProfileHttpError, PlatformApiError):
                raise InteractionBrowserError("page_not_ready", "小红书评论接口暂时不可达") from None
            body = _check_xhs_response(response, is_write=False)
            data = body.get("data") if isinstance(body.get("data"), Mapping) else {}
            rows = data.get("comments") or []
            if not isinstance(rows, list):
                raise InteractionBrowserError("page_not_ready", "小红书评论列表结构异常")
            for item in rows:
                if not isinstance(item, Mapping):
                    continue
                cid = str(item.get("id") or item.get("comment_id") or "").strip()
                if not is_xhs_id(cid) or cid in seen:
                    continue
                user = item.get("user_info") if isinstance(item.get("user_info"), Mapping) else {}
                author = str(user.get("nickname") or item.get("author_name") or "").strip()[:255]
                content = str(item.get("content") or "").strip()
                when = parse_xhs_timestamp(item.get("create_time") or item.get("time"))
                if not author or not content or not when:
                    complete = False
                    continue
                sub_comments = item.get("sub_comments") or []
                replied = any(
                    str((sub.get("user_info") or {}).get("user_id") or "") == owner_uid
                    for sub in sub_comments
                    if isinstance(sub, Mapping)
                )
                row: dict[str, Any] = {
                    "platform_comment_id": cid,
                    "author_name": author,
                    "content": content,
                    "commented_at": when,
                    "is_pinned": False,
                    "reply_status": "replied" if replied else "unreplied",
                }
                seen.add(cid)
                comments.append(row)
            has_more = data.get("has_more") is True
            next_cursor = str(data.get("cursor") or "")
            if not has_more or not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor
        else:
            complete = False
        return {"comments": comments, "complete": complete}

    def post_comment(self, note_id: str, content: str, *, target_comment_id: str | None = None) -> dict[str, str]:
        if not is_note_id(note_id):
            raise InteractionBrowserError("invalid_target", "小红书笔记 ID 无效")
        if not isinstance(content, str) or not content.strip():
            raise InteractionBrowserError("invalid_target", "评论正文不能为空")
        payload: dict[str, Any] = {"note_id": note_id, "content": content}
        if target_comment_id is not None:
            if not is_xhs_id(target_comment_id):
                raise InteractionBrowserError("invalid_target", "小红书目标评论 ID 无效")
            payload["target_comment_id"] = target_comment_id
        try:
            response = self.transport.post_json(COMMENT_REPLY_URL, payload)
        except (ProfileHttpError, PlatformApiError):
            raise InteractionBrowserError("result_uncertain", "小红书评论提交后响应丢失，结果待人工核实") from None
        body = _check_xhs_response(response, is_write=True)
        data = body.get("data") if isinstance(body.get("data"), Mapping) else {}
        comment = data.get("comment") if isinstance(data.get("comment"), Mapping) else data
        new_id = str(comment.get("id") or comment.get("comment_id") or "").strip()
        if not is_xhs_id(new_id):
            raise InteractionBrowserError("result_uncertain", "小红书评论提交未返回可确认的新评论 ID")
        return {"platform_comment_id": new_id}

    def delete_comment(self, note_id: str, comment_id: str) -> dict[str, Any]:
        if not is_note_id(note_id) or not is_xhs_id(comment_id):
            raise InteractionBrowserError("invalid_target", "小红书笔记或评论 ID 无效")
        try:
            response = self.transport.post_json(COMMENT_DELETE_URL, {"note_id": note_id, "comment_id": comment_id})
        except (ProfileHttpError, PlatformApiError):
            raise InteractionBrowserError("result_uncertain", "小红书删评操作提交后响应丢失，结果待人工核实") from None
        _check_xhs_response(response, is_write=True)
        return {}


__all__ = ["XHS_API_ENDPOINTS", "XHS_COOKIE_DOMAINS", "XhsApi"]
