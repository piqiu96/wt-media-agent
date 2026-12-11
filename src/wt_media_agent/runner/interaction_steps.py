"""Validate Cloud actions and platform receipts before they reach a write or report."""
from datetime import datetime, timedelta, timezone
import hashlib
import json

from wt_media_agent.clients.cloud.interaction import identifier
from wt_media_agent.runtime.constants import PlatformId
from wt_media_agent.utils.time import utc_now_iso

_POSTS = {'first_comment', 'supplement_comment', 'reply'}
_TARGETED = {'reply', 'pin', 'unpin', 'delete'}
_REACTIONS = {'like', 'favorite'}
_ACTIONS = _POSTS | _TARGETED | _REACTIONS
_RESULT_STATUSES = {'completed', 'failed', 'uncertain'}


def _comment_id(value):
    return identifier(value) and all('!' <= character <= '~' for character in value)


def validate_steps(claim):
    actions, results = claim.get('actions'), claim.get('step_results')
    interval = claim.get('interval_seconds')
    if (not isinstance(actions, list) or not 1 <= len(actions) <= 8 or not isinstance(results, list)
            or type(interval) is not int or not 0 <= interval <= 600):
        raise ValueError('invalid interaction steps')
    by_step, reactions = {}, set()
    for expected_step, action in enumerate(actions, 1):
        if not isinstance(action, dict):
            raise ValueError('invalid action')
        step, name = action.get('step'), action.get('action')
        params = action.get('params', {})
        if (type(step) is not int or step != expected_step
                or not isinstance(name, str) or name not in _ACTIONS or not isinstance(params, dict)
                or set(params) - {'content', 'target_comment_id', 'target_from_step'}):
            raise ValueError('invalid action')
        if name in _REACTIONS:
            if name in reactions:
                raise ValueError('duplicate self reaction')
            reactions.add(name)
        if name in _POSTS:
            if not isinstance(params.get('content'), str) or not 1 <= len(params['content'].strip()) <= 1000:
                raise ValueError('missing comment content')
        elif 'content' in params:
            raise ValueError('unexpected comment content')
        target, reference = 'target_comment_id' in params, 'target_from_step' in params
        if name in _TARGETED:
            if target == reference or (target and not _comment_id(params['target_comment_id'])):
                raise ValueError('invalid comment target')
            if reference:
                origin = params['target_from_step']
                if type(origin) is not int or by_step.get(origin) not in _POSTS:
                    raise ValueError('incorrect prior comment step')
        elif target or reference:
            raise ValueError('unexpected comment target')
        by_step[step] = name
    for expected_step, result in enumerate(results, 1):
        if not isinstance(result, dict):
            raise ValueError('invalid step receipt')
        step, status = result.get('step'), result.get('status')
        if (type(step) is not int or step not in by_step or step != expected_step
                or not isinstance(status, str) or status not in _RESULT_STATUSES
                or (status != 'completed' and step != len(results))
                or (('platform_comment_id' in result) != (status == 'completed' and by_step[step] in _POSTS))
                or ('platform_comment_id' in result and not _comment_id(result['platform_comment_id']))):
            raise ValueError('invalid step receipt')
    frozen = {key: claim.get(key) for key in ('task_id', 'work_id', 'platform', 'platform_work_id', 'platform_submission_id',
                                               'platform_account_uid', 'media_account_id', 'actions')}
    encoded = json.dumps(frozen, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def unsupported_steps(claim, results):
    done = {entry['step'] for entry in results if entry['status'] == 'completed'}
    blocked = {'favorite'} if claim['platform'] == PlatformId.BILIBILI else _REACTIONS
    return any(step['step'] not in done and step['action'] in blocked for step in claim['actions'])


def ordered_results(results):
    return sorted(results.values(), key=lambda result: result['step'])


def action_arguments(action, results):
    params = action.get('params', {})
    target = params.get('target_comment_id')
    if 'target_from_step' in params:
        origin = results.get(params['target_from_step'], {})
        target = origin.get('platform_comment_id') if origin.get('status') == 'completed' else None
        if not _comment_id(target):
            raise ValueError('referenced comment receipt is unavailable')
    return dict(action=action['action'], content=params.get('content'), target_comment_id=target, original_account=True)


def completion(action, receipt):
    if not isinstance(receipt, dict):
        raise ValueError('interaction receipt missing')
    result = dict(step=action['step'], status='completed', finished_at=utc_now_iso())
    if action['action'] in _POSTS:
        comment_id = receipt.get('platform_comment_id')
        if not _comment_id(comment_id):
            raise ValueError('comment receipt missing platform ID')
        result['platform_comment_id'] = comment_id
    return result


def comment_snapshot(snapshot):
    fields = {'platform_comment_id', 'author_name', 'content', 'commented_at', 'reply_status', 'is_pinned'}
    if (not isinstance(snapshot, dict) or type(snapshot.get('complete')) is not bool
            or not isinstance(snapshot.get('comments'), list)):
        raise ValueError('invalid comment snapshot')
    seen = set()
    comments = []
    # Cloud caps the JSON request at 2 MiB, including the lease and report fields.
    bytes_remaining = (2 << 20) - 1024
    latest_allowed = datetime.now(timezone.utc) + timedelta(hours=1)
    has_pin = False
    for row in snapshot['comments']:
        if len(comments) >= 1000:
            return dict(complete=False, comments=comments)
        if (not isinstance(row, dict) or not fields <= row.keys()
                or not _comment_id(row['platform_comment_id']) or row['platform_comment_id'] in seen
                or not all(isinstance(row[key], str) for key in ('author_name', 'content', 'commented_at', 'reply_status'))
                or row['reply_status'] not in {'unreplied', 'replied', 'ignored'} or type(row['is_pinned']) is not bool):
            raise ValueError('invalid comment snapshot row')
        when = datetime.fromisoformat(row['commented_at'])
        if (when.utcoffset() is None or when.year < 2000 or when > latest_allowed
                or len(row['author_name']) > 255 or not 0 < len(row['content'].encode()) <= 16000
                or (has_pin and row['is_pinned'])):
            raise ValueError('invalid comment snapshot value')
        has_pin |= row['is_pinned']
        seen.add(row['platform_comment_id'])
        clean = {key: row[key] for key in fields}
        if row.get('extra_json') is not None:
            if not isinstance(row['extra_json'], dict):
                raise ValueError('invalid comment extra JSON')
            if len(json.dumps(row['extra_json'], ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()) > 8192:
                raise ValueError('comment extra JSON exceeds Cloud limit')
            clean['extra_json'] = row['extra_json']
        bytes_remaining -= len(json.dumps(clean, separators=(',', ':'), allow_nan=False)) + 1
        if bytes_remaining < 0:
            return dict(complete=False, comments=comments)
        comments.append(clean)
    return dict(complete=snapshot['complete'], comments=comments)
