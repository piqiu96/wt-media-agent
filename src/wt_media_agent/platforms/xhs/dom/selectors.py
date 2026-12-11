"""Centralized Xiaohongshu UI selectors (all volatile DOM locators isolated here)."""

from __future__ import annotations

from wt_media_agent.platforms.core.dom_operator import SelectorSpec


class XhsPublishSelectors:
    VIDEO_INPUT = SelectorSpec(
        "VIDEO_INPUT",
        ("input.upload-input[type='file']", "input[type='file'][accept*='video']"),
    )
    TITLE_INPUT = SelectorSpec(
        "TITLE_INPUT",
        ("input[placeholder*='填写标题']", ".d-text input[type='text']"),
    )
    DESC_EDITOR = SelectorSpec(
        "DESC_EDITOR",
        ("#post-textarea", ".ql-editor[contenteditable='true']"),
    )
    SUBMIT_BUTTON = SelectorSpec(
        "SUBMIT_BUTTON",
        ("button.publishBtn", "button:has-text('发布')"),
    )


class XhsInteractionSelectors:
    LOGIN_HOSTS = ("passport.xiaohongshu.com",)
    CHALLENGE = ".captcha-modal:visible, .red-captcha:visible"
    SURFACE = ".comments-container"
    AUTHOR = ".author-wrapper a[href*='/user/profile/']"
    COMMENT_ID_ATTR = "data-comment-id"
