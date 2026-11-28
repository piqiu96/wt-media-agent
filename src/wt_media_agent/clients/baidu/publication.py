"""Read-only Baidu publication protocol, request scope and observed links."""
from urllib.parse import urlencode, parse_qs, urlsplit, urlunsplit
import logging

logger = logging.getLogger(__name__)

from wt_media_agent.clients.baidu.identity import read_identity
from wt_media_agent.services.browser.http import ProfileHttpSession


class BaiduPublicationClient:
    """Read-only Baidu protocol and request scope; no task or browser lifecycle."""
    def __init__(self, environment, *, session_factory=ProfileHttpSession):
        self.session = session_factory(environment,
            allowed_endpoints={('baijiahao.baidu.com', '/pcui/article/auditinfodetail'),
                               ('baijiahao.baidu.com', '/builder/preview/s'),
                               ('image.baidu.com', '/user/logininfo')},
            cookie_domains={'baidu.com'},
            headers={'Referer': 'https://baijiahao.baidu.com/builder/rc/content'})

    def read_identity(self):
        return read_identity(self.session.get_json)

    def read_submission(self, submission_id):
        return read_submission(self.session.get_json, submission_id)

    def read_work_url(self, target, work_id):
        return read_work_url(self.session.get_json, target, work_id)

    def close(self):
        self.session.close()


class BaiduPublicationApiError(RuntimeError):
    """The platform API did not provide a usable original-submission response."""


class BaiduPublicationRateLimited(BaiduPublicationApiError):
    """A platform rate limit does not invalidate a previously verified session."""


def read_submission(fetch, submission_id):
    if not is_submission_id(submission_id):
        raise BaiduPublicationApiError('invalid original submission ID')
    url = 'https://baijiahao.baidu.com/pcui/article/auditinfodetail?' + urlencode({'article_id': submission_id})
    response = fetch(url)
    if response.get('status') == 429:
        raise BaiduPublicationRateLimited('original submission query rate limited')
    body = response.get('json')
    data = body.get('data') if isinstance(body, dict) else None
    errno = body.get('errno') if isinstance(body, dict) else None
    if response.get('status') != 200 or type(errno) is not int or errno != 0 or not isinstance(data, dict):
        logger.info('baidu_publication_detail rejected http_status=%s errno=%s', response.get('status'),
                    errno if type(errno) is int else None)
        raise BaiduPublicationApiError('original submission detail unavailable')
    if data.get('id') != submission_id:
        raise BaiduPublicationApiError('original submission detail ID differs')
    return data


def read_work_url(fetch, target, work_id):
    response = fetch(target)
    location = response.get('location')
    if response.get('status') not in (301, 302, 303, 307, 308) or read_public_work_id(location) != work_id:
        raise BaiduPublicationApiError('public redirect does not confirm the expected work ID')
    return location


def is_submission_id(value):
    return (isinstance(value, str) and 0 < len(value) <= 255
            and value.isascii() and value.isdecimal() and value[0] != '0')


def is_exact_target_url(submission_id, raw):
    if not is_submission_id(submission_id) or not isinstance(raw, str) or len(raw) > 2048:
        return False
    try:
        parsed = urlsplit(raw)
        return (parsed.scheme == 'https' and parsed.netloc == 'baijiahao.baidu.com'
                and parsed.path == '/builder/preview/s' and not parsed.fragment
                and parse_qs(parsed.query, keep_blank_values=True) == {'id': [submission_id]})
    except ValueError:
        return False


def read_public_work_id(raw):
    if not isinstance(raw, str) or len(raw) > 2048:
        return ''
    try:
        parsed = urlsplit(raw)
        query = parse_qs(parsed.query, keep_blank_values=True)
        if (parsed.scheme != 'https' or parsed.netloc != 'mbd.baidu.com'
                or parsed.path != '/newspage/data/videolanding' or parsed.fragment
                or set(query) != {'nid'} or len(query['nid']) != 1):
            return ''
        nid = query['nid'][0]
        value = nid[3:] if nid.startswith('sv_') else ''
        return value if is_submission_id(value) else ''
    except ValueError:
        return ''


def observed_target(submission_id, raw):
    if not isinstance(raw, str):
        return ''
    try:
        parsed = urlsplit(raw)
        if parsed.scheme not in {'http', 'https'}:
            return ''
        upgraded = urlunsplit(('https', parsed.netloc, parsed.path, parsed.query, parsed.fragment))
        return upgraded if is_exact_target_url(submission_id, upgraded) else ''
    except ValueError:
        return ''
