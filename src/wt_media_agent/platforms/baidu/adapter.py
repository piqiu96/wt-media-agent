"""Baidu platform registration entry for PlatformRegistry."""

from __future__ import annotations

from wt_media_agent.platforms.baidu.api import BaiduApi
from wt_media_agent.platforms.baidu.identity import read_baidu_identity
from wt_media_agent.platforms.baidu.interaction import BaiduApiInteractionDriver, BaiduInteractionAdapter
from wt_media_agent.platforms.baidu.manifest import BAIDU_MANIFEST
from wt_media_agent.platforms.baidu.metrics import BaiduMetricsCollector
from wt_media_agent.platforms.baidu.publication_check import BaiduPublicationChecker
from wt_media_agent.platforms.baidu.publisher import BaiduPublisher
from wt_media_agent.platforms.core.registry import PlatformEntry

BAIDU_ENTRY = PlatformEntry(
    manifest=BAIDU_MANIFEST,
    publisher_factory=BaiduPublisher,
    checker_factory=BaiduPublicationChecker,
    interaction_factory=BaiduInteractionAdapter,
    api_interaction_factory=BaiduApiInteractionDriver,
    metrics_factory=BaiduMetricsCollector,
    api_client_factory=BaiduApi,
    identity_reader=read_baidu_identity,
)

__all__ = ["BAIDU_ENTRY"]
