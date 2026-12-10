"""Baidu work interactions through one verified browser scene."""
from wt_media_agent.clients.baidu.publication import read_public_work_id
from wt_media_agent.platforms.baidu.identity import read_baidu_identity
from wt_media_agent.platforms.bilibili.interaction import (
    _BrowserInteractionAdapter, _COMMENT_ACTIONS, InteractionBrowserError,
)


class BaiduInteractionAdapter(_BrowserInteractionAdapter):
    _identity_reader = staticmethod(read_baidu_identity)
    _supported_actions = _COMMENT_ACTIONS
    _login_hosts = {'passport.baidu.com'}
    _challenge = '.passMod_dialog-wrapper:visible'
    _surface = 'main > .comment-container'
    _author = 'main > .article-author a[rel=author][data-user-id]'
    _comment_id = 'data-comment-id'

    @staticmethod
    def _navigation_url(url, work_id):
        if read_public_work_id(url) != work_id:
            raise InteractionBrowserError('invalid_target', '百度公开作品链接与作品 ID 不一致')
        return url

    @staticmethod
    def _matches_work(page, work_id):
        return read_public_work_id(page.url) == work_id

    @staticmethod
    def _author_uid(author):
        return author.get_attribute('data-user-id')
