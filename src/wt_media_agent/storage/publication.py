"""Durable publication boundary, using task checkpoints and immutable result records.

These are local records, not a second Cloud task model or a wire contract.
A report acknowledgement never authorizes another platform click.
"""
from __future__ import annotations

from wt_media_agent.runtime.profile_operation import ProfileOperations

import hashlib
import json
from sqlalchemy import select, update, delete
from wt_media_agent.runtime.constants import CLOUD_ENVS, PlatformId, TASK_TYPE_PUBLICATION, PublicationCheckpointStatus, PublicationPhase, PublicationStatus, PUBLICATION_RESULT_STATUSES, PUBLICATION_SETTLED_STATUSES
from wt_media_agent.storage.database import Database, retry_write
from wt_media_agent.storage.profile_admission import interaction_profile_occupied
from wt_media_agent.storage.models import TaskCheckpointModel as Checkpoint, TaskResultModel as Result, AgentMetadata
from dataclasses import asdict, dataclass
from urllib.parse import urlsplit, parse_qs
import uuid


from wt_media_agent.utils.time import utc_now_iso


class JournalConflict(RuntimeError):
    """An immutable input, active profile or result would be overwritten."""


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _environment(value: str) -> str:
    if value not in CLOUD_ENVS:
        raise ValueError('explicit Cloud environment required: dev/test/pre/prod')
    return value



@dataclass(frozen=True)
class ExecutionIdentity:
    cloud_env: str
    user_id: str
    task_id: str
    attempt_id: str
    bit_profile_id: str

    def __post_init__(self):
        object.__setattr__(self, 'cloud_env', _environment(self.cloud_env))
        for value in (self.user_id, self.task_id, self.attempt_id):
            if not isinstance(value, str) or not value.isascii() or not value.isdecimal() or str(int(value)) != value or not 0 < int(value) < 2**64:
                raise ValueError('positive canonical decimal identities are required')
        if not isinstance(self.bit_profile_id, str) or not self.bit_profile_id or len(self.bit_profile_id) > 255 or self.bit_profile_id.strip() != self.bit_profile_id:
            raise ValueError('actual BitBrowser Profile identity is required')

    @property
    def key(self) -> str:
        # Only an in-process/filesystem identifier; the database stores separate columns.
        return f'{self.cloud_env}-{self.user_id}-{self.task_id}-{self.attempt_id}'



def publication_content(platform, content):
    """Keep only immutable public form input, never file grants or credentials.

    This validates the local envelope, not Cloud's platform business rules.
    Legacy Baidu text serialization must stay byte-for-byte compatible.
    """
    if not isinstance(content, dict):
        raise ValueError('confirmed content is required')
    if platform == PlatformId.BAIDU:
        keys = ('description', 'topics', 'declaration')
        if any(not isinstance(content.get(key), str) for key in keys):
            raise ValueError('confirmed text is required')
        return {key: content[key] for key in keys}
    if platform != PlatformId.BILIBILI:
        raise ValueError('unsupported publication platform')
    if (not isinstance(content.get('title'), str) or not content['title'].strip()
            or not isinstance(content.get('description'), str)
            or content.get('topics', '') != '' or content.get('declaration', '') != ''):
        raise ValueError('Bilibili title and introduction must be independent')
    options = content.get(PlatformId.BILIBILI)
    required = {'partition_id', 'partition_name', 'tags', 'statement', 'visibility'}
    allowed = required | {'source', 'rights_reserved'}
    if (not isinstance(options, dict) or not required.issubset(options) or not set(options).issubset(allowed)
            or type(options['partition_id']) is not int or options['partition_id'] <= 0
            or not isinstance(options['partition_name'], str) or not options['partition_name']
            or not isinstance(options['tags'], list) or not options['tags']
            or any(not isinstance(tag, str) or not tag for tag in options['tags'])
            or not isinstance(options['statement'], str) or not options['statement']
            or options['visibility'] not in ('public', 'private')
            or 'source' in options and not isinstance(options['source'], str)
            or 'rights_reserved' in options and type(options['rights_reserved']) is not bool):
        raise ValueError('invalid frozen Bilibili form input')
    return json.loads(_json(dict(title=content['title'], description=content['description'], bilibili=options)))


