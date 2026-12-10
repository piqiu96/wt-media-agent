"""Read the exact original Baidu submission and its official publication status."""
from datetime import datetime, timedelta, timezone
import logging

from wt_media_agent.platforms.baidu.api import (
    BaiduPublicationClient,
    read_submission,
    read_work_url,
)
from wt_media_agent.platforms.baidu.rules import (
    BaiduPublicationApiError,
    BaiduPublicationRateLimited,
    CREATOR_REFERER,
    is_exact_target_url,
    is_submission_id,
    observed_target,
)
from wt_media_agent.platforms.baidu.identity import (
    read_baidu_creator_identity_in_page,
    read_baidu_identity,
    verify_baidu_owner,
)
from wt_media_agent.platforms.publication_check import (
    PublicationCheckControl, PublicationCheckError, PublicationReference, PublicWorkObservation,
)
from wt_media_agent.services.browser.account_cookie import scoped
from wt_media_agent.platforms.core.errors import ProfileHttpError
from wt_media_agent.drivers.browser.session import BrowserSession


logger = logging.getLogger(__name__)
BAIDU_TIMEZONE = timezone(timedelta(hours=8))


class _BrowserReadRequired(RuntimeError):
    pass


def _browser_fetch(page, url):
    from playwright.sync_api import Error as PlaywrightError

    try:
        response = page.request.get(url, headers={'Referer': CREATOR_REFERER},
                                    max_redirects=0, timeout=15000)
        try:
            value = response.json() if response.status == 200 else None
        except ValueError:
            value = None
        return {'status': response.status, 'json': value, 'location': response.headers.get('location')}
    except PlaywrightError:
        raise BaiduPublicationApiError('browser request unavailable') from None


