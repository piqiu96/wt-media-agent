"""Bilibili platform capability manifest."""

from __future__ import annotations

from wt_media_agent.platforms.core.contracts import PlatformManifest
from wt_media_agent.platforms.core.execution import ExecutionMode
from wt_media_agent.platforms.core.interaction_base import COMMENT_ACTIONS

BILIBILI_MANIFEST = PlatformManifest(
    platform_id="bilibili",
    cookie_domains=("bilibili.com", "biliapi.net", "biliapi.com"),
    login_url="https://www.bilibili.com/",
    supported_actions=frozenset(COMMENT_ACTIONS | {"like"}),
    default_modes={
        "identity": (ExecutionMode.DIRECT_API, ExecutionMode.BROWSER_API),
        "publication_check": (ExecutionMode.DIRECT_API, ExecutionMode.BROWSER_API),
        "metrics": (ExecutionMode.DIRECT_API,),
        "comment_sync": (ExecutionMode.DIRECT_API, ExecutionMode.BROWSER_API),
        "interaction": (ExecutionMode.DIRECT_API, ExecutionMode.BROWSER_API),
        "publish": (ExecutionMode.BROWSER_UI,),
    },
)
