"""Baidu publisher orchestrator (DOM operations live exclusively in dom/publish_page.py)."""
from __future__ import annotations

from wt_media_agent.drivers.browser.session import BrowserSession
from wt_media_agent.platforms.baidu.dom.publish_page import (
    BrowserPublisher,
    PlatformFormError,
    accepted_receipt,
    image_upload_file,
    publication_description,
    validate_schedule_window,
)
from wt_media_agent.platforms.baidu.identity import (
    fetch_baidu_identity_via_cdp,
    read_baidu_creator_identity_in_page,
    read_baidu_identity,
    verify_baidu_owner,
)
from wt_media_agent.platforms.publish import (
    PublicationAccountActionRequired,
    PublicationInputError,
    PublishControl,
    PublishPayload,
    PublishReceipt,
)
from wt_media_agent.runtime.constants import PublishMethod


class BaiduPublisher:
    """One publication, with an explicit implementation and mandatory controls.

    Browser details and Cloud task authority stay behind separate boundaries.
    A used instance is not a restart/retry capability.
    """

    def __init__(self, endpoint, *, browser_session_factory=BrowserSession.for_publication,
                 identity_reader=None, browser_factory=None):
        self.endpoint = endpoint
        self.browser_session_factory = browser_session_factory
        self.identity_reader = identity_reader
        self.browser_factory = browser_factory or BrowserPublisher
        self._started = False

    def _read_identity(self, page=None):
        if self.identity_reader is not None:
            return self.identity_reader(self.endpoint)
        if page is None:
            return read_baidu_identity(self.endpoint)
        return read_baidu_identity(self.endpoint, browser_context=page.context)

    def _owner_matches(self, observed, expected_uid, *, page=None) -> bool:
        creator_fetcher = None
        if self.identity_reader is None:
            if page is not None:
                creator_fetcher = lambda: read_baidu_creator_identity_in_page(page)
            elif self.endpoint:
                creator_fetcher = lambda: fetch_baidu_identity_via_cdp(self.endpoint, creator_first=True)
        return verify_baidu_owner(observed, expected_uid, creator_fetcher=creator_fetcher)

    def _verify_identity(self, expected_uid, *, page=None):
        observed = self._read_identity(page)
        if observed.get('login_status') in ('not_logged_in', 'expired'):
            raise PublicationAccountActionRequired()
        if not self._owner_matches(observed, expected_uid, page=page):
            raise PublicationInputError('live platform UID differs or login unavailable')

    def publish(self, payload: PublishPayload, control: PublishControl, *,
                method: PublishMethod = PublishMethod.BROWSER) -> PublishReceipt | None:
        if method != PublishMethod.BROWSER:
            raise PublicationInputError('publication implementation is not supported')
        if self._started:
            raise PublicationInputError('publication instance cannot be replayed')
        if not isinstance(payload.platform_uid, str) or not payload.platform_uid:
            raise PublicationInputError('expected platform UID is required')
        self._started = True
        control.check_stopped()
        implementation = self.browser_factory()
        observed = self._read_identity()
        initially_ready = observed.get('login_status') == 'normal'
        if initially_ready:
            if not self._owner_matches(observed, payload.platform_uid):
                raise PublicationInputError('live platform UID differs')
            control.on_prepared()
            control.check_stopped()
        elif control.wait_for_human is None:
            if observed.get('login_status') in ('not_logged_in', 'expired'):
                raise PublicationAccountActionRequired()
            raise PublicationInputError('未能核对百家号账号登录状态')
        def human(show):
            if control.wait_for_human is None:
                raise PublicationInputError('human continuation is unavailable')
            control.wait_for_human(show)
            control.check_stopped()
            self._verify_identity(payload.platform_uid, page=session.page)
        with self.browser_session_factory(self.endpoint) as session:
            implementation.protect_scene(session.page)
            while observed.get('login_status') != 'normal':
                if control.wait_for_human is None:
                    raise PublicationInputError('platform login requires human verification')
                control.check_stopped()
                session.page.goto('https://baijiahao.baidu.com/builder/rc/home',wait_until='domcontentloaded')
                control.wait_for_human(session.page.bring_to_front)
                control.check_stopped()
                observed = self._read_identity(session.page)
            if not self._owner_matches(observed, payload.platform_uid, page=session.page):
                raise PublicationInputError('live platform UID differs')
            if not initially_ready:
                control.on_prepared()
                control.check_stopped()
            incomplete = implementation.fill_form(session.page, payload, stopped=control.stopped,
                                                  replace_matching_draft=control.replace_matching_draft,
                                                  wait_for_human=human if control.wait_for_human is not None else None,
                                                  on_activity=control.on_activity, manual=not control.auto_submit)
            control.check_stopped()
            self._verify_identity(payload.platform_uid, page=session.page)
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
