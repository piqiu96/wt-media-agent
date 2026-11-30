"""Observed Bilibili creator/public protocol; read-only lookups and receipt parsing."""
from urllib.parse import urlencode

from wt_media_agent.clients.bilibili.identity import NAV_URL, identify_bilibili
from wt_media_agent.services.browser.http import ProfileHttpSession

CREATOR_ORIGIN = 'https://member.bilibili.com'
ADD_PATH = '/x/vu/web/add/v3'
TYPE_PATH = '/x/vupre/web/archive/human/type2/list'
PRE_PATH = '/x/vupre/web/archive/pre'
DETAIL_PATH = '/x/vupre/web/archive/view'


class BilibiliPublicationError(ValueError):
    pass


def submission_id(value):
    if type(value) is int:
        value = str(value)
    if (not isinstance(value, str) or not value.isascii() or not value.isdecimal()
            or len(value) > 20 or int(value) <= 0 or str(int(value)) != value):
        raise BilibiliPublicationError('invalid original aid')
    return value


def work_url(aid):
    return 'https://www.bilibili.com/video/av' + submission_id(aid)


def response_data(response):
    body = response.get('json') if isinstance(response, dict) else None
    if (not isinstance(response, dict) or response.get('status') != 200 or not isinstance(body, dict)
            or type(body.get('code')) is not int or body['code'] != 0
            or not isinstance(body.get('data'), dict)):
        raise BilibiliPublicationError('platform read unavailable')
    return body['data']


def accepted_receipt(capture):
    if (not isinstance(capture, dict) or capture.get('count') != 1
            or capture.get('forwarded') != 1):
        raise BilibiliPublicationError('no unique authorized submission')
    data = response_data(capture)
    return {'platform_work_id': submission_id(data.get('aid'))}


def matching_partition(data, partition_id, name):
    rows = data.get('type_list')
    if not isinstance(rows, list):
        raise BilibiliPublicationError('partition catalog unavailable')
    matches = [r for r in rows if isinstance(r, dict) and type(r.get('id')) is int
               and r['id'] == partition_id and r.get('name') == name]
    if len(matches) != 1:
        raise BilibiliPublicationError('confirmed partition no longer matches platform catalog')
    return matches[0]


def read_submission(fetch, aid):
    aid = submission_id(aid)
    response = fetch(CREATOR_ORIGIN + DETAIL_PATH + '?' + urlencode({'aid': aid}))
    body = response.get('json') if isinstance(response, dict) else None
    status = response.get('status') if isinstance(response, dict) else None
    code = body.get('code') if isinstance(body, dict) else None
    if status == 200 and code == -404:
        return None
    if status != 200 or type(code) is not int or code != 0:
        raise BilibiliPublicationError(f'B 站单稿详情读取失败，HTTP {status if type(status) is int else "未知"}，平台码 {code if type(code) is int else "未知"}')
    row = response_data(response).get('archive')
    if not isinstance(row, dict) or submission_id(row.get('aid')) != aid:
        raise BilibiliPublicationError('B 站单稿详情返回的稿件 ID 不匹配')
    return row


class BilibiliPublicationClient:
    def __init__(self, environment, *, session_factory=ProfileHttpSession):
        self.session = session_factory(environment, allowed_endpoints={
            ('api.bilibili.com', '/x/web-interface/nav'),
            ('member.bilibili.com', DETAIL_PATH),
        }, cookie_domains={'bilibili.com'}, headers={'Referer': CREATOR_ORIGIN + '/'})

    def read_identity(self):
        response = self.session.get_json(NAV_URL)
        return identify_bilibili([], response.get('json') if response.get('status') == 200 else None)

    def read_submission(self, aid):
        return read_submission(self.session.get_json, aid)

    def close(self):
        self.session.close()
