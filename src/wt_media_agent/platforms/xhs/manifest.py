"""Xiaohongshu (RED) platform manifest and capability routing defaults."""

from __future__ import annotations

from wt_media_agent.platforms.core.contracts import PlatformManifest
from wt_media_agent.platforms.core.execution import ExecutionMode
from wt_media_agent.runtime.constants import PLATFORM_COOKIE_DOMAINS, PlatformId

XHS_MANIFEST = PlatformManifest(
    platform_id=PlatformId.XHS,
    cookie_domains=PLATFORM_COOKIE_DOMAINS[PlatformId.XHS],
    login_url="https://creator.xiaohongshu.com/",
    supported_actions=frozenset({"first_comment", "supplement_comment", "reply", "delete"}),
    default_modes={
        "identity": (ExecutionMode.DIRECT_API, ExecutionMode.BROWSER_API),
        "publication_check": (ExecutionMode.DIRECT_API, ExecutionMode.BROWSER_API),
        "metrics": (ExecutionMode.DIRECT_API, ExecutionMode.BROWSER_API),
        "comments": (ExecutionMode.DIRECT_API, ExecutionMode.BROWSER_API),
        "interaction": (ExecutionMode.BROWSER_API, ExecutionMode.BROWSER_UI),
        "publish": (ExecutionMode.BROWSER_UI,),
    },
)

__all__ = ["XHS_MANIFEST"]
