"""Bilibili work interaction entrypoints: dual-mode API driver (DIRECT_API / BROWSER_API) + DOM fallback."""

from __future__ import annotations

from typing import Any, Mapping

from wt_media_agent.platforms.bilibili.api import BILIBILI_COOKIE_DOMAINS, BilibiliApi
from wt_media_agent.platforms.bilibili.dom.interaction_page import BilibiliInteractionAdapter
from wt_media_agent.platforms.bilibili.rules import work_url
from wt_media_agent.platforms.core.api_client import BrowserPageTransport
from wt_media_agent.platforms.core.errors import InteractionBrowserError
from wt_media_agent.platforms.core.execution import AuthRequirement
from wt_media_agent.platforms.core.interaction_base import COMMENT_ACTIONS, is_decimal_id
from wt_media_agent.runtime.constants import PlatformId

_POSTS = {"first_comment", "supplement_comment", "reply"}
_MODERATION = {"pin", "unpin", "delete"}
_SUPPORTED_API_ACTIONS = COMMENT_ACTIONS | {"like"}


class BilibiliApiInteractionDriver:
    """Executes Bilibili comment sync and interaction actions over DIRECT_API or headless BROWSER_API."""

    platform_id = PlatformId.BILIBILI

    def from_environment(self, environment: Mapping[str, Any], *, session_factory=None) -> BilibiliApi:
        return BilibiliApi.from_environment(
            environment,
            auth=AuthRequirement.ACCOUNT_WRITE,
            session_factory=session_factory,
        )

    def from_page(self, page, *, timeout_ms: int = 15000) -> BilibiliApi:
        transport = BrowserPageTransport(
            page,
            default_headers={"Referer": "https://www.bilibili.com/", "Origin": "https://www.bilibili.com"},
            cookie_domains=BILIBILI_COOKIE_DOMAINS,
            timeout_ms=timeout_ms,
        )
        return BilibiliApi(transport)

    def verify_owner(self, api: BilibiliApi, expected_uid: str) -> None:
        if not is_decimal_id(expected_uid):
            raise InteractionBrowserError("invalid_target", "B 站原作者 UID 无效")
        identity = api.read_identity()
        status = identity.get("login_status")
        if status in {"not_logged_in", "expired"}:
            raise InteractionBrowserError("awaiting_human", "原发布账号未登录或登录已失效", auth_refreshable=True)
        if status != "normal":
            raise InteractionBrowserError("account_unverified", "B 站账号接口未返回有效身份")
        if identity.get("platform_account_id") != expected_uid:
            raise InteractionBrowserError("account_mismatch", "当前账号与原发布账号不一致")

    def read_comments(self, api: BilibiliApi, claim: Mapping[str, Any]) -> dict[str, Any]:
        return api.read_comments(claim["platform_work_id"], claim["platform_account_uid"])

    def execute_action(
        self,
        api: BilibiliApi,
        claim: Mapping[str, Any],
        *,
        action: str,
        content: str | None = None,
        target_comment_id: str | None = None,
        original_account: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(action, str) or action not in _SUPPORTED_API_ACTIONS:
            raise InteractionBrowserError("unsupported_action", "B 站暂不支持此互动操作")
        if action == "like" and original_account is not True:
            raise InteractionBrowserError("account_mismatch", "作品点赞仅对原发布账号授权")
        if action in _POSTS:
            if not isinstance(content, str) or not content.strip():
                raise InteractionBrowserError("invalid_target", "发送评论或回复需要非空正文")
        elif content is not None:
            raise InteractionBrowserError("invalid_target", "当前操作不能携带评论正文")
        if action in _MODERATION or action == "reply":
            if not is_decimal_id(target_comment_id):
                raise InteractionBrowserError("invalid_target", "需要唯一有效的 B 站评论 ID")
        elif target_comment_id is not None:
            raise InteractionBrowserError("invalid_target", "当前操作不接受评论目标")

        aid = claim["platform_work_id"]
        # Validate work_url consistency if supplied.
        expected_url = work_url(aid)
        supplied_url = claim.get("work_url")
        if supplied_url and supplied_url not in {expected_url, expected_url + "/"}:
            raise InteractionBrowserError("invalid_target", "B 站作品链接与投稿 ID 不一致")

        if action == "like":
            return api.like_work(aid)
        if action in {"first_comment", "supplement_comment"}:
            return api.post_comment(aid, content or "")
        if action == "reply":
            return api.post_comment(aid, content or "", root_rpid=target_comment_id, parent_rpid=target_comment_id)
        if action == "pin":
            return api.pin_comment(aid, target_comment_id or "", pinned=True)
        if action == "unpin":
            return api.pin_comment(aid, target_comment_id or "", pinned=False)
        return api.delete_comment(aid, target_comment_id or "")


__all__ = [
    "BilibiliApiInteractionDriver",
    "BilibiliInteractionAdapter",
    "InteractionBrowserError",
]
