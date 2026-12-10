"""Execution modes, auth requirements, and generic API-first fallback runner."""

from __future__ import annotations

from enum import StrEnum
from typing import Callable, TypeVar

T = TypeVar("T")


class ExecutionMode(StrEnum):
    """Standard four-tier execution modes (ADR-0001)."""

    DIRECT_API = "direct_api"
    BROWSER_API = "browser_api"
    BROWSER_UI = "browser_ui"
    ISOLATED_BROWSER_HEADED = "isolated_browser_headed"


class AuthRequirement(StrEnum):
    """Authentication classification governing cookie sourcing and proxy routing."""

    ANONYMOUS = "anonymous"
    ACCOUNT_READ = "account_read"
    ACCOUNT_WRITE = "account_write"


def run_api_first(
    *,
    try_api: Callable[[], T],
    try_browser_api: Callable[[], T],
    fallback_on: tuple[type[BaseException], ...],
    allow_browser_fallback: bool = True,
    on_fallback: Callable[[BaseException], None] | None = None,
) -> tuple[T, ExecutionMode]:
    """Run DIRECT_API first and fall back to headless BROWSER_API only on allowed errors."""
    try:
        return try_api(), ExecutionMode.DIRECT_API
    except fallback_on as error:
        if not allow_browser_fallback:
            raise
        if on_fallback is not None:
            on_fallback(error)
        return try_browser_api(), ExecutionMode.BROWSER_API
