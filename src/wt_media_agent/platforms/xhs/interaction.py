"""Xiaohongshu work interaction entrypoints: dual-mode API driver + isolated DOM fallback."""

from __future__ import annotations

from typing import Any, Mapping

from wt_media_agent.platforms.core.api_client import BrowserPageTransport
from wt_media_agent.platforms.core.errors import InteractionBrowserError
from wt_media_agent.platforms.xhs.api import XHS_COOKIE_DOMAINS, XhsApi
from wt_media_agent.platforms.xhs.dom.interaction_page import XhsInteractionAdapter
from wt_media_agent.platforms.xhs.rules import XHS_CREATOR_ORIGIN, is_xhs_id
from wt_media_agent.runtime.constants import PlatformId

_SUPPORTED_API_ACTIONS = {"first_comment", "supplement_comment", "reply", "delete"}
_POSTS = {"first_comment", "supplement_comment", "reply"}


class XhsApiInteractionDriver:
    """Executes Xiaohongshu comment sync and interaction actions over DIRECT_API or headless BROWSER_API."""

    platform_id = PlatformId.XHS

    def from_environment(self, environment: Mapping[str, Any], *, session_factory=None) -> XhsApi:
        return XhsApi.from_environment(environment, session_factory=session_factory)

    def from_page(self, page, *, timeout_ms: int = 15000) -> XhsApi:
        transport = BrowserPageTransport(
            page,
            default_headers={"Referer": XHS_CREATOR_ORIGIN + "/", "Origin": XHS_CREATOR_ORIGIN},
            cookie_domains=XHS_COOKIE_DOMAINS,
            timeout_ms=timeout_ms,
        )
        return XhsApi(transport)

    def verify_owner(self, api: XhsApi, expected_uid: str) -> None:
        if not is_xhs_id(expected_uid):
            raise InteractionBrowserError("invalid_target", "小红书原作者 ID 无效")
        identity = api.read_identity()
        status = identity.get("login_status")
        if status in {"not_logged_in", "expired"}:
            raise InteractionBrowserError("awaiting_human", "小红书原发布账号未登录或登录已失效", auth_refreshable=True)
        if status != "normal":
            raise InteractionBrowserError("account_unverified", "小红书账号接口未返回有效身份")
        if identity.get("platform_account_id") != expected_uid:
            raise InteractionBrowserError("account_mismatch", "当前账号与原发布账号不一致")

    def read_comments(self, api: XhsApi, claim: Mapping[str, Any]) -> dict[str, Any]:
        return api.read_comments(claim["platform_work_id"], claim["platform_account_uid"])

    def execute_action(
        self,
        api: XhsApi,
        claim: Mapping[str, Any],
        *,
        action: str,
        content: str | None = None,
        target_comment_id: str | None = None,
        original_account: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(action, str) or action not in _SUPPORTED_API_ACTIONS:
            raise InteractionBrowserError("unsupported_action", "小红书暂不支持此互动操作")
        note_id = claim["platform_work_id"]
        if action in _POSTS:
            if not isinstance(content, str) or not content.strip():
                raise InteractionBrowserError("invalid_target", "评论或回复正文不能为空")
            if action == "reply" and not is_xhs_id(target_comment_id):
                raise InteractionBrowserError("invalid_target", "需要有效的小红书目标评论 ID")
            return api.post_comment(note_id, content, target_comment_id=target_comment_id if action == "reply" else None)
        if not is_xhs_id(target_comment_id):
            raise InteractionBrowserError("invalid_target", "需要有效的小红书目标评论 ID")
        return api.delete_comment(note_id, target_comment_id or "")


__all__ = ["InteractionBrowserError", "XhsApiInteractionDriver", "XhsInteractionAdapter"]
