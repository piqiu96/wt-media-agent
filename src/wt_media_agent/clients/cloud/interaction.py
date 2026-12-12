"""The Local Agent's leased interaction and comment sync wire types."""

from __future__ import annotations

from collections.abc import Mapping

from wt_media_agent.clients.cloud.errors import CloudUnavailableError
from wt_media_agent.runtime.constants import PlatformId

INTERACTION_PATH = '/api/v1/cloud-agent/interaction-task'
COMMENT_SYNC_PATH = '/api/v1/cloud-agent/comment-sync'


def decimal_id(value: object) -> bool:
    return (
        isinstance(value, str)
        and value.isascii()
        and value.isdecimal()
        and 0 < len(value) <= 20
        and value[0] != '0'
    )


def is_submission_id(value: object) -> bool:
    return (
        isinstance(value, str)
        and value.isascii()
        and value.isdecimal()
        and 0 < len(value) <= 32
        and value[0] != '0'
    )


def identifier(value):
    return isinstance(value, str) and 0 < len(value) <= 255 and value.isprintable() and value == value.strip()


def parse_claim(data, *, interaction):
    if data is None:
        return None
    if not isinstance(data, Mapping):
        raise CloudUnavailableError('interaction claim malformed')
    platform = data.get('platform')
    lease = data.get('lease_token')
    if not interaction and data.get('mode') in ('account_page', 'direct_work'):
        if (platform not in (PlatformId.BILIBILI, PlatformId.BAIDU) or not isinstance(lease, str) or len(lease) != 64
                or any(character not in '0123456789abcdefABCDEF' for character in lease)
                or not decimal_id(data.get('media_account_id'))
                or not all(identifier(data.get(key)) for key in ('bit_main_user_id', 'bit_profile_id'))):
            raise CloudUnavailableError('account comment sync claim malformed')
        return dict(data)
    if (platform not in (PlatformId.BILIBILI, PlatformId.BAIDU) or not isinstance(lease, str) or len(lease) != 64
            or any(character not in '0123456789abcdefABCDEF' for character in lease)
            or not all(decimal_id(data.get(key)) for key in ('work_id', 'media_account_id'))
            or not all(identifier(data.get(key)) for key in ('bit_main_user_id', 'bit_profile_id'))):
        raise CloudUnavailableError('interaction claim identity malformed')
    platform_id = is_submission_id if platform == PlatformId.BAIDU else decimal_id
    if (not all(platform_id(data.get(key)) for key in ('platform_work_id', 'platform_account_uid'))
            or (platform == PlatformId.BAIDU and not is_submission_id(data.get('platform_submission_id')))):
        raise CloudUnavailableError('interaction platform identity malformed')
    if interaction and not all(decimal_id(data.get(key)) for key in ('task_id', 'item_id')):
        raise CloudUnavailableError('interaction task identity malformed')
    return dict(data)


def work_url(claim):
    work_id = claim['platform_work_id']
    if claim['platform'] == PlatformId.BILIBILI:
        if not decimal_id(work_id):
            raise ValueError('invalid original aid')
        canonical = 'https://www.bilibili.com/video/av' + work_id
        allowed = (canonical, canonical + '/')
    else:
        canonical = 'https://mbd.baidu.com/newspage/data/videolanding?nid=sv_' + work_id
        allowed = (canonical,)
    supplied = claim.get('work_url')
    if supplied is not None and supplied != '' and supplied not in allowed:
        raise ValueError('claim work URL does not match its platform ID')
    return canonical
