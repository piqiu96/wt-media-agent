"""Collect counters for an exact Baidu submission through its bound Profile."""
from time import monotonic
from urllib.parse import urlencode, urlsplit

from wt_media_agent.clients.baidu.publication import (
    BaiduPublicationApiError, BaiduPublicationRateLimited, read_submission,
)
from wt_media_agent.clients.bilibili.metrics import MetricsError
from wt_media_agent.platforms.baidu.identity import read_baidu_identity
from wt_media_agent.services.browser.session import BrowserSession, ProfileReadSession

_CREATOR_REFERER = 'https://baijiahao.baidu.com/builder/rc/content'
_COUNTERS = {'view': 'read_amount', 'like': 'like_amount', 'favorite': 'collection_amount',
             'reply': 'comment_amount'}


class BaiduMetricsCollector:
    def __init__(self, bitbrowser, profile_operations, *, browser_session_factory=BrowserSession,
                 identity_reader=read_baidu_identity):
        self.bitbrowser = bitbrowser
        self.profile_operations = profile_operations
        self.browser_session_factory = browser_session_factory
        self.identity_reader = identity_reader

    def __call__(self, claim, *, current, deadline):
        from playwright.sync_api import Error as PlaywrightError

        profile_id = claim['bit_profile_id']

        def require_current():
            if not current():
                raise MetricsError('profile_unavailable')
            if monotonic() >= deadline:
                raise MetricsError('invalid_response')

        try:
            with self.profile_operations.acquire(profile_id):
                require_current()
                matches = [p for p in self.bitbrowser.scan_profiles().profiles if p.bit_profile_id == profile_id]
                if len(matches) != 1 or matches[0].main_user_id != claim['bit_main_user_id']:
                    raise MetricsError('identity_mismatch')
                require_current()
                resources = ProfileReadSession(self.bitbrowser, profile_id, api_first=True, protect_owned=True,
                                               before_open=require_current)
                with resources.browser() as endpoint:
                    counts = self._read(endpoint, claim, require_current, deadline)
                if not resources.closed:
                    raise MetricsError('profile_unavailable')
                return counts
        except (PlaywrightError, OSError, RuntimeError):
            raise MetricsError('profile_unavailable') from None

    def _read(self, endpoint, claim, require_current, deadline):
        try:
            session = self.browser_session_factory(endpoint, connect_timeout_ms=_request_timeout(deadline, 30000))
        except ValueError:
            raise MetricsError('profile_unavailable') from None
        with session as browser:
            page = browser.page
            try:
                require_current()
                try:
                    identity = self.identity_reader(endpoint, browser_context=page.context,
                                                    timeout_ms=_request_timeout(deadline, 15000))
                except ValueError:
                    raise MetricsError('invalid_response') from None
                if identity.get('login_status') == 'rate_limited':
                    raise MetricsError('rate_limited')
                if identity.get('login_status') != 'normal':
                    raise MetricsError('profile_unavailable')
                if identity.get('platform_account_id') != claim['platform_account_uid']:
                    raise MetricsError('identity_mismatch')
                require_current()
                return _read_counts(page, claim, require_current, min(deadline, monotonic() + 40))
            finally:
                page.close()


def _request_timeout(deadline, maximum):
    remaining = int((deadline - monotonic()) * 1000)
    if remaining <= 0:
        raise MetricsError('invalid_response')
    return min(remaining, maximum)


def _read_counts(page, claim, require_current, deadline):
    submission_id = claim['platform_submission_id']

    def fetch(url):
        require_current()
        response = page.request.get(url, headers={'Referer': _CREATOR_REFERER}, max_redirects=0,
                                    timeout=_request_timeout(deadline, 15000))
        require_current()
        if response.status in (401, 403) or 300 <= response.status < 400:
            raise MetricsError('profile_unavailable')
        if response.status == 429:
            raise MetricsError('rate_limited')
        try:
            body = response.json() if response.status == 200 else None
        except ValueError:
            raise MetricsError('invalid_response') from None
        if urlsplit(url).path == '/pcui/article/auditinfodetail' and isinstance(body, dict) and type(body.get('errno')) is int and body['errno'] == 0:
            row = body.get('data')
            if isinstance(row, dict) and 'id' in row and row['id'] != submission_id:
                raise MetricsError('identity_mismatch')
        return {'status': response.status, 'json': body}

    try:
        row = read_submission(fetch, submission_id)
    except BaiduPublicationRateLimited:
        raise MetricsError('rate_limited') from None
    except BaiduPublicationApiError:
        raise MetricsError('invalid_response') from None

    if 'nid' not in row:
        raise MetricsError('invalid_response')
    if row['nid'] != claim['platform_work_id']:
        raise MetricsError('identity_mismatch')
    published = row.get('is_published')
    if type(published) is int and published == 0 and row.get('status') == 'deleted':
        raise MetricsError('work_deleted')
    if row.get('status') != 'publish' or type(published) is not int or published != 1:
        raise MetricsError('invalid_response')
    title = row.get('title')
    if not isinstance(title, str) or not title.strip() or len(title) > 255:
        raise MetricsError('invalid_response')
    stats = _read_metrics_row(fetch, title, submission_id, claim['platform_work_id'])
    counts = {metric: stats[field] for metric, field in _COUNTERS.items() if field in stats}
    if 'view' not in counts or any(type(n) is not int or not 0 <= n <= 9007199254740991 for n in counts.values()):
        raise MetricsError('invalid_response')
    return counts


def _read_metrics_row(fetch, title, submission_id, work_id):
    # 标题用于搜索，原投稿 ID 与公开作品 ID 共同确认指标归属。
    number = 1
    last_page = None
    while last_page is None or number <= last_page:
        query = urlencode({'currentPage': number, 'pageSize': 10, 'type': 'video', 'search': title})
        response = fetch('https://baijiahao.baidu.com/pcui/article/lists?' + query)
        body = response.get('json')
        if (response.get('status') != 200 or not isinstance(body, dict)
                or type(body.get('errno')) is not int or body['errno'] != 0):
            break
        data = body.get('data')
        if not isinstance(data, dict) or not isinstance(data.get('list'), list):
            break
        matches = [row for row in data['list'] if isinstance(row, dict) and row.get('id') == submission_id]
        if matches:
            row = matches[0]
            if len(matches) != 1 or row.get('article_id') != submission_id or row.get('nid') != work_id:
                raise MetricsError('identity_mismatch')
            if row.get('type') != 'video' or row.get('status') != 'publish' or type(row.get('is_published')) is not int or row['is_published'] != 1:
                break
            return row
        page = data.get('page')
        if (not isinstance(page, dict) or page.get('currentPage') != number
                or type(page.get('totalPage')) is not int or page['totalPage'] <= number):
            break
        last_page = page['totalPage'] if last_page is None else min(last_page, page['totalPage'])
        number += 1
    raise MetricsError('invalid_response')
