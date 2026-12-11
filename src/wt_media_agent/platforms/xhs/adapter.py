"""Xiaohongshu platform registration entry for PlatformRegistry."""

from __future__ import annotations

from wt_media_agent.platforms.core.registry import PlatformEntry
from wt_media_agent.platforms.xhs.api import XhsApi
from wt_media_agent.platforms.xhs.identity import read_xhs_identity
from wt_media_agent.platforms.xhs.interaction import XhsApiInteractionDriver, XhsInteractionAdapter
from wt_media_agent.platforms.xhs.manifest import XHS_MANIFEST
from wt_media_agent.platforms.xhs.metrics import XhsMetricsCollector
from wt_media_agent.platforms.xhs.publication_check import XhsPublicationChecker
from wt_media_agent.platforms.xhs.publisher import XhsPublisher

XHS_ENTRY = PlatformEntry(
    manifest=XHS_MANIFEST,
    publisher_factory=XhsPublisher,
    checker_factory=XhsPublicationChecker,
    interaction_factory=XhsInteractionAdapter,
    api_interaction_factory=XhsApiInteractionDriver,
    metrics_factory=XhsMetricsCollector,
    api_client_factory=XhsApi,
    identity_reader=read_xhs_identity,
)

__all__ = ["XHS_ENTRY"]
