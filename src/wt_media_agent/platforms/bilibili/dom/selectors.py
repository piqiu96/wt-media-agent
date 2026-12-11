"""Centralized Bilibili UI selectors — the single place to update when Bilibili changes DOM."""

from __future__ import annotations


class BilibiliPublishSelectors:
    """Selectors for Bilibili creator video editor (https://member.bilibili.com/platform/upload/video/frame)."""

    EDITOR_URL = "https://member.bilibili.com/platform/upload/video/frame"
    FILE_LIST_ROOT = ".file-list"
    FILE_ITEM_CONTENT = ".file-item-content"
    TITLE_PLACEHOLDER = "请输入稿件标题"
    PARTITION_CURRENT = ".video-human-type .select-item-cont"
    TAG_ITEMS = "#tag-container .tag-pre-wrp .label-item-v2-content"
    STATEMENT_PLACEHOLDER = "请选择符合您视频内容的创作声明"
    DESC_EDITOR = ".desc-container .ql-editor"
    COVER_MODULE_MAIN = ".cover-content .cover-module-main"
    COVER_EDITOR_VISIBLE = ".cover-editor:visible"
    COVER_EDITOR_4_3 = "#editor_4_3"
    COVER_SYNC_CHECKBOX = ".sync-checkbox input[type=checkbox]"
    COVER_UPLOAD_INPUT = ".cover-upload input[type=file]"
    COVER_DONE_TEXT = "完成"
    VISIBILITY_CONTAINER = ".vu-only-self .check-radio-v2-container"
    VISIBILITY_CHECKED = ".check-radio-v2-box-checked"
    RECREATE_VISIBLE = ".video-recreate:visible"
    SCHEDULE_SWITCH_ACTIVE = ".time-switch-wrp .switch-container.active:visible"
    SCHEDULE_DATE_SHOW = ".date-picker-date .date-show:visible"
    SCHEDULE_TIME_SHOW = ".date-picker-timer .date-show:visible"
    SUBMIT_NOW_TEXT = "立即投稿"
    SUBMIT_SCHEDULED_TEXT = "定时投稿"


class BilibiliInteractionSelectors:
    """Selectors for Bilibili work interaction scenes."""

    LOGIN_HOSTS = frozenset({"passport.bilibili.com"})
    CHALLENGE = ".geetest_panel:visible, .bili-captcha:visible, .bili-mini-login:visible"
    SURFACE = "#commentapp"
    AUTHOR = "main > .up-info-container a.up-name[rel=author]"
    COMMENT_ID_ATTR = "data-rpid"
    TOOLBAR = "main > .video-toolbar[role=toolbar]"
    LIKE_BUTTON_LABEL = "点赞"
    LIKE_STATUS_LABEL = "已点赞"
