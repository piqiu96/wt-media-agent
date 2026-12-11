"""Baidu work interactions through one verified browser scene."""

from __future__ import annotations

from wt_media_agent.platforms.baidu.dom.selectors import BaiduInteractionSelectors
from wt_media_agent.platforms.baidu.identity import read_baidu_identity
from wt_media_agent.platforms.baidu.rules import read_public_work_id
from wt_media_agent.platforms.core.errors import InteractionBrowserError
from wt_media_agent.platforms.core.interaction_base import BrowserInteractionBase, COMMENT_ACTIONS


class BaiduInteractionAdapter(BrowserInteractionBase):
    _identity_reader = staticmethod(read_baidu_identity)
    _supported_actions = COMMENT_ACTIONS
    _login_hosts = set(BaiduInteractionSelectors.LOGIN_HOSTS)
    _challenge = BaiduInteractionSelectors.CHALLENGE
    _surface = BaiduInteractionSelectors.SURFACE
    _author = BaiduInteractionSelectors.AUTHOR
    _comment_id = BaiduInteractionSelectors.COMMENT_ID_ATTR

    @staticmethod
    def _navigation_url(url, work_id):
        if read_public_work_id(url) != work_id:
            raise InteractionBrowserError("invalid_target", "百度公开作品链接与作品 ID 不一致")
        return url

    @staticmethod
    def _matches_work(page, work_id):
        return read_public_work_id(page.url) == work_id

    @staticmethod
    def _author_uid(author):
        return author.get_attribute("data-user-id")