def publication_file_evidence(source):
    platform = source.get('platform', PlatformId.BAIDU)
    if platform not in (PlatformId.BAIDU, PlatformId.BILIBILI):
        raise ValueError('unsupported publication platform')
    secondary = 'space_cover_sha256' if platform == PlatformId.BILIBILI else 'portrait_cover_sha256'
    return {key: source[key] for key in ('platform_uid', 'video_sha256', 'cover_sha256', secondary)}


def _validated_snapshot(value: dict) -> str:
    if not isinstance(value, dict):
        raise ValueError('immutable execution input is required')
    platform = value.get('platform')
    secondary = 'space_cover' if platform == PlatformId.BILIBILI else 'portrait_cover'
    required = {'platform', 'platform_uid', 'video_sha256', 'video_size', 'cover_sha256', 'cover_size', secondary+'_sha256', secondary+'_size', 'content'}
    if not required <= set(value) or set(value) - required - {'scheduled_publish_at', 'auto_submit'}:
        raise ValueError('only immutable public execution inputs may be saved')
    if platform not in (PlatformId.BAIDU, PlatformId.BILIBILI) or not isinstance(value['platform_uid'], str) or not value['platform_uid']:
        raise ValueError('platform identity is required')
    for name in ('video_sha256', 'cover_sha256', secondary+'_sha256'):
        digest = value[name]
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest):
            raise ValueError('file digest is required')
    for name in ('video_size', 'cover_size', secondary+'_size'):
        if type(value[name]) is not int or value[name] <= 0:
            raise ValueError('positive file size is required')
    if 'auto_submit' in value and type(value['auto_submit']) is not bool:
        raise ValueError('invalid publication execution mode')
    content = value['content']
    if publication_content(platform, content) != content:
        raise ValueError('only confirmed text fields may be saved')
    return _json(value)


def _safe_result(value: dict) -> None:
    if not isinstance(value, dict) or value.get('status') not in PUBLICATION_RESULT_STATUSES:
        raise ValueError('an explicit observation is required')
    def visit(node):
        if isinstance(node, dict):
            for key, child in node.items():
                if not isinstance(key, str) or any(part in key.lower() for part in ('token', 'cookie', 'password', 'authorization', 'download_url', 'signed_url')):
                    raise ValueError('credentials and signed addresses cannot enter evidence')
                visit(child)
        elif isinstance(node, list):
            for child in node: visit(child)
        elif isinstance(node, str) and node.startswith(('https://', 'http://')):
            url = urlsplit(node)
            public_id_query = False
            if url.scheme == 'https' and url.netloc == 'baijiahao.baidu.com' and url.path == '/s':
                query = parse_qs(url.query, keep_blank_values=True)
                ids = query.get('id', [])
                public_id_query = set(query) == {'id'} and len(ids) == 1 and ids[0].isascii() and ids[0].isdecimal()
            if url.scheme != 'https' or url.username or url.password or (url.query and not public_id_query) or url.fragment:
                raise ValueError('only public credential-free evidence URLs may be saved')
    visit(value)


def _lock_profile_admission(session):
    # SQLite serializes writers before either existing record source is read.
    # No lease or new state row: even a zero-row UPDATE takes its writer barrier.
    session.execute(update(AgentMetadata).where(AgentMetadata.key == 'publication.profile_admission').values(value=AgentMetadata.value))


def _publication_profile_occupied(session, profile_id, exclude=None):
    query = select(Checkpoint.checkpoint_status, Checkpoint.checkpoint_json, Result.result_json).outerjoin(
        Result, Result.checkpoint_id == Checkpoint.id).where(Checkpoint.bit_profile_id == profile_id,
        Checkpoint.task_type == TASK_TYPE_PUBLICATION,
        Checkpoint.checkpoint_status != PublicationCheckpointStatus.SETTLED)
    if exclude is not None:
        query = query.where(~((Checkpoint.cloud_env == exclude.cloud_env) & (Checkpoint.user_id == exclude.user_id) &
            (Checkpoint.task_id == exclude.task_id) & (Checkpoint.attempt_id == exclude.attempt_id)))
    for status, encoded, result_json in session.execute(query):
        # A closed scene still awaits Cloud resolution, but no longer owns a
        # physical window. Cloud continues to fence the unresolved task.
        if status == PublicationCheckpointStatus.RESULT:
            state = json.loads(encoded)
            if (state.get('manual_scene_closed') is True
                    or state.get('receipt_scene_closed') is True
                    or state.get('uncertain_scene_closed') is True):
                continue
            if result_json is not None and json.loads(result_json).get('result', {}).get('evidence', {}).get('scene_closed') is True:
                continue
        return True
    return False


