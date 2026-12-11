"""Unified platform capability protocols and capability registry."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Protocol

from wt_media_agent.platforms.core.execution import ExecutionMode
from wt_media_agent.platforms.publish import PublishControl, PublishPayload, PublishReceipt, Publisher
from wt_media_agent.platforms.publication_check import (
    PublicationCheckControl,
    PublicationChecker,
    PublicationReference,
    PublicWorkObservation,
)


class IdentityProvider(Protocol):
    def read_identity(self, environment: Mapping[str, Any] | None = None, *, endpoint: str | None = None, browser_context: Any = None) -> dict[str, Any]: ...


class MetricsCollector(Protocol):
    def __call__(self, claim: Mapping[str, Any], *, current: Callable[[], bool], deadline: float) -> dict[str, int]: ...


class InteractionProvider(Protocol):
    def open_work(self, page: Any, *, work_url: str, platform_work_id: str, platform_account_uid: str) -> None: ...
    def read_comments(self, page: Any) -> dict[str, Any]: ...
    def execute_action(
        self,
        page: Any,
        *,
        action: str,
        content: str | None = None,
        target_comment_id: str | None = None,
        original_account: bool = False,
    ) -> dict[str, Any]: ...


@dataclass(frozen=True)
class PlatformManifest:
    """Single source of truth for a platform's domains, URLs, and supported capability modes."""

    platform_id: str
    cookie_domains: tuple[str, ...]
    login_url: str
    supported_actions: frozenset[str] = frozenset()
    default_modes: Mapping[str, tuple[ExecutionMode, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class PlatformEntry:
    manifest: PlatformManifest
    publisher_factory: Callable[..., Any] | None = None
    checker_factory: Callable[[], PublicationChecker] | None = None
    interaction_factory: Callable[[], InteractionProvider] | None = None
    api_interaction_factory: Callable[[], Any] | None = None
    metrics_factory: Callable[..., MetricsCollector] | None = None
    api_client_factory: Callable[..., Any] | None = None
    identity_reader: Callable[..., dict[str, Any]] | None = None


class PlatformRegistry:
    """Central registry eliminating scattered platform dictionaries across the Agent."""

    def __init__(self) -> None:
        self._entries: dict[str, PlatformEntry] = {}

    def register(self, entry: PlatformEntry) -> None:
        self._entries[entry.manifest.platform_id] = entry

    def get(self, platform: str) -> PlatformEntry:
        try:
            return self._entries[platform]
        except KeyError:
            raise ValueError(f"unsupported platform: {platform}") from None

    def has(self, platform: str) -> bool:
        return platform in self._entries

    def platform_ids(self) -> tuple[str, ...]:
        return tuple(self._entries.keys())

    def cookie_domains(self, platform: str) -> tuple[str, ...]:
        entry = self._entries.get(platform)
        return entry.manifest.cookie_domains if entry else ()

    def login_url(self, platform: str) -> str:
        return self.get(platform).manifest.login_url

    def publisher_factory(self, platform: str) -> Callable[..., Any]:
        factory = self.get(platform).publisher_factory
        if factory is None:
            raise ValueError("platform publisher is not available")
        return factory

    def checker_factory(self, platform: str) -> Callable[[], PublicationChecker]:
        factory = self.get(platform).checker_factory
        if factory is None:
            raise ValueError("platform public checker is not available")
        return factory

    def interaction_factory(self, platform: str) -> Callable[[], InteractionProvider]:
        factory = self.get(platform).interaction_factory
        if factory is None:
            raise ValueError("platform interaction adapter is not available")
        return factory

    def api_interaction_factory(self, platform: str) -> Callable[[], Any] | None:
        entry = self._entries.get(platform)
        return entry.api_interaction_factory if entry else None

    def metrics_platforms(self) -> list[str]:
        return [pid for pid, entry in self._entries.items() if entry.metrics_factory is not None]


__all__ = [
    "IdentityProvider",
    "InteractionProvider",
    "MetricsCollector",
    "PlatformEntry",
    "PlatformManifest",
    "PlatformRegistry",
    "PublicWorkObservation",
    "PublishControl",
    "PublishPayload",
    "PublishReceipt",
    "PublicationCheckControl",
    "PublicationChecker",
    "PublicationReference",
    "Publisher",
]
