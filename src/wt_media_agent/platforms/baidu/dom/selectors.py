"""Centralized Baidu (Baijiahao) UI selectors — the single place to update when Baijiahao changes DOM."""

from __future__ import annotations


class BaiduPublishSelectors:
    """Selectors for Baijiahao video editor (https://baijiahao.baidu.com/builder/rc/edit?type=videoV2)."""

    HOME_URL = "https://baijiahao.baidu.com/builder/rc/home"
    EDIT_URL = "https://baijiahao.baidu.com/builder/rc/edit?type=videoV2"

    FILE_INPUT_ALL = "input[type=file]"
    HOME_PUBLISH_BTN = "#home-publish-btn"
    HOME_STATISTIC_CARD = "#home-statistic-card"
    POPOVER_VISIBLE = ".cheetah-popover-inner:visible"
    VIDEO_ENTRY_TEXT = "发布视频"
    CHALLENGE_DIALOG = ".passMod_dialog-wrapper:visible"

    VIDEO_FILE_INPUT = 'input[type=file][accept*=".mp4"]'
    COVER_TABS_CONTAINER = "#cover-tabs-container"
    REPLACE_VIDEO_FILE_INPUT = '#cover-tabs-container > :not(.cover-add) input[type=file][accept*=".mp4"]'
    DESCRIPTION_EDITOR = "[contenteditable=true]"
    BLANK_UPLOAD_BTN = "上传视频"
    VIDEO_ELEMENT = "video"
    COVER_PREVIEW_IMG = "[data-testid=cover-preview] img"
    COVER_SLOTS = "[data-testid=cover-preview], [data-testid=select-cover]"
    PUBLISH_BTN = "发布"
    DIALOG_VISIBLE = "[role=dialog]:visible"
    ONBOARDING_CONFIRM_BTN = "我知道了"
    DECLARATION_PLACEHOLDER = "请选择创作声明"
    DIALOG_CONFIRM_BTN = "确定"
    IMAGE_FILE_INPUT = 'input[type=file][accept="image/*"]'

    TOPIC_LIST = '[class*="topicList"]'
    TOPIC_ITEM = '[class*="topicList"] [class*="topicItem"][role="button"]:visible'
    TOPIC_ITEM_NAME = '[class*="topicName"]'
    TOPIC_ITEM_READ_COUNT = '[class*="topicReadCount"]'
    TOPIC_TAG = 'span.video-title-tag[data-tag-type="topic"]'
    TOPIC_CREATE_LABEL = "新建话题"
    TOPIC_SEARCH_PATH = "/pcui/pcpublisher/searchtopic"


class BaiduInteractionSelectors:
    """Selectors for Baijiahao work interaction scenes."""

    LOGIN_HOSTS = frozenset({"passport.baidu.com"})
    CHALLENGE = ".passMod_dialog-wrapper:visible"
    SURFACE = "main > .comment-container"
    AUTHOR = "main > .article-author a[rel=author][data-user-id]"
    COMMENT_ID_ATTR = "data-comment-id"