def _check_profile_occupied(session, profile_id, exclude=None, *, closing=False):
    for row in session.scalars(select(AgentMetadata).where(AgentMetadata.key.startswith('publication.check.'))):
        state = json.loads(row.value)
        if exclude == (row.key, state['request_key']):
            continue
        # An active check holds a reservation but has not attempted a browser
        # open. Only an explicit local close may pass this waiting reservation.
        if state.get('window_free') and state['phase'] == 'active':
            continue
        if closing and state['phase'] == 'active' and 'endpoint' not in state:
            continue
        if state['phase'] != 'settled' and state.get('claim', {}).get('attempt', {}).get('input_snapshot', {}).get('bit_profile_id') == profile_id:
            return True
    return False


class PublicationJournal:
    def __init__(self, database: Database, *, agent_id: str = ''):
        self.database = database
        self.agent_id = agent_id
        self.profile_operations = ProfileOperations(occupied=self.profile_in_use)

    @staticmethod
    def _scope(identity):
        return (Checkpoint.cloud_env==identity.cloud_env,Checkpoint.user_id==identity.user_id,
            Checkpoint.task_type==TASK_TYPE_PUBLICATION,Checkpoint.task_id==identity.task_id,Checkpoint.attempt_id==identity.attempt_id)

    @classmethod
    def _state(cls, session, identity):
        row=session.scalar(select(Checkpoint).where(*cls._scope(identity)))
        if row is None:
            raise JournalConflict('no durable publication claim')
        state=json.loads(row.checkpoint_json)
        if state['identity'] != asdict(identity):
            raise JournalConflict('attempt identity differs')
        return row,state

    @staticmethod
    def _write(session, row, state, **values):
        original=row.checkpoint_json
        result=session.execute(update(Checkpoint).where(Checkpoint.id==row.id,Checkpoint.checkpoint_json==original).values(
            checkpoint_json=_json(state),last_stage=state['phase'],updated_at=utc_now_iso(),**values),execution_options={'synchronize_session':False})
        if result.rowcount != 1:
            raise JournalConflict('execution state changed concurrently')

    def profile_in_use(self, profile_id: str, *, exclude=None) -> bool:
        with self.database.session() as session:
            return _publication_profile_occupied(session, profile_id, exclude)

    def profile_available(self, identity):
        with self.database.session() as session:
            return not (_publication_profile_occupied(session, identity.bit_profile_id, identity)
                        or _check_profile_occupied(session, identity.bit_profile_id)
                        or interaction_profile_occupied(session, identity.bit_profile_id))

    def retained_window_count(self, *, excluded_identities=()) -> int:
        """Count physical scenes in every local owner/environment scope.

        An undelivered report can already prove a physical window closed. All
        other unresolved claims remain conservative capacity reservations;
        database or malformed-record failures propagate and prevent admission.
        """
        with self.database.session() as session:
            rows = session.execute(select(Checkpoint, Result).outerjoin(
                Result, Result.checkpoint_id == Checkpoint.id).where(
                    Checkpoint.task_type == TASK_TYPE_PUBLICATION,
                    Checkpoint.checkpoint_status != PublicationCheckpointStatus.SETTLED))
            count = 0
            for checkpoint, result in rows:
                key = f'{checkpoint.cloud_env}-{checkpoint.user_id}-{checkpoint.task_id}-{checkpoint.attempt_id}'
                if key in excluded_identities:
                    continue
                if result is not None:
                    value = json.loads(result.result_json)['result']
                    state = json.loads(checkpoint.checkpoint_json)
                    if (value.get('evidence', {}).get('scene_closed') is True
                            or state.get('receipt_scene_closed') is True
                            or state.get('manual_scene_closed') is True
                            or state.get('uncertain_scene_closed') is True):
                        continue
                count += 1
            return count

    def register(self, identity: ExecutionIdentity, frozen_input: dict, *, report_seq=0) -> bool:
        with self.profile_operations.registration(identity.bit_profile_id):
            return self._register(identity, frozen_input, report_seq=report_seq)

    def _register(self, identity: ExecutionIdentity, frozen_input: dict, *, report_seq) -> bool:
        encoded=_validated_snapshot(frozen_input)
        digest=hashlib.sha256(encoded.encode()).hexdigest()
        state={'identity':asdict(identity),'input':json.loads(encoded),'phase':PublicationPhase.CLAIMED,'report_seq':report_seq}
        if frozen_input.get('auto_submit') is False:
            draft_input = {key: value for key, value in frozen_input.items() if key != 'auto_submit'}
            state['draft_input_hash'] = hashlib.sha256(_json(draft_input).encode()).hexdigest()
        now=utc_now_iso()
        with self.database.session.begin() as session:
            _lock_profile_admission(session)
            if (_publication_profile_occupied(session, identity.bit_profile_id, identity)
                    or _check_profile_occupied(session, identity.bit_profile_id)
                    or interaction_profile_occupied(session, identity.bit_profile_id)):
                raise JournalConflict('Profile has an unresolved local holder')
            inserted=self.database.insert_if_absent(session, Checkpoint, dict(cloud_env=identity.cloud_env,user_id=identity.user_id,
                task_id=identity.task_id,task_type=TASK_TYPE_PUBLICATION,agent_id=self.agent_id,attempt_id=identity.attempt_id,
                bit_profile_id=identity.bit_profile_id,checkpoint_status=PublicationCheckpointStatus.OPEN,input_hash=digest,
                task_payload_json=encoded,checkpoint_json=_json(state),last_stage=PublicationPhase.CLAIMED,external_side_effect=1,
                created_at=now,updated_at=now))
            if inserted:
                return True
            old=session.scalar(select(Checkpoint).where(*self._scope(identity)))
            if old is None:
                raise JournalConflict('profile has an unresolved publication scene')
            self._state(session,identity)
            if old.input_hash != digest:
                raise JournalConflict('attempt input differs')
            return False

    def get(self, identity: ExecutionIdentity) -> dict:
        with self.database.session() as session:
            return self._state(session,identity)[1]

    @staticmethod
    def _previous_draft_record(session, current, identity):
        previous=session.execute(select(Checkpoint,Result).outerjoin(Result,Result.checkpoint_id==Checkpoint.id).where(
            Checkpoint.task_type==TASK_TYPE_PUBLICATION,Checkpoint.bit_profile_id==identity.bit_profile_id,
            Checkpoint.id<current.id).order_by(Checkpoint.id.desc()).limit(1)).first()
        if previous is None:
            return None
        row,result=previous
        previous_hash = json.loads(row.checkpoint_json).get('draft_input_hash', row.input_hash)
        current_hash = json.loads(current.checkpoint_json).get('draft_input_hash', current.input_hash)
        if (row.cloud_env!=identity.cloud_env or row.user_id!=identity.user_id or row.task_id!=identity.task_id
                or previous_hash!=current_hash or row.checkpoint_status!=PublicationCheckpointStatus.SETTLED
                or row.report_pending or result is None or not result.delivered):
            return None
        return row,result

    def previous_draft_attempt(self, identity: ExecutionIdentity):
        """Find an exact old candidate for Cloud read-back; grant no action."""
        with self.database.session() as session:
            current,state=self._state(session,identity)
            previous=self._previous_draft_record(session,current,identity)
            if state['phase']!=PublicationPhase.CLAIMED or previous is None:
                return None
            row,result=previous
            value=json.loads(result.result_json)['result']
            if (value.get('status') not in (PublicationStatus.FAILED,PublicationStatus.UNCERTAIN)
                    or value.get('platform_work_id') or value.get('evidence',{}).get('receipt_id')):
                return None
            return ExecutionIdentity(**json.loads(row.checkpoint_json)['identity'])

    def may_replace_previous_draft(self, identity: ExecutionIdentity) -> bool:
        """A new claim may replace only its last safely failed frozen input."""
        with self.database.session() as session:
            current,state=self._state(session,identity)
            previous=self._previous_draft_record(session,current,identity)
            if state['phase']!=PublicationPhase.CLAIMED or previous is None:
                return False
            row,result=previous
            value=json.loads(result.result_json)['result']
            evidence=value.get('evidence',{})
            if (value.get('status')==PublicationStatus.FAILED and evidence.get('not_submitted') is True
                    and evidence.get('scene_closed') is True):
                return True
            # An explicit Cloud failure resolution is a separate, audited
            # confirmation of no publishable work and a closed original scene.
            # Never infer that confirmation from an unresolved/receipt result.
            resolution=json.loads(row.checkpoint_json).get('scene_resolution',{})
            return (value.get('status')==PublicationStatus.UNCERTAIN
                    and not value.get('platform_work_id') and not evidence.get('receipt_id')
                    and resolution.get('attempt_id')==row.attempt_id
                    and resolution.get('result_hash')==result.result_hash
                    and resolution.get('scene_resolved') is True
                    and resolution.get('resolved_status')==PublicationStatus.FAILED)

    @retry_write
    def advance(self, identity: ExecutionIdentity, phase: str) -> int:
        previous={PublicationPhase.PREPARED:PublicationPhase.CLAIMED,PublicationPhase.SUBMITTING:PublicationPhase.PREPARED,PublicationPhase.CLICK_STARTED:PublicationPhase.SUBMITTING}
        if phase not in previous:
            raise ValueError('unsupported local submit phase')
        with self.database.session.begin() as session:
            row,state=self._state(session,identity)
            if state['phase'] != previous[phase]:
                raise JournalConflict('submit boundary cannot be replayed or reversed')
            state.update(phase=phase,report_seq=state['report_seq']+1)
            self._write(session,row,state)
            return state['report_seq']

    @retry_write
    def reserve_report(self, identity: ExecutionIdentity, *, keepalive: bool = False) -> int:
        """Reserve a report; keepalive may observe submission without reopening it."""
        with self.database.session.begin() as session:
            row,state=self._state(session,identity)
            phases = (PublicationPhase.CLAIMED, PublicationPhase.PREPARED)
            if keepalive:
                phases += (PublicationPhase.SUBMITTING, PublicationPhase.CLICK_STARTED)
            if state['phase'] not in phases:
                raise JournalConflict('new observations cannot reopen a submission')
            state['report_seq'] += 1
            self._write(session,row,state)
            return state['report_seq']

    def _attempts(self, cloud_env: str, user_id: str, *, pending: bool):
        with self.database.session() as session:
            query=select(Checkpoint,Result).outerjoin(Result,Result.checkpoint_id==Checkpoint.id).where(
                Checkpoint.cloud_env==_environment(cloud_env),Checkpoint.user_id==user_id,Checkpoint.task_type==TASK_TYPE_PUBLICATION)
            query=query.where(Result.delivered.is_(False)) if pending else query.where(Checkpoint.checkpoint_status!=PublicationCheckpointStatus.SETTLED)
            return [{'identity':ExecutionIdentity(**json.loads(cp.checkpoint_json)['identity']),
                     'packet':json.loads(result.result_json) if result else None}
                    for cp,result in session.execute(query.order_by(Checkpoint.id)).all()]

    def unresolved_attempts(self, cloud_env: str, user_id: str) -> list[dict]:
        return self._attempts(cloud_env,user_id,pending=False)

    def pending_attempts(self, cloud_env: str, user_id: str) -> list[dict]:
        # A resolved browser scene must not hide a result that has not reached Cloud.
        return self._attempts(cloud_env,user_id,pending=True)

    @retry_write
    def save_result(self, identity: ExecutionIdentity, result: dict, *, report_seq: int, receipt_endpoint=None, manual_scene_closed=False) -> dict:
        _safe_result(result)
        if type(report_seq) is not int or report_seq <= 0:
            raise JournalConflict('result sequence must advance')
        digest=hashlib.sha256(_json({'report_seq':report_seq,'result':result}).encode()).hexdigest()
        packet={'task_id':identity.task_id,'attempt_id':identity.attempt_id,'report_seq':report_seq,'result_hash':digest,'result':result}
        with self.database.session.begin() as session:
            row,state=self._state(session,identity)
            prior=session.scalar(select(Result).where(Result.checkpoint_id==row.id))
            if prior:
                if json.loads(prior.result_json) != packet:
                    raise JournalConflict('saved execution result is immutable')
                return packet
            if report_seq <= state['report_seq'] or state['phase']==PublicationPhase.SETTLED:
                raise JournalConflict('result sequence is stale')
            state.update(phase=PublicationPhase.RESULT_SAVED,report_seq=report_seq,result_hash=digest)
            if receipt_endpoint is not None:
                state['receipt_endpoint'] = receipt_endpoint
            if manual_scene_closed:
                state['manual_scene_closed'] = True
            if manual_scene_closed or result.get('evidence', {}).get('scene_closed') is True:
                state.pop('manual_endpoint', None)
            self._write(session,row,state,checkpoint_status=PublicationCheckpointStatus.RESULT,final_status=result['status'],report_pending=1,finished_at=utc_now_iso())
            session.add(Result(checkpoint_id=row.id,status=result['status'],result_json=_json(packet),result_hash=digest,queued_at=utc_now_iso()))
        return packet

    @retry_write
    def receipt_scene_closed(self, identity: ExecutionIdentity):
        with self.database.session.begin() as session:
            row, state = self._state(session, identity)
            if state.get('receipt_endpoint') is None and not state.get('receipt_scene_closed'):
                raise JournalConflict('no owned receipt scene to close')
            state.pop('receipt_endpoint', None)
            state['receipt_scene_closed'] = True
            self._write(session, row, state)

    @retry_write
    def mark_manual_window(self, identity: ExecutionIdentity, *, endpoint=None):
        with self.database.session.begin() as session:
            row, state = self._state(session, identity)
            if state['phase'] != PublicationPhase.CLAIMED or state['input'].get('auto_submit') is not False:
                raise JournalConflict('manual window is outside fresh preparation')
            if endpoint is None:
                if state.get('manual_open_attempted'):
                    raise JournalConflict('manual window cannot be reopened')
                state['manual_open_attempted'] = True
            else:
                if not state.get('manual_open_attempted') or 'manual_endpoint' in state:
                    raise JournalConflict('manual window is not awaiting an endpoint')
                state['manual_endpoint'] = endpoint
            self._write(session, row, state)

    @retry_write
    def manual_scene_closed(self, identity: ExecutionIdentity):
        with self.database.session.begin() as session:
            row, state = self._state(session, identity)
            if state['input'].get('auto_submit') is not False or not state.get('manual_open_attempted'):
                raise JournalConflict('no manual scene to confirm')
            state.pop('manual_endpoint', None)
            state['manual_scene_closed'] = True
            self._write(session, row, state)

    @retry_write
    def uncertain_scene_closed(self, identity: ExecutionIdentity):
        with self.database.session.begin() as session:
            row, state = self._state(session, identity)
            if state['phase'] != PublicationPhase.RESULT_SAVED:
                raise JournalConflict('no uncertain scene to confirm')
            state['uncertain_scene_closed'] = True
            self._write(session, row, state)

    @retry_write
    def mark_scene_close_reported(self, identity: ExecutionIdentity):
        with self.database.session.begin() as session:
            row, state = self._state(session, identity)
            if state.get('scene_close_reported') is True:
                return
            state['scene_close_reported'] = True
            self._write(session, row, state)

    @retry_write
    def mark_manual_receipt_reported(self, identity: ExecutionIdentity, receipt_id: str):
        with self.database.session.begin() as session:
            row, state = self._state(session, identity)
            if state.get('manual_receipt_reported') == receipt_id:
                return
            state['manual_receipt_reported'] = receipt_id
            self._write(session, row, state)

    @retry_write
    def observe_manual_receipt(self, identity: ExecutionIdentity, receipt: dict | None):
        with self.database.session.begin() as session:
            row, state = self._state(session, identity)
            if (state['phase'] != PublicationPhase.RESULT_SAVED or state['input'].get('auto_submit') is not False
                    or state.get('manual_receipt_conflict')):
                return False
            previous = state.get('manual_receipt')
            if receipt is not None and (previous is None or previous == receipt):
                if previous is None:
                    state['manual_receipt'] = receipt
                    self._write(session, row, state)
                return previous is None
            state.pop('manual_receipt', None)
            state['manual_receipt_conflict'] = True
            self._write(session, row, state)
            return False

    def pending(self, cloud_env: str, user_id: str) -> list[dict]:
        with self.database.session() as session:
            rows=session.scalars(select(Result).join(Checkpoint,Checkpoint.id==Result.checkpoint_id).where(
                Checkpoint.task_type==TASK_TYPE_PUBLICATION,Checkpoint.cloud_env==_environment(cloud_env),
                Checkpoint.user_id==user_id,Result.delivered.is_(False)).order_by(Result.id)).all()
            return [{'id':r.id,'packet':json.loads(r.result_json)} for r in rows]

    @retry_write
    def record_delivery(self, cloud_env: str, user_id: str, packet: dict, *, accepted: bool) -> bool:
        with self.database.session.begin() as session:
            row=session.scalar(select(Result).join(Checkpoint,Checkpoint.id==Result.checkpoint_id).where(
                Checkpoint.task_id==packet['task_id'],Checkpoint.attempt_id==packet['attempt_id'],
                Result.delivered.is_(False),Checkpoint.cloud_env==_environment(cloud_env),
                Checkpoint.user_id==user_id,Checkpoint.task_type==TASK_TYPE_PUBLICATION))
            if row is None:
                return False
            if json.loads(row.result_json) != packet:
                raise JournalConflict('pending result differs')
            row.delivery_attempts+=1
            if accepted:
                row.delivered=True
                row.delivered_at=utc_now_iso()
                session.execute(update(Checkpoint).where(Checkpoint.id==row.checkpoint_id).values(report_pending=0))
                return True
        return False

    @staticmethod
    def _retain_file_digests(state):
        source = state.get('input', {})
        if source:
            state['file_digests'] = {key: source[key] for key in
                ('video_sha256', 'cover_sha256', 'portrait_cover_sha256', 'space_cover_sha256') if key in source}

    @staticmethod
    def _cache_cleanup_state(row, state, result):
        status = state.get('cache_cleanup', {}).get('status')
        if status == 'complete' or state['phase'] != PublicationPhase.SETTLED or row.report_pending:
            return {'eligibility': 'blocked', 'status': status}
        if result is not None and not result.delivered:
            return {'eligibility': 'blocked', 'status': status}
        resolution = state.get('scene_resolution', {})
        resolved_status = resolution.get('resolved_status') or state.get('resolved_status')
        if resolved_status is None:
            return {'eligibility': 'confirm', 'status': status}
        packet = json.loads(result.result_json) if result is not None else {}
        scene_closed = (resolution.get('scene_resolved') is True or state.get('receipt_scene_closed') is True
            or state.get('manual_scene_closed') is True or state.get('uncertain_scene_closed') is True
            or packet.get('result', {}).get('evidence', {}).get('scene_closed') is True)
        # Recovery can settle an accepted result whose immutable packet still
        # says the scene was open. Re-read this exact attempt before deleting;
        # a resolved success alone never proves that the scene is closed.
        if resolved_status in (PublicationStatus.REVIEWING, PublicationStatus.SCHEDULED, PublicationStatus.PUBLISHED) and not scene_closed:
            return {'eligibility': 'confirm', 'status': status}
        ready = resolved_status in (PublicationStatus.REVIEWING, PublicationStatus.SCHEDULED, PublicationStatus.PUBLISHED) and scene_closed
        return {'eligibility': 'ready' if ready else 'blocked', 'status': status}

    def cache_cleanup_state(self, identity):
        with self.database.session() as session:
            row, state = self._state(session, identity)
            result = session.scalar(select(Result).where(Result.checkpoint_id == row.id))
            return self._cache_cleanup_state(row, state, result)

    def cache_cleanup_candidates(self, cloud_env, user_id):
        with self.database.session() as session:
            rows = session.scalars(select(Checkpoint).where(
                Checkpoint.cloud_env == _environment(cloud_env), Checkpoint.user_id == user_id,
                Checkpoint.task_type == TASK_TYPE_PUBLICATION,
                Checkpoint.checkpoint_status == PublicationCheckpointStatus.SETTLED,
                Checkpoint.report_pending == 0).order_by(Checkpoint.id)).all()
            return [ExecutionIdentity(**state['identity']) for row in rows
                    if (state := json.loads(row.checkpoint_json)).get('cache_cleanup', {}).get('status') != 'complete'
                    and (state.get('scene_resolution', {}).get('resolved_status') or state.get('resolved_status'))
                    in (None, PublicationStatus.REVIEWING, PublicationStatus.SCHEDULED, PublicationStatus.PUBLISHED)]

    @retry_write
    def record_cache_cleanup(self, identity, status):
        if status not in ('pending', 'failed', 'complete'):
            raise ValueError('invalid cache cleanup status')
        with self.database.session.begin() as session:
            row, state = self._state(session, identity)
            result = session.scalar(select(Result).where(Result.checkpoint_id == row.id))
            if self._cache_cleanup_state(row, state, result)['eligibility'] != 'ready':
                raise JournalConflict('original attempt is not eligible for cleanup')
            state['cache_cleanup'] = {'status': status, 'updated_at': utc_now_iso()}
            self._write(session, row, state)

    @retry_write
    def settle_resolved(self, identity: ExecutionIdentity, original: dict):
        if (not isinstance(original,dict) or original.get('attempt_id')!=identity.attempt_id
                or original.get('scene_resolved') is not True
                or original.get('resolved_status') not in (PublicationStatus.FAILED, PublicationStatus.REVIEWING, PublicationStatus.PUBLISHED, PublicationStatus.SCHEDULED) or 'result_hash' not in original):
            raise JournalConflict('Cloud has not explicitly resolved this original scene')
        with self.database.session.begin() as session:
            row,state=self._state(session,identity)
            cloud_hash=original['result_hash']
            if cloud_hash is not None and cloud_hash!=state.get('result_hash'):
                raise JournalConflict('original result differs from the local record')
            saved=session.scalar(select(Result).where(Result.checkpoint_id==row.id))
            if saved is not None and cloud_hash is None and json.loads(saved.result_json)['result']['status'] in (PublicationStatus.REVIEWING, PublicationStatus.SCHEDULED):
                raise JournalConflict('manual failure conflicts with an unacknowledged receipt')
            self._retain_file_digests(state)
            state['phase']=PublicationPhase.SETTLED
            state['scene_resolution']={key:original[key] for key in ('attempt_id','result_hash','scene_resolved','resolved_status')}
            if not row.report_pending:
                state.pop('input',None)
            self._write(session,row,state,checkpoint_status=PublicationCheckpointStatus.SETTLED,
                task_payload_json=row.task_payload_json if row.report_pending else None)

    @retry_write
    def settle(self, identity: ExecutionIdentity, result_hash: str, *, task_status: str):
        if task_status not in PUBLICATION_SETTLED_STATUSES:
            raise JournalConflict('Cloud has not resolved this execution')
        with self.database.session.begin() as session:
            row,state=self._state(session,identity)
            if not state.get('result_hash') or state['result_hash']!=result_hash or row.report_pending:
                raise JournalConflict('result must be durably acknowledged before resolution')
            self._retain_file_digests(state)
            state['phase']=PublicationPhase.SETTLED
            state['resolved_status']=task_status
            state.pop('input',None)
            self._write(session,row,state,checkpoint_status=PublicationCheckpointStatus.SETTLED,task_payload_json=None)


