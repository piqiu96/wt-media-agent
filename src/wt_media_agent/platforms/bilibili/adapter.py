"""Bilibili platform registration entry for PlatformRegistry."""

from __future__ import annotations

from wt_media_agent.platforms.bilibili.api import BilibiliApi
from wt_media_agent.platforms.bilibili.identity import read_bilibili_identity
from wt_media_agent.platforms.bilibili.interaction import BilibiliApiInteractionDriver, BilibiliInteractionAdapter
from wt_media_agent.platforms.bilibili.manifest import BILIBILI_MANIFEST
from wt_media_agent.platforms.bilibili.metrics import BilibiliMetricsCollector
from wt_media_agent.platforms.bilibili.publication_check import BilibiliPublicationChecker
from wt_media_agent.platforms.bilibili.publisher import BilibiliPublisher
from wt_media_agent.platforms.core.registry import PlatformEntry

BILIBILI_ENTRY = PlatformEntry(
    manifest=BILIBILI_MANIFEST,
    publisher_factory=BilibiliPublisher,
    checker_factory=BilibiliPublicationChecker,
    interaction_factory=BilibiliInteractionAdapter,
    api_interaction_factory=BilibiliApiInteractionDriver,
    metrics_factory=BilibiliMetricsCollector,
    api_client_factory=BilibiliApi,
    identity_reader=read_bilibili_identity,
)

__all__ = ["BILIBILI_ENTRY"]
