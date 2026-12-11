"""Xiaohongshu video publish PageObject (all DOM operations isolated in dom/)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from wt_media_agent.platforms.core.dom_operator import DomOperator
from wt_media_agent.platforms.publish import PublicationInputError
from wt_media_agent.platforms.xhs.dom.selectors import XhsPublishSelectors
from wt_media_agent.platforms.xhs.rules import PUBLISH_EDITOR_URL, is_note_id
from wt_media_agent.runtime.constants import PlatformId


class XhsPublishPage:
    """Atomic DOM driver for Xiaohongshu creator video publish editor."""

    def __init__(self, *, timeout_ms: int = 15000) -> None:
        self.timeout_ms = timeout_ms
        self._capture: dict[str, Any] = {"count": 0, "note_id": ""}
        self._page = None
        self._submitted = False

    def protect_scene(self, page) -> None:
        self._page = page

        def on_response(response) -> None:
            url = urlsplit(response.url)
            if response.request.method == "POST" and url.path.endswith("/web_api/sns/v2/note"):
                self._capture["count"] += 1
                if response.status == 200:
                    try:
                        body = json.loads(response.text())
                        data = body.get("data") if isinstance(body, dict) else {}
                        note_id = str((data or {}).get("id") or "")
                        if is_note_id(note_id):
                            self._capture["note_id"] = note_id
                    except Exception:  # noqa: BLE001
                        pass

        page.on("response", on_response)

    def fill_form(self, page, payload, *, stopped=lambda: False) -> list[str]:
        self._page = page
        if stopped():
            raise PublicationInputError("publication stopped")
        page.goto(PUBLISH_EDITOR_URL, wait_until="domcontentloaded", timeout=30000)
        op = DomOperator(page, platform=PlatformId.XHS, page_name="publish", timeout_ms=self.timeout_ms)
        video_input = op.locate_unique(XhsPublishSelectors.VIDEO_INPUT)
        video_input.set_input_files(str(Path(payload.video)))
        title = str(payload.content.get("title") or "").strip()
        desc = str(payload.content.get("description") or "").strip()
        if title:
            op.fill_unique(XhsPublishSelectors.TITLE_INPUT, title)
        if desc:
            editor = op.locate_unique(XhsPublishSelectors.DESC_EDITOR)
            editor.fill(desc)
        return []

    def submit(self) -> None:
        if self._submitted or self._page is None:
            raise PublicationInputError("Xiaohongshu publish cannot be repeated")
        self._submitted = True
        op = DomOperator(self._page, platform=PlatformId.XHS, page_name="publish", timeout_ms=self.timeout_ms)
        op.click_unique(XhsPublishSelectors.SUBMIT_BUTTON)

    def read_receipt(self) -> dict[str, str]:
        if not self._submitted or not self._capture.get("note_id"):
            raise PublicationInputError("小红书未取得可信笔记发布回执，请核验原稿件")
        return {"platform_work_id": str(self._capture["note_id"])}


__all__ = ["XhsPublishPage"]
