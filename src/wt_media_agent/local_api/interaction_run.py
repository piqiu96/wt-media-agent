"""Loopback controls for a live original interaction scene."""
import re

from wt_media_agent.clients.cloud.errors import AgentAuthError
from wt_media_agent.local_api.publication_draft import refusal
from wt_media_agent.local_api.publication_run import canonical
from wt_media_agent.storage.publication import JournalConflict

_SCENE_ID = re.compile(r'[0-9a-f]{32}')


def interaction_run_response(loop, token, user, task_id, item_id, operation, body):
    if not canonical(user):
        return refusal(403, 'interaction_identity_required', '请重新登录后处理原互动现场')
    if not canonical(task_id) or not canonical(item_id) or not isinstance(body, dict):
        return refusal(400, 'interaction_input_invalid', '互动任务、明细或现场信息无效')
    scene_id = None
    if operation == 'resume':
        scene_id = body.get('scene_id')
        if set(body) != {'scene_id'} or not isinstance(scene_id, str) or not _SCENE_ID.fullmatch(scene_id):
            return refusal(400, 'interaction_input_invalid', '请先打开原互动现场')
    elif body:
        return refusal(400, 'interaction_input_invalid', '原互动现场请求体应为一个空对象')
    if loop is None or not token:
        return refusal(503, 'interaction_scene_unavailable', '本机互动执行暂不可用')
    try:
        return 200, {'data': loop.handle_human_action(token, user, task_id, item_id, scene_id)}
    except AgentAuthError:
        return refusal(403, 'interaction_identity_required', '请使用当前互动任务所属账号')
    except JournalConflict:
        return refusal(409, 'interaction_scene_unavailable', '原互动现场已变化或关闭，请刷新任务')
