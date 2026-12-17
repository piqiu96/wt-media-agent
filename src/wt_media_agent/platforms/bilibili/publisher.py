"""Bilibili publisher orchestrator (DOM operations live exclusively in dom/publish_page.py)."""
from __future__ import annotations

from wt_media_agent.drivers.browser.session import BrowserSession
from wt_media_agent.platforms.bilibili.direct_publisher import BilibiliDirectPublisher
from wt_media_agent.platforms.bilibili.dom.publish_page import (
    BrowserPublisher,
    PlatformFormError,
    image_upload_file,
    validate_submit_body,
)
from wt_media_agent.platforms.bilibili.identity import read_bilibili_identity
from wt_media_agent.platforms.bilibili.rules import CREATOR_ORIGIN
from wt_media_agent.platforms.publish import (
    PublicationAccountActionRequired,
    PublicationAccountUidMismatch,
    PublicationInputError,
)
from wt_media_agent.runtime.constants import PublishMethod


class BilibiliPublisher:
    def __init__(self, endpoint, *, browser_session_factory=BrowserSession.for_publication,
                 identity_reader=None, browser_factory=BrowserPublisher,
                 environment=None, direct_publisher_factory=BilibiliDirectPublisher):
        self.endpoint = endpoint
        self.browser_session_factory = browser_session_factory
        self.identity_reader = identity_reader
        self.browser_factory = browser_factory
        self.environment = environment
        self.direct_publisher_factory = direct_publisher_factory
        self._started = False

    def _identity(self, page=None):
        if self.identity_reader:
            return self.identity_reader(self.endpoint)
        return read_bilibili_identity(self.endpoint, browser_context=page.context if page else None)

    def _verify(self, expected, page=None):
        observed = self._identity(page)
        if observed.get('login_status') in ('not_logged_in', 'expired'):
            raise PublicationAccountActionRequired(login_status=observed.get('login_status'))
        if observed.get('login_status') != 'normal':
            raise PublicationInputError('未能核对B站账号登录状态')
        if observed.get('platform_account_id') != expected:
            raise PublicationAccountUidMismatch('B站当前登录账号与任务账号不一致')

    def publish(self, payload, control, *, method=PublishMethod.BROWSER):
        if self._started:
            raise PublicationInputError('publication method unavailable or instance already used')
        if method == PublishMethod.API:
            if self.environment is None:
                raise PublicationInputError('DIRECT_API publication requires Profile environment')
            self._started = True
            return self.direct_publisher_factory(self.environment).publish(payload, control)
        if method != PublishMethod.BROWSER:
            raise PublicationInputError('publication method unavailable or instance already used')
        self._started = True
        control.check_stopped()
        self._verify(payload.platform_uid)
        control.on_prepared()
        control.check_stopped()
        implementation = self.browser_factory()
        with self.browser_session_factory(self.endpoint) as session:
            implementation.protect_scene(session.page)
            incomplete = implementation.fill_form(session.page, payload, stopped=control.stopped,
                replace_matching_draft=control.replace_matching_draft,
                on_tag_skipped=control.on_tag_skipped, on_activity=control.on_activity,
                manual=not control.auto_submit)
            control.check_stopped()
            self._verify(payload.platform_uid, session.page)
            if not control.auto_submit and control.on_field_incomplete is not None:
                for label in incomplete or ():
                    control.on_field_incomplete(label)
            control.check_stopped()
            control.before_submit()
            control.check_stopped()
            if not control.auto_submit:
                session.retain_page()
                def show():
                    if control.on_manual_ready is not None:
                        control.on_manual_ready()
                    session.page.bring_to_front()
                if control.on_manual_receipt is not None:
                    implementation.observe_manual_receipt(session.page, control, show)
                else:
                    show()
                return None
            implementation.submit()
            return implementation.read_receipt()
