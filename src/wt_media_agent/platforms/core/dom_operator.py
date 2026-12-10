"""Shared DOM operator and PageObject base isolating volatile UI selectors."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from typing import Callable

from wt_media_agent.platforms.core.errors import DomSelectorBroken


@dataclass(frozen=True)
class SelectorSpec:
    """Named selector with ordered fallback candidates for a single UI control."""

    name: str
    candidates: tuple[str, ...]
    description: str = ""


class DomOperator:
    """Common Playwright DOM helper used exclusively inside platforms/<platform>/dom/."""

    def __init__(self, page, *, platform: str, page_name: str, diagnostic_path: Path | None = None) -> None:
        self.page = page
        self.platform = platform
        self.page_name = page_name
        self.diagnostic_path = diagnostic_path

    def locate_unique(self, spec: SelectorSpec, *, visible: bool = False):
        """Resolve the first candidate matching exactly one element; raise DomSelectorBroken otherwise."""
        last_count = 0
        for candidate in spec.candidates:
            locator = self.page.locator(candidate)
            count = locator.count()
            last_count = count
            if count == 1 and (not visible or locator.is_visible()):
                return locator
        raise DomSelectorBroken(self.platform, self.page_name, spec.name, matched_count=last_count)

    def locate_any(self, spec: SelectorSpec):
        """Return the first candidate with count >= 1, or the primary locator if none match yet."""
        for candidate in spec.candidates:
            locator = self.page.locator(candidate)
            if locator.count() > 0:
                return locator
        return self.page.locator(spec.candidates[0])

    @staticmethod
    def is_hit_target_ready(locator, *, timeout_ms: int = 1000) -> bool:
        return bool(
            locator.evaluate(
                """e => {
                    const r = e.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0 || r.left < 0 || r.top < 0
                        || r.right > innerWidth || r.bottom > innerHeight) return false;
                    const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
                    return hit === e || e.contains(hit);
                }""",
                timeout=timeout_ms,
            )
        )

    def capture_failure_screenshot(self, filename: str | None = None) -> Path | None:
        """Write a local owner-private diagnostic screenshot without raising."""
        if self.diagnostic_path is None or self.page is None:
            return None
        try:
            data = self.page.screenshot(timeout=5000)
            destination = self.diagnostic_path.with_name(filename) if filename else self.diagnostic_path
            descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(data)
            return destination
        except Exception:
            return None

    def wait_until(self, condition: Callable[[], object], *, timeout_s: float = 15.0, interval_ms: int = 100):
        import time

        deadline = time.monotonic() + timeout_s
        while True:
            value = condition()
            if value:
                return value
            if time.monotonic() >= deadline:
                raise TimeoutError(f"{self.platform}.{self.page_name} condition timed out")
            self.page.wait_for_timeout(interval_ms)
