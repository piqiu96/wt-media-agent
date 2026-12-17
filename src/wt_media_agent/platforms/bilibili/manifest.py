"""Bilibili platform capability manifest."""

from __future__ import annotations

from wt_media_agent.platforms.core.contracts import PlatformManifest
from wt_media_agent.platforms.core.execution import ExecutionMode
from wt_media_agent.platforms.core.interaction_base import COMMENT_ACTIONS
from wt_media_agent.runtime.constants import PLATFORM_COOKIE_DOMAINS, PlatformId

BILIBILI_MANIFEST = PlatformManifest(
    platform_id=PlatformId.BILIBILI,
    cookie_domains=PLATFORM_COOKIE_DOMAINS[PlatformId.BILIBILI],
    login_url="https://www.bilibili.com/",
    supported_actions=frozenset(COMMENT_ACTIONS | {"like"}),
    default_modes={
        "identity": (ExecutionMode.DIRECT_API, ExecutionMode.BROWSER_API),
        "publication_check": (ExecutionMode.DIRECT_API, ExecutionMode.BROWSER_API),
        "metrics": (ExecutionMode.DIRECT_API,),
        "comment_sync": (ExecutionMode.DIRECT_API, ExecutionMode.BROWSER_API),
        "interaction": (ExecutionMode.DIRECT_API, ExecutionMode.BROWSER_API),
        "publish": (ExecutionMode.DIRECT_API, ExecutionMode.BROWSER_UI),
    },
)
