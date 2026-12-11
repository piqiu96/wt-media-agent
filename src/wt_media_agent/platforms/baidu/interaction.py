"""Baidu work interaction entrypoints: dual-mode API driver (DIRECT_API / BROWSER_API) + DOM fallback."""

from __future__ import annotations

from typing import Any, Mapping

from wt_media_agent.platforms.baidu.api import BAIDU_COOKIE_DOMAINS, BaiduApi, COMMENT_REFERER
from wt_media_agent.platforms.baidu.dom.interaction_page import BaiduInteractionAdapter
from wt_media_agent.platforms.baidu.rules import BAIJIAHAO_ORIGIN
from wt_media_agent.platforms.core.api_client import BrowserPageTransport
from wt_media_agent.platforms.core.errors import InteractionBrowserError
from wt_media_agent.platforms.core.interaction_base import COMMENT_ACTIONS, is_decimal_id
from wt_media_agent.runtime.constants import PlatformId

_POSTS = {"first_comment", "supplement_comment", "reply"}
_MODERATION = {"pin", "unpin", "delete"}


class BaiduApiInteractionDriver:
    """Executes Baijiahao comment sync and interaction actions over DIRECT_API or headless BROWSER_API."""

    platform_id = PlatformId.BAIDU

    def from_environment(self, environment: Mapping[str, Any], *, session_factory=None) -> BaiduApi:
        return BaiduApi.from_environment(environment, session_factory=session_factory)

    def from_page(self, page, *, timeout_ms: int = 15000) -> BaiduApi:
        transport = BrowserPageTransport(
            page,
            default_headers={"Referer": COMMENT_REFERER, "Origin": BAIJIAHAO_ORIGIN},
            cookie_domains=BAIDU_COOKIE_DOMAINS,
            timeout_ms=timeout_ms,
        )
        return BaiduApi(transport)

    def verify_owner(self, api: BaiduApi, expected_uid: str) -> None:
        if not is_decimal_id(expected_uid):
            raise InteractionBrowserError("invalid_target", "百家号原作者 UID 无效")
        identity = api.read_identity()
        status = identity.get("login_status")
        if status in {"not_logged_in", "expired"}:
            raise InteractionBrowserError("awaiting_human", "原发布账号未登录或登录已失效", auth_refreshable=True)
        if status != "normal":
            raise InteractionBrowserError("account_unverified", "百家号创作者账号接口未返回有效身份")
        if identity.get("platform_account_id") != expected_uid:
            raise InteractionBrowserError("account_mismatch", "当前账号与原发布账号不一致")

    def read_comments(self, api: BaiduApi, claim: Mapping[str, Any]) -> dict[str, Any]:
        return api.read_comments(
            str(claim.get("platform_submission_id") or ""),
            claim["platform_work_id"],
            claim["platform_account_uid"],
        )

    def execute_action(
        self,
        api: BaiduApi,
        claim: Mapping[str, Any],
        *,
        action: str,
        content: str | None = None,
        target_comment_id: str | None = None,
        original_account: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(action, str) or action not in COMMENT_ACTIONS:
            raise InteractionBrowserError("unsupported_action", "百家号暂不支持此互动操作")
        if action in _POSTS:
            if not isinstance(content, str) or not content.strip():
                raise InteractionBrowserError("invalid_target", "发送评论或回复需要非空正文")
        elif content is not None:
            raise InteractionBrowserError("invalid_target", "当前操作不能携带评论正文")
        if action in _MODERATION or action == "reply":
            if not is_decimal_id(target_comment_id):
                raise InteractionBrowserError("invalid_target", "需要唯一有效的百家号评论 ID")
        elif target_comment_id is not None:
            raise InteractionBrowserError("invalid_target", "当前操作不接受评论目标")

        article_id = str(claim.get("platform_submission_id") or "")
        work_id = claim["platform_work_id"]
        if action in {"first_comment", "supplement_comment"}:
            return api.reply_comment(article_id, work_id, None, content or "")
        if action == "reply":
            return api.reply_comment(article_id, work_id, target_comment_id, content or "")
        if action == "pin":
            return api.pin_comment(article_id, target_comment_id or "", pinned=True)
        if action == "unpin":
            return api.pin_comment(article_id, target_comment_id or "", pinned=False)
        return api.delete_comment(article_id, target_comment_id or "")


__all__ = [
    "BaiduApiInteractionDriver",
    "BaiduInteractionAdapter",
    "InteractionBrowserError",
]
