"""Baidu (Baijiahao) platform capability manifest."""

from __future__ import annotations

from wt_media_agent.platforms.core.contracts import PlatformManifest
from wt_media_agent.platforms.core.execution import ExecutionMode
from wt_media_agent.platforms.core.interaction_base import COMMENT_ACTIONS
from wt_media_agent.runtime.constants import PLATFORM_COOKIE_DOMAINS, PlatformId

BAIDU_MANIFEST = PlatformManifest(
    platform_id=PlatformId.BAIDU,
    cookie_domains=PLATFORM_COOKIE_DOMAINS[PlatformId.BAIDU],
    login_url="https://baijiahao.baidu.com/",
    supported_actions=frozenset(COMMENT_ACTIONS),
    default_modes={
        "identity": (ExecutionMode.DIRECT_API, ExecutionMode.BROWSER_API),
        "publication_check": (ExecutionMode.DIRECT_API, ExecutionMode.BROWSER_API),
        "metrics": (ExecutionMode.DIRECT_API, ExecutionMode.BROWSER_API),
        "comment_sync": (ExecutionMode.DIRECT_API, ExecutionMode.BROWSER_API),
        "interaction": (ExecutionMode.DIRECT_API, ExecutionMode.BROWSER_API, ExecutionMode.BROWSER_UI),
        "publish": (ExecutionMode.BROWSER_UI,),
    },
)