class BaiduPublicationChecker:
    def __init__(self, *, client_factory=BaiduPublicationClient, browser_session_factory=BrowserSession, identity_reader=None):
        self.client_factory = client_factory
        self.browser_session_factory = browser_session_factory
        self.identity_reader = identity_reader

    def check(self, reference: PublicationReference, control: PublicationCheckControl) -> PublicWorkObservation:
        self._require_current(control.current)
        if not is_submission_id(reference.submission_id):
            raise PublicationCheckError('original submission identity is missing')
        try:
            return self._read_api(reference, control)
        except _BrowserReadRequired as error:
            reason = str(error)
            control.log(reason, 'WARN')
        except ProfileHttpError:
            reason = 'environment'
            if control.load_session is not None:
                control.log('本机接口网络或环境异常', 'ERROR')
                return self._unavailable('本机接口网络或环境异常')
        except BaiduPublicationRateLimited:
            control.log('百度接口限流，稍后可重新核验', 'WARN')
            return self._unavailable('百度接口限流，稍后可重新核验')
        except BaiduPublicationApiError:
            reason = 'detail_or_redirect'
            if control.load_session is not None:
                control.log('指定投稿详情读取失败', 'ERROR')
                return self._unavailable('指定投稿详情读取失败')
        logger.info('baidu_publication_check api_fallback_reason=%s browser_allowed=%s', reason,
                    control.browser_fallback_allowed)
        if not control.browser_fallback_allowed:
            return self._unavailable('本机接口未能完成原稿查询，本任务已尝试浏览器兜底')
        self._require_current(control.current)
        with control.browser() as endpoint:
            try:
                observation = self._read_browser(reference, current=control.current, endpoint=endpoint, control=control)
            except (BaiduPublicationApiError, _BrowserReadRequired):
                observation = self._unavailable('原账号浏览器未能读取有效稿件详情或取得对应作品链接')
        return observation

    @staticmethod
    def _require_current(current):
        if not current():
            raise PublicationCheckError('publication check identity changed')

    @staticmethod
    def _unavailable(basis):
        return PublicWorkObservation('uncertain', '平台发布结果暂无法读取，请人工检验', basis,
                                     lookup_result='blocked')

    def _verify_owner(self, reference, identity, *, creator_fetcher=None):
        if identity.get('login_status') != 'normal':
            raise _BrowserReadRequired('identity')
        if not verify_baidu_owner(identity, reference.platform_uid, creator_fetcher=creator_fetcher):
            return self._unavailable('当前登录账号与原投稿账号不一致')
        return None

    def _read_api(self, reference, control):
        snapshot = None
        if control.load_session is not None:
            snapshot = control.load_session()
            if snapshot is None:
                raise _BrowserReadRequired('本机缺少有效的百度登录态')
        environment = control.read_environment()
        if snapshot is not None:
            environment = dict(environment, cookie=snapshot.cookies)
        client = self.client_factory(environment)
        try:
            self._require_current(control.current)
            identity = client.read_identity()
            creator_fetcher = getattr(client, 'read_creator_identity', None)
            if snapshot is not None:
                status = identity.get('login_status')
                if status in ('not_logged_in', 'expired') or (
                    status == 'normal' and not verify_baidu_owner(identity, reference.platform_uid, creator_fetcher=creator_fetcher)
                ):
                    control.discard_session(snapshot)
                    raise _BrowserReadRequired('本机登录态失效或账号不匹配')
                if status != 'normal':
                    basis = '百度接口限流，稍后可重新核验' if status == 'rate_limited' else '本机账号接口异常，暂无法确认原账号'
                    control.log(basis, 'WARN')
                    return self._unavailable(basis)
                control.confirm_session(snapshot)
                control.log('本机登录态校验通过，查询指定投稿')
            blocked = self._verify_owner(reference, identity, creator_fetcher=creator_fetcher)
            if blocked:
                return blocked
            return self._observe(reference, client.read_submission, client.read_work_url, control.current, control.log)
        finally:
            client.close()

    def _read_browser(self, reference, *, current, endpoint, control):
        with self.browser_session_factory(endpoint) as session:
            page = session.page
            try:
                self._require_current(current)
                identity = (self.identity_reader(endpoint) if self.identity_reader else
                            read_baidu_identity(endpoint, browser_context=page.context))
                creator_fetcher = (
                    None if self.identity_reader else (lambda: read_baidu_creator_identity_in_page(page))
                )
                blocked = self._verify_owner(reference, identity, creator_fetcher=creator_fetcher)
                if blocked:
                    return blocked
                if control.load_session is not None:
                    try:
                        cookies = scoped(page.context.cookies(), 'baidu')
                        if cookies and current():
                            control.save_session(cookies)
                    except Exception as error:
                        control.log(f'本机登录态刷新失败：{type(error).__name__}', 'WARN')
                def fetch(url):
                    return _browser_fetch(page, url)
                return self._observe(reference, lambda submission_id: read_submission(fetch, submission_id),
                                     lambda target, work_id: read_work_url(fetch, target, work_id), current, control.log)
            finally:
                page.close()

    def _observe(self, reference, read_detail, resolve_work_url, current, log=lambda *_: None):
        self._require_current(current)
        row = read_detail(reference.submission_id)
        self._require_current(current)
        target = observed_target(reference.submission_id, row.get('url'))
        if reference.target_url:
            if (not is_exact_target_url(reference.submission_id, reference.target_url)
                    or (target and target != reference.target_url)):
                raise PublicationCheckError('original target changed')
            target = target or reference.target_url
        status, published = row.get('status'), row.get('is_published')
        shown_status = status if isinstance(status, str) and status.isascii() and status.isidentifier() else '缺失或不符合格式'
        shown_published = published if type(published) is int else '缺失'
        log(f'百度单稿详情 article_id={reference.submission_id}，status={shown_status}，is_published={shown_published}')
        if (not isinstance(status, str) or not status or type(published) is not int or published not in (0, 1)
                or (status == 'publish' and published != 1)
                or (published == 1 and status not in ('publish', 'analyze', 'audit', 'pre_publish'))):
            raise BaiduPublicationApiError('submission publication status is incomplete or inconsistent')
        if status == 'pre_publish':
            return PublicWorkObservation('reviewing', '平台已排定发布时间，原稿待公开',
                '原账号和投稿 ID 匹配，百度稿件详情显示预约待公开',
                reference.submission_id, target, lookup_result='found')
        if status != 'publish':
            return PublicWorkObservation('reviewing', '平台尚未确认原稿已发布',
                '原账号和投稿 ID 匹配，百度稿件详情尚未确认发布',
                reference.submission_id, target, lookup_result='found')

        work_id = row.get('nid')
        if not target or not is_submission_id(work_id):
            raise BaiduPublicationApiError('published submission has no original link or work ID')
        try:
            published_at = datetime.strptime(row.get('publish_at'), '%Y-%m-%d %H:%M:%S').replace(tzinfo=BAIDU_TIMEZONE)
        except (TypeError, ValueError):
            raise BaiduPublicationApiError('published submission has no valid publish_at') from None
        if published_at > datetime.now(timezone.utc):
            raise BaiduPublicationApiError('published submission time is in the future')
        log(f'百度单稿详情 nid={work_id}，publish_at={published_at.isoformat()}')
        work_url = resolve_work_url(target, work_id)
        self._require_current(current)
        return PublicWorkObservation('published', '百度已确认原稿发布',
            '原账号和投稿 ID 匹配，稿件详情确认已发布及发布时间，原稿跳转指向详情中的公开作品 ID',
            reference.submission_id, target, work_id, work_url, published_at, lookup_result='found')
