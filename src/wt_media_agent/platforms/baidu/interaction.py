"""Baidu work interaction entrypoint (DOM actions live in dom/interaction_page.py)."""

from __future__ import annotations

from wt_media_agent.platforms.baidu.dom.interaction_page import BaiduInteractionAdapter
from wt_media_agent.platforms.core.errors import InteractionBrowserError

__all__ = ["BaiduInteractionAdapter", "InteractionBrowserError"]
