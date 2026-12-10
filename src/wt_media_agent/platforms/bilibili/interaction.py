"""Bilibili work interaction entrypoint (DOM actions live in dom/interaction_page.py)."""

from __future__ import annotations

from wt_media_agent.platforms.bilibili.dom.interaction_page import BilibiliInteractionAdapter
from wt_media_agent.platforms.core.errors import InteractionBrowserError

__all__ = ["BilibiliInteractionAdapter", "InteractionBrowserError"]
