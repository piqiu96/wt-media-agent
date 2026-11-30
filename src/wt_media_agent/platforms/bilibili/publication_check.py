"""Verify the exact original submission through Bilibili's creator detail."""
from datetime import datetime, timezone
import re

from wt_media_agent.clients.bilibili.publication import (
    BilibiliPublicationClient, BilibiliPublicationError, CREATOR_ORIGIN,
    read_submission, submission_id, work_url,
)
from wt_media_agent.platforms.bilibili.identity import read_bilibili_identity
from wt_media_agent.platforms.publication_check import PublicationCheckError, PublicWorkObservation
from wt_media_agent.services.browser.account_cookie import scoped
from wt_media_agent.services.browser.http import ProfileHttpError
from wt_media_agent.services.browser.session import BrowserSession


def public_cover_url(value):
    if not isinstance(value, str) or len(value) > 2048:
        return ''
    if value.startswith('//'):
        value = 'https:' + value
    elif value.startswith('http://'):
        value = 'https://' + value[len('http://'):]
    if not re.fullmatch(r'https://i[012]\.hdslb\.com/bfs/archive/[A-Za-z0-9_.-]+', value) or '..' in value:
        return ''
    return value


def _browser_fetch(page, url):
    from playwright.sync_api import Error as PlaywrightError

    try:
        response = page.request.get(url, headers={'Referer': CREATOR_ORIGIN + '/'},
                                    max_redirects=0, timeout=15000)
        return {'status': response.status, 'json': response.json() if response.status == 200 else None}
    except (PlaywrightError, ValueError):
        raise BilibiliPublicationError('浏览器未能读取 B 站单稿详情') from None


