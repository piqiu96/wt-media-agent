"""Durable Profile occupancy for leased interaction browser scenes."""
from sqlalchemy import select

from wt_media_agent.storage.models import TaskCheckpointModel as Checkpoint

INTERACTION = 'interaction_task'
COMMENT_SYNC = 'comment_sync'


def interaction_profile_occupied(session, profile_id):
    return session.scalar(select(Checkpoint.id).where(
        Checkpoint.task_type.in_((INTERACTION, COMMENT_SYNC)), Checkpoint.bit_profile_id == profile_id,
        Checkpoint.external_side_effect == 1,
    ).limit(1)) is not None
