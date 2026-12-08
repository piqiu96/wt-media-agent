"""SQLite replay barriers for Local Agent interaction and comment sync leases."""
import json
from dataclasses import dataclass

from sqlalchemy import select, update

from wt_media_agent.runtime.profile_operation import ProfileOperationBusy
from wt_media_agent.storage.database import retry_write
from wt_media_agent.storage.models import TaskCheckpointModel as Checkpoint
from wt_media_agent.storage.profile_admission import interaction_profile_occupied
from wt_media_agent.storage.publication import (
    JournalConflict, _check_profile_occupied, _lock_profile_admission, _publication_profile_occupied,
)
from wt_media_agent.utils.time import utc_now_iso

def _encode(state):
    return json.dumps(state, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


@dataclass(frozen=True)
class InteractionRecord:
    row_id: int
    encoded: str
    state: dict


class InteractionStore:
    def __init__(self, database, *, cloud_env, agent_id):
        self.database = database
        self.cloud_env = cloud_env
        self.agent_id = agent_id

    @staticmethod
    def _record(row):
        return InteractionRecord(row.id, row.checkpoint_json, json.loads(row.checkpoint_json)) if row else None

    def get(self, user, kind, key):
        with self.database.session() as session:
            return self._record(session.scalar(select(Checkpoint).where(
                Checkpoint.cloud_env == self.cloud_env, Checkpoint.user_id == user,
                Checkpoint.task_type == kind, Checkpoint.task_id == key, Checkpoint.attempt_id.is_(None),
            )))

    def pending(self, user, kind):
        with self.database.session() as session:
            return [self._record(row) for row in session.scalars(select(Checkpoint).where(
                Checkpoint.cloud_env == self.cloud_env, Checkpoint.user_id == user,
                Checkpoint.task_type == kind, Checkpoint.checkpoint_status == 'interaction_pending',
            ).order_by(Checkpoint.updated_at, Checkpoint.id))]

    def profile_occupied(self, profile_id):
        with self.database.session() as session:
            return interaction_profile_occupied(session, profile_id)

    def pending_claim(self, user, kind):
        return self.get(user, kind + '_claim', 'claim')

    @retry_write
    def save_claim(self, user, kind, key, previous=None):
        state = dict(profile=None, scene_closed=True, settled=False, request_key=key)
        return self.write(user, kind + '_claim', 'claim', state, previous=previous)

    @retry_write
    def write(self, user, kind, key, state, *, previous=None, claim_record=None):
        with self.database.session.begin() as session:
            record = self._write(session, user, kind, key, state, previous)
            if claim_record is not None:
                self._update(session, claim_record, dict(claim_record.state, settled=True))
            return record

    @retry_write
    def handoff(self, predecessor, user, kind, key, state, *, previous=None):
        with self.database.session.begin() as session:
            # A crash must recover exactly one owner for this still-open window.
            self._update(session, predecessor, dict(predecessor.state, settled=True, scene_closed=True))
            return self._write(session, user, kind, key, state, previous)

    def _write(self, session, user, kind, key, state, previous):
        if previous is not None:
            return self._update(session, previous, state)
        encoded = _encode(state)
        now = utc_now_iso()
        inserted = self.database.insert_if_absent(session, Checkpoint, dict(
            cloud_env=self.cloud_env, user_id=user, agent_id=self.agent_id, task_type=kind, task_id=key,
            bit_profile_id=state['profile'], checkpoint_status='interaction_pending',
            checkpoint_json=encoded, external_side_effect=int(not state['scene_closed']), created_at=now, updated_at=now,
        ))
        if not inserted:
            raise JournalConflict('interaction claim already exists')
        row_id = session.scalar(select(Checkpoint.id).where(
            Checkpoint.cloud_env == self.cloud_env, Checkpoint.user_id == user,
            Checkpoint.task_type == kind, Checkpoint.task_id == key, Checkpoint.attempt_id.is_(None),
        ))
        return InteractionRecord(row_id, encoded, state)

    @retry_write
    def save(self, record, state, *, opening=False):
        with self.database.session.begin() as session:
            if opening:
                _lock_profile_admission(session)
                profile = state['profile']
                if (_publication_profile_occupied(session, profile)
                        or _check_profile_occupied(session, profile)
                        or interaction_profile_occupied(session, profile)):
                    raise ProfileOperationBusy('Profile has an unresolved local holder')
            return self._update(session, record, state)

    @staticmethod
    def _update(session, record, state):
        encoded = _encode(state)
        changed = session.execute(update(Checkpoint).where(
            Checkpoint.id == record.row_id, Checkpoint.checkpoint_json == record.encoded,
        ).values(checkpoint_json=encoded, bit_profile_id=state['profile'],
                 checkpoint_status='settled' if state['settled'] else 'interaction_pending',
                 external_side_effect=int(not state['scene_closed']), updated_at=utc_now_iso()))
        if changed.rowcount != 1:
            raise JournalConflict('interaction checkpoint changed')
        return InteractionRecord(record.row_id, encoded, state)