class PublicationClaimStore:
    def __init__(self, database: Database):
        self.database = database

    @staticmethod
    def _key(cloud_env: str, user_id: str) -> str:
        if cloud_env not in CLOUD_ENVS:
            raise ValueError('explicit Cloud environment required')
        if (not isinstance(user_id,str) or not user_id.isascii() or not user_id.isdecimal()
                or str(int(user_id))!=user_id or not 0<int(user_id)<2**64):
            raise ValueError('canonical owner identity required')
        return f'publication.claim.{cloud_env}.{user_id}'

    def pending(self, cloud_env: str, user_id: str, *, manual_scope=None) -> str:
        key = self._request_key(cloud_env, user_id, manual_scope)
        with self.database.session.begin() as session:
            self.database.insert_if_absent(session, AgentMetadata, dict(key=key,value=str(uuid.uuid4()),updated_at=utc_now_iso()))
            return session.get(AgentMetadata,key).value

    def _request_key(self, cloud_env, user_id, manual_scope):
        key = self._key(cloud_env, user_id)
        if manual_scope is None:
            return key
        task_id, revision = manual_scope
        return f'{key}.manual.{task_id}.{revision}'

    def pending_manual(self, cloud_env, user_id):
        prefix = self._key(cloud_env, user_id) + '.manual.'
        with self.database.session() as session:
            rows = session.scalars(select(AgentMetadata).where(AgentMetadata.key.startswith(prefix)))
            return [(tuple(row.key.removeprefix(prefix).split('.')), row.value) for row in rows]

    def acknowledge(self, cloud_env: str, user_id: str, request_key: str, *, manual_scope=None):
        with self.database.session.begin() as session:
            session.execute(delete(AgentMetadata).where(AgentMetadata.key==self._request_key(cloud_env,user_id,manual_scope),AgentMetadata.value==request_key))
