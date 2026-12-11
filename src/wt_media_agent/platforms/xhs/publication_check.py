"""Verify published Xiaohongshu notes through creator API (DIRECT_API -> headless BROWSER_API)."""

from __future__ import annotations

from datetime import datetime, timezone

from wt_media_agent.drivers.browser.session import BrowserSession
from wt_media_agent.platforms.core.api_client import BrowserPageTransport
from wt_media_agent.platforms.core.errors import ProfileHttpError
from wt_media_agent.platforms.publication_check import (
    PublicationCheckControl,
    PublicationCheckError,
    PublicationReference,
    PublicWorkObservation,
)
from wt_media_agent.platforms.xhs.api import XhsApi
from wt_media_agent.platforms.xhs.rules import XHS_CREATOR_ORIGIN, XhsApiError, is_note_id, note_url
from wt_media_agent.runtime.constants import PlatformId
from wt_media_agent.services.browser.account_cookie import scoped


class XhsPublicationChecker:
    def __init__(self, *, api_factory=XhsApi.from_environment, browser_session_factory=BrowserSession) -> None:
        self.api_factory = api_factory
        self.browser_session_factory = browser_session_factory

    @staticmethod
    def _blocked(reason: str, basis: str) -> PublicWorkObservation:
        return PublicWorkObservation("uncertain", reason, basis, lookup_result="blocked")

    def _observe(self, reference: PublicationReference, notes: list[dict]) -> PublicWorkObservation:
        match = next((n for n in notes if str(n.get("id") or n.get("note_id") or "") == reference.submission_id), None)
        if match is None:
            return PublicWorkObservation(
                "uncertain",
                "原账号暂未找到指定小红书笔记",
                "小红书创作者已发布列表中未找到该笔记 ID",
                lookup_result="not_found",
            )
        target = note_url(reference.submission_id)
        status = str(match.get("status") or match.get("audit_status") or "published").lower()
        if status in {"auditing", "reviewing", "pending"}:
            return PublicWorkObservation(
                "reviewing",
                "小红书笔记审核中",
                f"笔记 ID {reference.submission_id} 状态为 {status}",
                reference.submission_id,
                target,
                lookup_result="found",
            )
        ts = match.get("time") or match.get("create_time")
        published_at = (
            datetime.fromtimestamp(ts // 1000 if ts > 10_000_000_000 else ts, tz=timezone.utc)
            if type(ts) is int and ts > 0
            else datetime.now(timezone.utc)
        )
        return PublicWorkObservation(
            "published",
            "小红书已确认原稿公开",
            f"原账号创作者列表已确认笔记 ID {reference.submission_id}",
            reference.submission_id,
            target,
            reference.submission_id,
            target,
            published_at,
            lookup_result="found",
        )

    def check(self, reference: PublicationReference, control: PublicationCheckControl) -> PublicWorkObservation:
        if not control.current():
            raise PublicationCheckError("publication check authorization changed")
        if not is_note_id(reference.submission_id):
            raise PublicationCheckError("original Xiaohongshu note ID is invalid")
        # 1. DIRECT_API first
        snapshot = control.load_session() if control.load_session is not None else None
        if snapshot is not None:
            env = dict(control.read_environment(), cookie=snapshot.cookies)
            try:
                with self.api_factory(env) as api:
                    identity = api.read_identity()
                    if identity.get("login_status") == "normal" and identity.get("platform_account_id") == reference.platform_uid:
                        control.confirm_session(snapshot)
                        return self._observe(reference, api.read_notes(page=0))
                    if identity.get("login_status") in {"not_logged_in", "expired"}:
                        control.discard_session(snapshot)
            except (ProfileHttpError, XhsApiError):
                pass
        if not control.browser_fallback_allowed:
            return self._blocked("小红书笔记详情暂无法读取", "本机接口未取得有效结果且不允许浏览器兜底")
        # 2. Headless BROWSER_API fallback
        with control.browser() as endpoint, self.browser_session_factory(endpoint) as session:
            page = session.page
            try:
                api = XhsApi(BrowserPageTransport(page, default_headers={"Referer": XHS_CREATOR_ORIGIN + "/"}))
                identity = api.read_identity()
                if identity.get("login_status") != "normal" or identity.get("platform_account_id") != reference.platform_uid:
                    return self._blocked("小红书原账号登录状态或身份不匹配", "浏览器接口未确认原发布账号")
                if control.load_session is not None:
                    cookies = scoped(page.context.cookies(), PlatformId.XHS)
                    if cookies:
                        control.save_session(cookies)
                return self._observe(reference, api.read_notes(page=0))
            except XhsApiError as exc:
                return self._blocked("小红书原账号窗口未能完成核验", str(exc))
            finally:
                page.close()


__all__ = ["XhsPublicationChecker"]
