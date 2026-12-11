"""Xiaohongshu work interaction PageObject (all DOM selectors isolated in dom/)."""

from __future__ import annotations

import re

from wt_media_agent.platforms.core.errors import InteractionBrowserError
from wt_media_agent.platforms.core.interaction_base import BrowserInteractionBase
from wt_media_agent.platforms.xhs.dom.selectors import XhsInteractionSelectors
from wt_media_agent.platforms.xhs.identity import read_xhs_identity
from wt_media_agent.platforms.xhs.rules import XhsApiError, is_note_id, is_xhs_id, note_url, read_note_id_from_url


class XhsInteractionAdapter(BrowserInteractionBase):
    _identity_reader = staticmethod(read_xhs_identity)
    _is_valid_work_id = staticmethod(is_note_id)
    _is_valid_uid = staticmethod(is_xhs_id)
    _is_valid_comment_id = staticmethod(is_xhs_id)
    _supported_actions = {"first_comment", "supplement_comment", "reply", "delete"}
    _login_hosts = set(XhsInteractionSelectors.LOGIN_HOSTS)
    _challenge = XhsInteractionSelectors.CHALLENGE
    _surface = XhsInteractionSelectors.SURFACE
    _author = XhsInteractionSelectors.AUTHOR
    _comment_id = XhsInteractionSelectors.COMMENT_ID_ATTR

    @staticmethod
    def _navigation_url(url, work_id):
        try:
            expected = note_url(work_id)
        except XhsApiError:
            raise InteractionBrowserError("invalid_target", "小红书笔记 ID 无效") from None
        if not isinstance(url, str) or read_note_id_from_url(url) != work_id:
            raise InteractionBrowserError("invalid_target", "小红书作品链接与笔记 ID 不一致")
        return expected

    @staticmethod
    def _matches_work(page, work_id):
        return read_note_id_from_url(page.url) == work_id

    @staticmethod
    def _author_uid(author):
        href = author.get_attribute("href") or ""
        match = re.search(r"/user/profile/([0-9a-fA-F]{24})", href)
        return match[1] if match else None