class BilibiliPublicationChecker:
    def __init__(self, *, client_factory=BilibiliPublicationClient,
                 browser_session_factory=BrowserSession, identity_reader=None):
        self.client_factory = client_factory
        self.browser_session_factory = browser_session_factory
        self.identity_reader = identity_reader

    @staticmethod
    def _require_current(control):
        if not control.current():
            raise PublicationCheckError('original check authorization changed')

    @staticmethod
    def _blocked(reason, basis, *, retryable=True):
        return PublicWorkObservation('uncertain', reason, basis, lookup_result='blocked', retryable=retryable)

    def _observation(self, reference, row, control):
        target = work_url(reference.submission_id)
        if row is None:
            control.log(f'B 站单稿详情返回稿件不存在，投稿 ID {reference.submission_id}', 'WARN')
            return PublicWorkObservation('uncertain', '原账号暂未找到指定稿件',
                '原账号登录已验证，B 站单稿详情返回未找到该投稿 ID', lookup_result='not_found')
        if submission_id(row.get('mid')) != reference.platform_uid:
            control.log(f'B 站单稿详情的账号 UID 与原投稿账号不同，投稿 ID {reference.submission_id}', 'ERROR')
            return self._blocked('原稿件账号不匹配', '单稿详情中的账号 UID 与任务冻结的账号 UID 不同')
        state, no_public, ptime = row.get('state'), row.get('no_public'), row.get('ptime')
        facts = (f'B 站单稿详情 aid={reference.submission_id}，mid={reference.platform_uid}，'
                 f'state={state if type(state) is int else "缺失"}，'
                 f'no_public={no_public if type(no_public) is int else "缺失"}，'
                 f'ptime={ptime if type(ptime) is int else "缺失"}')
        control.log(facts)
        if type(state) is not int:
            return self._blocked('B 站投稿状态缺失', facts)
        if state != 0:
            description = row.get('state_desc')
            description = description if isinstance(description, str) else ''
            if state in {-2, -14} or row.get('reject_reason') or any(word in description for word in ('退回', '未通过', '锁定', '删除', '不适宜')):
                return self._blocked('原稿件未通过，请到 B 站创作中心核对', facts, retryable=False)
            if state in {-1, -30} or any(word in description for word in ('审核', '转码', '处理中')):
                return PublicWorkObservation('reviewing', '原稿件仍在平台处理中', facts,
                    reference.submission_id, target, lookup_result='found')
            return self._blocked('B 站原稿状态需人工核实', facts)
        if type(no_public) is not int:
            return self._blocked('B 站可见范围字段缺失', facts)
        if no_public != 0 or row.get('is_only_self') or reference.content.get('bilibili', {}).get('visibility') != 'public':
            return self._blocked('B 站原稿未向公众开放', facts, retryable=False)
        if type(ptime) is not int or not 0 < ptime <= int(datetime.now(timezone.utc).timestamp()):
            return self._blocked('B 站公开时间无效或缺失', facts)
        stamp = datetime.fromtimestamp(ptime, tz=timezone.utc)
        return PublicWorkObservation('published', 'B 站已确认原稿开放浏览', facts,
            reference.submission_id, target, reference.submission_id, target, stamp,
            lookup_result='found', platform_cover_url=public_cover_url(row.get('cover')))

    def _read_api(self, reference, control):
        snapshot = control.load_session() if control.load_session is not None else None
        environment = control.read_environment()
        if snapshot is not None:
            environment = dict(environment, cookie=snapshot.cookies)
        client = self.client_factory(environment)
        try:
            self._require_current(control)
            identity = client.read_identity()
            if identity.get('login_status') in {'not_logged_in', 'expired'}:
                if snapshot is not None:
                    control.discard_session(snapshot)
                raise BilibiliPublicationError('本机 B 站登录态失效')
            if identity.get('login_status') != 'normal':
                raise BilibiliPublicationError('本机 B 站账号接口未返回有效登录状态')
            if identity.get('platform_account_id') != reference.platform_uid:
                if snapshot is not None:
                    control.discard_session(snapshot)
                return self._blocked('当前登录账号与原投稿账号不一致', 'B 站账号接口返回的 UID 与任务冻结的账号 UID 不同')
            if snapshot is not None:
                control.confirm_session(snapshot)
            self._require_current(control)
            row = client.read_submission(reference.submission_id)
            self._require_current(control)
            return self._observation(reference, row, control)
        finally:
            client.close()

    def check(self, reference, control):
        try:
            target = work_url(reference.submission_id)
            submission_id(reference.platform_uid)
        except BilibiliPublicationError:
            raise PublicationCheckError('original submission identity is missing') from None
        if reference.target_url and reference.target_url.rstrip('/') != target:
            raise PublicationCheckError('original target changed')
        self._require_current(control)
        try:
            return self._read_api(reference, control)
        except ProfileHttpError:
            control.log('本机 B 站登录态或请求环境不可用', 'WARN')
        except BilibiliPublicationError as error:
            control.log(str(error), 'WARN')
        if not control.browser_fallback_allowed:
            return self._blocked('B 站单稿详情暂无法读取，请人工检验', '本机接口未取得指定稿件详情，浏览器兜底已使用')
        self._require_current(control)
        with control.browser() as endpoint, self.browser_session_factory(endpoint) as session:
            page = session.page
            try:
                identity = (self.identity_reader(endpoint) if self.identity_reader else
                            read_bilibili_identity(endpoint, browser_context=page.context))
                if identity.get('login_status') != 'normal' or identity.get('platform_account_id') != reference.platform_uid:
                    return self._blocked('原账号窗口的 B 站登录状态或 UID 不匹配', '浏览器账号接口未能确认与原投稿相同的账号 UID')
                if control.load_session is not None:
                    self._require_current(control)
                    cookies = scoped(page.context.cookies([CREATOR_ORIGIN, 'https://api.bilibili.com']), 'bilibili')
                    if cookies:
                        control.save_session(cookies)
                self._require_current(control)
                try:
                    row = read_submission(lambda url: _browser_fetch(page, url), reference.submission_id)
                    self._require_current(control)
                    return self._observation(reference, row, control)
                except BilibiliPublicationError as error:
                    control.log(str(error), 'WARN')
                    return self._blocked('B 站原账号窗口未能完成核验', str(error))
            finally:
                page.close()
