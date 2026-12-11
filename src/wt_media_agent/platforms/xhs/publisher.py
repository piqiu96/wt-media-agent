"""Xiaohongshu publisher orchestrator (all DOM operations live exclusively in dom/publish_page.py)."""

from __future__ import annotations

from wt_media_agent.drivers.browser.session import BrowserSession
from wt_media_agent.platforms.publish import (
    PublicationAccountActionRequired,
    PublicationInputError,
    PublishControl,
    PublishPayload,
    PublishReceipt,
)
from wt_media_agent.platforms.xhs.dom.publish_page import XhsPublishPage
from wt_media_agent.platforms.xhs.identity import read_xhs_identity
from wt_media_agent.runtime.constants import PublishMethod


class XhsPublisher:
    def __init__(
        self,
        endpoint: str,
        *,
        browser_session_factory=BrowserSession.for_publication,
        identity_reader=None,
        browser_factory=XhsPublishPage,
    ) -> None:
        self.endpoint = endpoint
        self.browser_session_factory = browser_session_factory
        self.identity_reader = identity_reader
        self.browser_factory = browser_factory
        self._started = False

    def _read_identity(self, page=None):
        if self.identity_reader is not None:
            return self.identity_reader(self.endpoint)
        return read_xhs_identity(self.endpoint, browser_context=page.context if page else None)

    def publish(
        self, payload: PublishPayload, control: PublishControl, *, method: PublishMethod = PublishMethod.BROWSER
    ) -> PublishReceipt | None:
        if method != PublishMethod.BROWSER or self._started:
            raise PublicationInputError("Xiaohongshu publication method unavailable or instance already used")
        self._started = True
        control.check_stopped()
        observed = self._read_identity()
        if observed.get("login_status") in {"not_logged_in", "expired"}:
            raise PublicationAccountActionRequired()
        if observed.get("login_status") != "normal" or observed.get("platform_account_id") != payload.platform_uid:
            raise PublicationInputError("小红书当前登录身份与原任务不一致或登录已失效")
        control.on_prepared()
        control.check_stopped()
        page_driver = self.browser_factory()
        with self.browser_session_factory(self.endpoint) as session:
            page_driver.protect_scene(session.page)
            page_driver.fill_form(session.page, payload, stopped=control.stopped)
            control.check_stopped()
            control.before_submit()
            control.check_stopped()
            if not control.auto_submit:
                session.retain_page()
                if control.on_manual_ready is not None:
                    control.on_manual_ready()
                session.page.bring_to_front()
                return None
            page_driver.submit()
            return page_driver.read_receipt()


__all__ = ["XhsPublisher"]
