"""Unified platform error hierarchy and risk-control signals."""

from __future__ import annotations

from enum import StrEnum


class RiskSignal(StrEnum):
    AUTH_EXPIRED = "auth_expired"
    NOT_LOGGED_IN = "not_logged_in"
    RATE_LIMITED = "rate_limited"
    CAPTCHA_REQUIRED = "captcha_required"
    RISK_BLOCKED = "risk_blocked"
    SIGNATURE_REJECTED = "signature_rejected"
    ENVIRONMENT_ERROR = "environment_error"


class ProfileHttpError(RuntimeError):
    """Raised when a Profile-scoped direct HTTP request or proxy configuration fails."""


class PlatformError(RuntimeError):
    """Base error for platform execution failures."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "platform_error",
        signal: RiskSignal | None = None,
        retryable: bool = True,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.signal = signal
        self.retryable = retryable


class PlatformApiError(PlatformError):
    """Raised when a platform HTTP/API call returns an unusable response."""


class PlatformRateLimitedError(PlatformApiError):
    """Raised on HTTP 412/429 or platform-level rate limiting."""

    def __init__(self, message: str = "platform request rate limited") -> None:
        super().__init__(message, code="rate_limited", signal=RiskSignal.RATE_LIMITED, retryable=True)


class PlatformAuthError(PlatformApiError):
    """Raised when platform credentials/cookies are expired or missing."""

    def __init__(self, message: str = "platform authentication expired", *, not_logged_in: bool = False) -> None:
        signal = RiskSignal.NOT_LOGGED_IN if not_logged_in else RiskSignal.AUTH_EXPIRED
        super().__init__(message, code=signal.value, signal=signal, retryable=False)


class MetricsError(ValueError):
    """Structured error code returned to Cloud work metrics leases."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class InteractionBrowserError(RuntimeError):
    """Structured error for platform interaction scenes."""

    def __init__(self, code: str, message: str, *, auth_refreshable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.result_uncertain = code == "result_uncertain"
        self.auth_refreshable = auth_refreshable


class DomSelectorBroken(PlatformError):
    """Structured error pointing directly to a broken selector in platforms/<platform>/dom/selectors.py."""

    def __init__(
        self,
        platform: str,
        page: str,
        selector_name: str,
        matched_count: int = 0,
        message: str = "",
    ) -> None:
        detail = message or f"{platform}.{page}.{selector_name} matched {matched_count} elements"
        super().__init__(detail, code="dom_selector_broken", retryable=False)
        self.platform = platform
        self.page = page
        self.selector_name = selector_name
        self.matched_count = matched_count
