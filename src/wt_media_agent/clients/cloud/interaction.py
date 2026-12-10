"""The Local Agent's leased interaction and comment sync wire types."""
from collections.abc import Mapping

from wt_media_agent.clients.baidu.publication import is_submission_id
from wt_media_agent.clients.bilibili.metrics import decimal_id
from wt_media_agent.clients.bilibili.publication import work_url as bilibili_work_url
from wt_media_agent.clients.cloud.errors import CloudUnavailableError

INTERACTION_PATH = '/api/v1/cloud-agent/interaction-task'
COMMENT_SYNC_PATH = '/api/v1/cloud-agent/comment-sync'


def identifier(value):
    return isinstance(value, str) and 0 < len(value) <= 255 and value.isprintable() and value == value.strip()


def parse_claim(data, *, interaction):
    if data is None:
        return None
    if not isinstance(data, Mapping):
        raise CloudUnavailableError('interaction claim malformed')
    platform = data.get('platform')
    lease = data.get('lease_token')
    if (platform not in ('bilibili', 'baidu') or not isinstance(lease, str) or len(lease) != 64
            or any(character not in '0123456789abcdefABCDEF' for character in lease)
            or not all(decimal_id(data.get(key)) for key in ('work_id', 'media_account_id'))
            or not all(identifier(data.get(key)) for key in ('bit_main_user_id', 'bit_profile_id'))):
        raise CloudUnavailableError('interaction claim identity malformed')
    platform_id = is_submission_id if platform == 'baidu' else decimal_id
    if (not all(platform_id(data.get(key)) for key in ('platform_work_id', 'platform_account_uid'))
            or (platform == 'baidu' and not is_submission_id(data.get('platform_submission_id')))):
        raise CloudUnavailableError('interaction platform identity malformed')
    if interaction and not all(decimal_id(data.get(key)) for key in ('task_id', 'item_id')):
        raise CloudUnavailableError('interaction task identity malformed')
    return dict(data)


def work_url(claim):
    work_id = claim['platform_work_id']
    if claim['platform'] == 'bilibili':
        canonical = bilibili_work_url(work_id)
        allowed = (canonical, canonical + '/')
    else:
        canonical = 'https://mbd.baidu.com/newspage/data/videolanding?nid=sv_' + work_id
        allowed = (canonical,)
    supplied = claim.get('work_url')
    if supplied is not None and supplied != '' and supplied not in allowed:
        raise ValueError('claim work URL does not match its platform ID')
    return canonical
