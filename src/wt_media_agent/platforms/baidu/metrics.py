"""Collect counters for an exact Baidu submission through its bound Profile."""
from wt_media_agent.clients.baidu.publication import (
    BaiduPublicationApiError, BaiduPublicationRateLimited, read_submission,
)
from wt_media_agent.clients.bilibili.metrics import MetricsError
from wt_media_agent.platforms.baidu.identity import read_baidu_identity
from wt_media_agent.services.browser.session import BrowserSession, ProfileReadSession

_CREATOR_REFERER = 'https://baijiahao.baidu.com/builder/rc/content'
_COUNTERS = {'view': 'play_count', 'like': 'like_count', 'favorite': 'collect_count', 'reply': 'comment_count'}


class BaiduMetricsCollector:
    def __init__(self, bitbrowser, profile_operations, *, browser_session_factory=BrowserSession,
                 identity_reader=read_baidu_identity):
        self.bitbrowser = bitbrowser
        self.profile_operations = profile_operations
        self.browser_session_factory = browser_session_factory
        self.identity_reader = identity_reader

    def __call__(self, claim, *, current):
        from playwright.sync_api import Error as PlaywrightError

        profile_id = claim['bit_profile_id']

        def require_current():
            if not current():
                raise MetricsError('profile_unavailable')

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
                    counts = self._read(endpoint, claim, require_current)
                if not resources.closed:
                    raise MetricsError('profile_unavailable')
                return counts
        except (PlaywrightError, OSError, RuntimeError):
            raise MetricsError('profile_unavailable') from None

    def _read(self, endpoint, claim, require_current):
        try:
            session = self.browser_session_factory(endpoint)
        except ValueError:
            raise MetricsError('profile_unavailable') from None
        with session as browser:
            page = browser.page
            try:
                require_current()
                try:
                    identity = self.identity_reader(endpoint, browser_context=page.context)
                except ValueError:
                    raise MetricsError('invalid_response') from None
                if identity.get('login_status') == 'rate_limited':
                    raise MetricsError('rate_limited')
                if identity.get('login_status') != 'normal':
                    raise MetricsError('profile_unavailable')
                if identity.get('platform_account_id') != claim['platform_account_uid']:
                    raise MetricsError('identity_mismatch')
                require_current()
                return _read_counts(page, claim)
            finally:
                page.close()


def _read_counts(page, claim):
    submission_id = claim['platform_submission_id']

    def fetch(url):
        response = page.request.get(url, headers={'Referer': _CREATOR_REFERER}, max_redirects=0, timeout=15000)
        if response.status in (401, 403) or 300 <= response.status < 400:
            raise MetricsError('profile_unavailable')
        try:
            body = response.json() if response.status == 200 else None
        except ValueError:
            raise MetricsError('invalid_response') from None
        if isinstance(body, dict) and type(body.get('errno')) is int and body['errno'] == 0:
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
    if row.get('status') != 'publish' or type(row.get('is_published')) is not int or row['is_published'] != 1:
        raise MetricsError('invalid_response')
    counts = {metric: row[field] for metric, field in _COUNTERS.items() if field in row}
    if 'view' not in counts or any(type(n) is not int or not 0 <= n <= 9007199254740991 for n in counts.values()):
        raise MetricsError('invalid_response')
    return counts
