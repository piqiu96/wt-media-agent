"""Bilibili work interactions through one verified browser scene."""

from __future__ import annotations

import re

from wt_media_agent.platforms.bilibili.dom.selectors import BilibiliInteractionSelectors
from wt_media_agent.platforms.bilibili.identity import read_bilibili_identity
from wt_media_agent.platforms.bilibili.rules import BilibiliPublicationError, work_url as av_url
from wt_media_agent.platforms.core.errors import InteractionBrowserError
from wt_media_agent.platforms.core.interaction_base import (
    BrowserInteractionBase,
    COMMENT_ACTIONS,
    fresh_status,
    unique_visible,
)


class BilibiliInteractionAdapter(BrowserInteractionBase):
    _identity_reader = staticmethod(read_bilibili_identity)
    _supported_actions = COMMENT_ACTIONS | {"like"}
    _login_hosts = set(BilibiliInteractionSelectors.LOGIN_HOSTS)
    _challenge = BilibiliInteractionSelectors.CHALLENGE
    _surface = BilibiliInteractionSelectors.SURFACE
    _author = BilibiliInteractionSelectors.AUTHOR
    _comment_id = BilibiliInteractionSelectors.COMMENT_ID_ATTR

    @staticmethod
    def _navigation_url(url, work_id):
        try:
            expected = av_url(work_id)
        except BilibiliPublicationError:
            raise InteractionBrowserError("invalid_target", "B 站作品 ID 无效") from None
        if not isinstance(url, str) or url not in {expected, expected + "/"}:
            raise InteractionBrowserError("invalid_target", "B 站作品链接与投稿 ID 不一致")
        return expected

    @staticmethod
    def _matches_work(page, work_id):
        if page.url in {av_url(work_id), av_url(work_id) + "/"}:
            return True
        match = re.fullmatch(r"https://www\.bilibili\.com/video/(BV[0-9A-Za-z]{10})/?", page.url)
        if match is None:
            return False
        return (
            page.evaluate(
                """([aid, bvid]) => {
            const video = window.__INITIAL_STATE__?.videoData;
            return video && String(video.aid) === aid && video.bvid === bvid;
        }""",
                [work_id, match[1]],
            )
            is True
        )

    @staticmethod
    def _author_uid(author):
        href = author.get_attribute("href") or ""
        match = re.fullmatch(r"(?:https:)?//space\.bilibili\.com/([1-9][0-9]{0,39})/?", href)
        return match[1] if match else None

    def _like(self, page):
        toolbar = unique_visible(page.locator(BilibiliInteractionSelectors.TOOLBAR))
        like = self._button(toolbar, BilibiliInteractionSelectors.LIKE_BUTTON_LABEL)
        state = like.get_attribute("aria-pressed", timeout=self.timeout_ms)
        if state == "true":
            return {}
        if state != "false":
            raise InteractionBrowserError("ambiguous_target", "B 站页面未提供明确的点赞状态")
        receipt = fresh_status(toolbar, "data-aid", self._work_id, BilibiliInteractionSelectors.LIKE_STATUS_LABEL)

        def confirm_unpressed():
            if like.get_attribute("aria-pressed", timeout=self.timeout_ms) != "false":
                raise InteractionBrowserError("ambiguous_target", "点赞状态在提交前已发生变化")

        return self._perform(
            page,
            like,
            lambda: {}
            if (
                unique_visible(like).get_attribute("aria-pressed", timeout=self.timeout_ms) == "true"
                and receipt.count()
                and unique_visible(receipt)
            )
            else None,
            preflight=confirm_unpressed,
        )
