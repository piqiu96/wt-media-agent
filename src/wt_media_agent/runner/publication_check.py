"""Durable original-check recovery. No retry authorizes a second browser open."""
from __future__ import annotations
import logging
from datetime import timezone
from contextlib import contextmanager, nullcontext
from pathlib import Path
from threading import Lock
from typing import Mapping
from wt_media_agent.platforms.publication_check import PublicationCheckError, PublicationReference, PublicWorkObservation, PublicationCheckControl
from wt_media_agent.drivers.browser.session import BrowserSession, ProfileReadSession, ProfileWindowOccupied
from wt_media_agent.runtime.constants import PlatformId
from wt_media_agent.runtime.profile_operation import ProfileOperationBusy
from wt_media_agent.storage.publication_check import PublicationCheckStore
from wt_media_agent.storage.publication import publication_content
from wt_media_agent.clients.cloud.errors import CloudError, CloudUnavailableError, StaleAttemptError

logger = logging.getLogger(__name__)

def _identity(value):
    return isinstance(value, str) and value.isascii() and value.isdecimal() and str(int(value)) == value and 0 < int(value) < 2**64

class PublicationCheckJob:
    def __init__(self, cloud, bitbrowser, journal, checker_factory, *, cloud_env, capacity=None, records=None, admission_guard=None, session_cache=None, task_logs=None):
        self.cloud = cloud
        self.session_cache = session_cache
        self.task_logs = task_logs
        self.bitbrowser = bitbrowser
        self.profile_operations = journal.profile_operations
        self.publication_occupied = journal.profile_operations.occupied
        self.checker_factory = checker_factory
        self.records = records if records is not None else PublicationCheckStore(journal.database)
        self.cloud_env = cloud_env
        self.capacity = capacity or {'automatic_slots': 1, 'window_slots': 1}
        self._lock = Lock()
        self.admission_guard = admission_guard

    def _claim_identity(self, claim, user):
        if not isinstance(claim, Mapping):
            raise ValueError('invalid publication check claim')
        task, attempt = claim.get('task', {}), claim.get('attempt', {})
        if not isinstance(task, Mapping) or not isinstance(attempt, Mapping):
            raise ValueError('invalid publication check task or attempt')
        source = attempt.get('input_snapshot', {})
        if not isinstance(source, Mapping):
            raise ValueError('invalid original publication check input')
        identities = (task.get('id'), attempt.get('id'), attempt.get('profile_id'),
                      source.get('profile_id'), claim.get('generation'), claim.get('expected_revision'))
        if (not all(_identity(value) for value in identities)
                or task.get('operator_id') != user or attempt.get('executor_user_id') != user
                or attempt.get('publication_id') != task['id'] or task.get('current_attempt_id') != attempt['id']
                or task.get('status') not in ('reviewing', 'scheduled') or task.get('platform') not in (PlatformId.BAIDU, PlatformId.BILIBILI) or source.get('platform', PlatformId.BAIDU) != task.get('platform')
                or task.get('revision') != claim['expected_revision']
                or attempt['profile_id'] != source['profile_id']
                or not isinstance(source.get('platform_uid'), str) or not source['platform_uid']
                or source.get('platform_uid') != task.get('platform_account_uid')
                or not isinstance(task.get('platform_submission_id'), str)
                or not 0 < len(task['platform_submission_id']) <= 255
                or not task['platform_submission_id'].isascii() or not task['platform_submission_id'].isdecimal()
                or task['platform_submission_id'][0] == '0'
                or not isinstance(source.get('bit_profile_id'), str) or not source['bit_profile_id']
                or not isinstance(source.get('bit_main_user_id'), str) or not source['bit_main_user_id']
                or not isinstance(source.get('content'), Mapping)):
            raise ValueError('publication check differs from original owner or attempt')
        return task, attempt, source

    def _change(self, user, state, phase, **values):
        return self.records.transition(self.cloud_env, user, state['request_key'], state['phase'], phase, **values)

    def _safe_claim(self, claim, user):
        task, attempt, source = self._claim_identity(claim, user)
        if not _identity(claim.get('reservation_id')) or claim.get('reservation_state') != 'active':
            raise ValueError('original check reservation required')
        capabilities = {key: True for key in ('window_free_check', 'platform_cover_supported', 'baidu_untouched_publication') if claim.get(key) is True}
        safe_source = {key: source[key] for key in ('profile_id', 'bit_profile_id', 'bit_main_user_id', 'platform_uid')}
        safe_source['content'] = publication_content(task['platform'], dict(source['content']))
        if task['platform'] == PlatformId.BILIBILI:
            safe_source['platform'] = PlatformId.BILIBILI
        return dict(reservation_id=claim['reservation_id'], reservation_state='active', generation=claim['generation'],
            expected_revision=claim['expected_revision'], browser_fallback_allowed=claim.get('browser_fallback_allowed', False),
            task={key: task.get(key) for key in ('id', 'operator_id', 'status', 'platform', 'revision', 'current_attempt_id',
                'platform_account_uid', 'platform_submission_id', 'target_url', 'media_account_id', 'check_requested_at')},
            attempt={**{key: attempt[key] for key in ('id', 'publication_id', 'executor_user_id', 'profile_id')}, 'input_snapshot': safe_source}, **capabilities)

    @staticmethod
    def _ack_matches(ack, claim):
        return isinstance(ack, Mapping) and ack.get('released') is True and all(ack.get(key) == value for key, value in {
            'publication_id': claim['task']['id'], 'attempt_id': claim['attempt']['id'],
            'generation': claim['generation'], 'reservation_id': claim['reservation_id']}.items())

    @staticmethod
    def _release(claim, disposition):
        return dict(release_only=True, reservation_id=claim['reservation_id'], attempt_id=claim['attempt']['id'],
            generation=claim['generation'], profile_disposition=disposition)

    def _settle_unreceived(self, token, user, state):
        ack = self.cloud.settle_unreceived_publication_check(token, state['request_key'])
        cancelled = (isinstance(ack, Mapping) and ack.get('reservation_state') == 'cancelled'
                     and ack.get('request_key') == state['request_key'])
        released = (isinstance(ack, Mapping) and ack.get('reservation_state') == 'released' and ack.get('released') is True
                    and all(_identity(ack.get(key)) for key in ('publication_id', 'attempt_id', 'generation', 'reservation_id')))
        if not cancelled and not released:
            raise ValueError('unreceived check settlement has no terminal acknowledgement')
        self._change(user, state, 'settled')

    def _flush(self, token, user, state, current):
        claim, packet = state['claim'], state['packet']
        if not packet.get('release_only') and not current():
            packet = self._release(claim, packet['profile_disposition'])
            if not self._change(user, state, 'packet', packet=packet):
                return
        try:
            ack = (self.cloud.release_publication_check(token, claim['task']['id'], packet) if packet.get('release_only')
                   else self.cloud.observe_publication(token, claim['task']['id'], packet))
        except CloudError as error:
            if packet.get('release_only') or not (isinstance(error, StaleAttemptError) or error.code == 'publication_conflict'):
                raise
            release = self._release(claim, packet['profile_disposition'])
            self._change(user, state, 'packet', packet=release)
            return
        if not self._ack_matches(ack, claim):
            raise ValueError('original check settlement acknowledgement differs')
        if self.task_logs is not None and not packet.get('release_only'):
            self.task_logs.append(user, claim['task']['id'], claim['attempt']['id'],
                                  'Cloud 已确认核验结果', label=f"核验 #{claim['generation']}")
        self._change(user, state, 'settled')

    def _claim(self, token, state, *, recovery_only=False):
        options = {'window_free': True} if state.get('window_free') else {}
        if recovery_only:
            options['recovery_only'] = True
        return self.cloud.claim_publication_check(token, state['request_key'], capacity=state['capacity'], **options)

    def tick(self, token, user, *, current, recovery_only=False):
        if not self._lock.acquire(blocking=False):
            return
        try:
            state = self.records.get(self.cloud_env, user)
            # Window-free recovery is independent of real session validity.
            # It cannot revalidate an active grant, read a platform or close a scene.
            if recovery_only and (state is None or state['phase'] not in {'claiming', 'settling', 'packet'}):
                return
            if state and state['phase'] != 'settled':
                if state['phase'] == 'claiming':
                    if not self._change(user, state, 'settling'):
                        return
                    state = self.records.get(self.cloud_env, user)
                if state['phase'] == 'settling':
                    return self._settle_unreceived(token, user, state)
                if state['phase'] == 'packet':
                    return self._flush(token, user, state, current)
                if state['phase'] == 'active' and current():
                    try:
                        replay = self._claim(token, state, recovery_only=True)
                    except CloudError:
                        # A current same-owner replacement session can only settle this
                        # never-opened local reservation, not inherit the old work grant.
                        return self._read(token, user, state, lambda: False)
                    if replay and replay.get('reservation_state') == 'released':
                        if not self._ack_matches(replay, state['claim']):
                            raise ValueError('replayed check acknowledgement differs')
                        self._change(user, state, 'settled')
                        return
                    try:
                        original = self._safe_claim(replay, user)
                    except (ValueError, TypeError, AttributeError):
                        original = None
                    if original != state['claim']:
                        return self._read(token, user, state, lambda: False)
                    return self._read(token, user, state, current, api_first=replay.get('independent_profile_read') is True)
                return self._read(token, user, state, current)
            if not current():
                return
            failure = None
            accepted = False
            settling = False
            # Only admission and durable acceptance share the machine-wide window barrier.
            # Existing recovery above must never wait for capacity to become available.
            window_free = self.cloud.supports_window_free_checks() is True
            guard = self.admission_guard() if not window_free and self.admission_guard is not None else nullcontext(True)
            with guard as admitted:
                if not admitted or not current():
                    return
                state = self.records.begin(self.cloud_env, user, self.capacity, window_free=window_free)
                if state['phase'] != 'claiming':
                    return
                try:
                    claim = self._claim(token, state)
                except Exception as error:
                    failure = error
                    settling = self._change(user, state, 'settling')
                else:
                    if claim is None:
                        self._change(user, state, 'settled')
                        return
                    if claim.get('reservation_state') in {'released', 'cancelled'}:
                        settling = self._change(user, state, 'settling')
                    else:
                        safe = self._safe_claim(claim, user)
                        accepted = self._change(user, state, 'active', claim=safe)
                        if not accepted:
                            settling = self._change(user, state, 'settling')
            if settling:
                self._settle_unreceived(token, user, self.records.get(self.cloud_env, user))
            if failure is not None:
                raise failure
            if accepted:
                return self._read(token, user, self.records.get(self.cloud_env, user), current,
                    api_first=claim.get('independent_profile_read') is True)
        finally:
            self._lock.release()

    def _progress(self, token, claim, stage, *, required=False):
        task_id = claim['task']['id']
        logger.info('publication check task_id=%s generation=%s stage=%s', task_id, claim['generation'], stage)
        try:
            self.cloud.report_publication_check_progress(token, task_id, claim['reservation_id'], claim['generation'], stage)
        except (CloudError, CloudUnavailableError):
            if required:
                raise
            logger.info('publication check progress unavailable task_id=%s stage=%s', task_id, stage)

    def _read(self, token, user, state, current, *, api_first=False):
        claim = state['claim']
        task, attempt, source = self._claim_identity(claim, user)
        profile_id = source['bit_profile_id']
        window_free = claim.get('window_free_check') is True
        api_first = api_first or window_free
        label = ('人工核验' if task.get('check_requested_at') else '原稿核验') + f" #{claim['generation']}"

        def task_log(message, level='INFO'):
            if self.task_logs is not None:
                self.task_logs.append(user, task['id'], attempt['id'], message, level=level, label=label)

        callbacks = dict(log=task_log)
        if self.session_cache is not None and task.get('media_account_id'):
            scope = self.session_cache.scope(user, task['platform'], task['media_account_id'], profile_id)

            def load_session():
                try:
                    return self.session_cache.load(scope)
                except Exception as error:
                    task_log(f'本机登录态读取失败：{type(error).__name__}', 'WARN')
                    return None

            def cache_action(action, value):
                if current():
                    try:
                        action(scope, value)
                    except Exception as error:
                        task_log(f'本机登录态更新失败：{type(error).__name__}', 'WARN')

            callbacks.update(load_session=load_session,
                             confirm_session=lambda value: cache_action(self.session_cache.verify, value),
                             discard_session=lambda value: cache_action(self.session_cache.discard, value),
                             save_session=lambda value: cache_action(self.session_cache.save, value))
        recovering_scene = state['phase'] == 'possible_open'
        recovering_reservation = state['phase'] == 'browser_reserved'
        def before_open():
            if not current() or not self._change(user, state, 'possible_open'):
                raise PublicationCheckError('original check cannot open')
            state['phase'] = 'possible_open'
        def opened(endpoint):
            BrowserSession(endpoint)  # Validate a local, credential-free endpoint before persistence.
            if not self._change(user, state, 'possible_open', endpoint=endpoint):
                raise PublicationCheckError('original check endpoint could not be recorded')
            state['endpoint'] = endpoint
        resources = ProfileReadSession(self.bitbrowser, profile_id, before_open=before_open, opened=opened, api_first=api_first,
                                       reuse_existing=window_free or (claim.get('baidu_untouched_publication') is True and task['platform'] == PlatformId.BAIDU), protect_owned=window_free)

        own = (self.records._key(self.cloud_env, user), state['request_key'])

        def profile_busy():
            return self.publication_occupied(profile_id) or self.records.profile_occupied(profile_id, exclude=own)

        @contextmanager
        def browser():
            guard = self.profile_operations.registration(profile_id) if window_free else nullcontext()
            with guard:
                if window_free:
                    # The API branch never enters either of these admission checks.
                    admission = self.admission_guard() if self.admission_guard else nullcontext(True)
                    with admission as admitted:
                        if not admitted:
                            raise PublicationCheckError('本机窗口容量已满')
                        if profile_busy():
                            raise ProfileWindowOccupied('原账号窗口正被另一项任务使用')
                        self._verify_profile(profile_id, source['bit_main_user_id'])
                        if not current() or not self._change(user, state, 'browser_reserved'):
                            raise PublicationCheckError('原稿核验授权已变化')
                        state['phase'] = 'browser_reserved'
                        self._progress(token, claim, 'browser', required=True)
                elif api_first:
                    self._progress(token, claim, 'browser')
                task_log('使用原账号窗口进行核验')
                with resources.browser() as endpoint:
                    yield endpoint

        observation = PublicWorkObservation('uncertain', '暂未完成指定稿件核验', '本轮未上传或投稿，保留原结果')
        disposition = 'not_opened'
        try:
            guard = self.profile_operations.registration(profile_id) if not window_free or recovering_scene else nullcontext()
            with guard:
                if (not window_free or recovering_scene) and profile_busy():
                    return
                actual = self.records.get(self.cloud_env, user)
                if actual != state:
                    return
                if recovering_scene:
                    self._verify_profile(profile_id, source['bit_main_user_id'])
                    if not current():
                        return
                    # Never open again. A missing original endpoint cannot prove socket closure.
                    options = {'owned_only': True} if window_free else {}
                    if not state.get('endpoint') or self.bitbrowser.close_profile_verified(profile_id, state['endpoint'], **options) is not True:
                        return
                    resources.closed = True
                    resources.browser_used = True
                    disposition = 'closed'
                elif not current() or state['phase'] == 'browser_reserved':
                    if api_first or self.cloud.supports_independent_profile_read() is True:
                        disposition = 'untouched'
                    else:
                        self._verify_profile(profile_id, source['bit_main_user_id'])
                        if self.bitbrowser.is_profile_closed(profile_id) is not True:
                            return
                        resources.closed = True
                else:
                    if not api_first:
                        self._verify_profile(profile_id, source['bit_main_user_id'])
                    reference = PublicationReference(source['platform_uid'], task['platform_submission_id'], dict(source['content']), task.get('target_url') or '')
                    task_log('开始本机 API 核验原稿')
                    if api_first:
                        self._progress(token, claim, 'api')
                    try:
                        if api_first and not window_free:
                            self._verify_profile(profile_id, source['bit_main_user_id'])
                        with resources:
                            observation = self.checker_factory(task['platform'])().check(reference, PublicationCheckControl(
                                current=current, browser_fallback_allowed=claim['browser_fallback_allowed'],
                                read_environment=resources.read_environment, browser=browser, **callbacks))
                    except Exception as error:
                        if not api_first or not current() or not (resources.untouched or resources.closed):
                            raise
                        occupied = isinstance(error, ProfileWindowOccupied)
                        reason = (str(error) if window_free and type(error) in (ProfileWindowOccupied, PublicationCheckError)
                                  and str(error) in ('本机窗口容量已满', '原账号窗口正被另一项任务使用', '原稿核验授权已变化')
                                  else '')
                        if isinstance(error, ProfileOperationBusy):
                            reason = '原账号窗口正被另一项任务使用'
                        if isinstance(error, CloudError) and error.code in {'publication_capacity_wait', 'publication_profile_use_conflict'}:
                            reason = '本机窗口容量已满' if error.code == 'publication_capacity_wait' else '原账号窗口正被另一项任务使用'
                        task_log(reason or ('当前窗口正在使用，无法安全复用' if occupied else f'核验阻塞：{type(error).__name__}'), 'ERROR')
                        logger.info('publication check blocked task_id=%s error_type=%s', task['id'], type(error).__name__)
                        observation = PublicWorkObservation('uncertain',
                            f'{reason}，稍后继续核验' if reason in ('本机窗口容量已满', '原账号窗口正被另一项任务使用') else '原账号窗口已打开，请关闭窗口后点击人工检验' if occupied
                            else '原稿核验未完成，请检查原账号登录状态和本机连接后点击人工检验',
                            '本轮未取得原稿的完整核验依据，保留平台审核中状态',
                            lookup_result='' if reason in ('本机窗口容量已满', '原账号窗口正被另一项任务使用') else 'blocked')
                    if resources.browser_used:
                        disposition = 'closed'
                    if resources.untouched:
                        disposition = 'untouched'
                        if (observation.conclusion == 'published' and task['platform'] == PlatformId.BAIDU
                                and not window_free and claim.get('baidu_untouched_publication') is not True):
                            observation = PublicWorkObservation('uncertain', '请升级云端后重新核验原稿',
                                '当前云端无法接收未开窗的已发布回执', lookup_result='blocked')
                if not resources.closed and disposition != 'untouched':
                    task_log('等待确认本轮核验窗口已关闭', 'WARN')
                    if api_first and current():
                        self._progress(token, claim, 'close')
                    return
                packet = self._release(claim, disposition)
                if current() and not recovering_scene and not recovering_reservation:
                    task_log({'published': '已确认原稿公开', 'reviewing': '平台仍在审核'}.get(observation.conclusion, '原稿核验未完成'),
                             'WARN' if observation.conclusion == 'uncertain' else 'INFO')
                    packet = self._observation(claim, source, observation, disposition, resources.browser_used, api_first=api_first)
                if self._change(user, state, 'packet', packet=packet):
                    state.update(phase='packet', packet=packet)
                    if api_first and not packet.get('release_only'):
                        self._progress(token, claim, 'report')
                    task_log('正在回报原稿核验结果')
                    self._flush(token, user, state, current)
        except Exception as error:
            # Retain the original reservation on any unproven close/read/transport failure.
            location = error.__traceback__
            failure_path = []
            while location:
                code = location.tb_frame.f_code
                if 'wt_media_agent' in Path(code.co_filename).parts:
                    failure_path.append(f'{Path(code.co_filename).name}:{code.co_name}:{location.tb_lineno}')
                if location.tb_next is None:
                    break
                location = location.tb_next
            if api_first and state['phase'] == 'possible_open' and current():
                self._progress(token, claim, 'close')
            task_log(f'核验暂未完成：{type(error).__name__}', 'WARN')
            logger.info('publication check deferred task_id=%s error_type=%s failure_site=%s:%s:%s failure_path=%s',
                task['id'], type(error).__name__, Path(location.tb_frame.f_code.co_filename).name,
                location.tb_frame.f_code.co_name, location.tb_lineno, '>'.join(failure_path))

    def _verify_profile(self, profile_id, main_user_id):
        profiles = self.bitbrowser.scan_profiles().profiles
        matches = [p for p in profiles if p.bit_profile_id == profile_id and p.main_user_id == main_user_id]
        if len(matches) != 1:
            raise PublicationCheckError('original BitBrowser Profile identity differs')

    @staticmethod
    def _observation(claim, source, observation, disposition, browser_used, *, api_first=False):
        if not isinstance(observation, PublicWorkObservation) or observation.conclusion not in {'uncertain', 'reviewing', 'published'}:
            raise PublicationCheckError('unsupported public observation')
        public = observation.conclusion == 'published'
        value = {'attempt_id': claim['attempt']['id'], 'expected_revision': claim['expected_revision'],
            'conclusion': observation.conclusion, 'evidence': {
                'platform_uid': source['platform_uid'], 'reason': observation.reason, 'basis': observation.basis,
                'scene_closed': disposition != 'untouched', 'work_matched': observation.conclusion in {'reviewing', 'published'},
                'publicly_accessible': public, 'no_publishable_work': False}}
        if observation.conclusion in {'reviewing', 'published'}:
            value.update(platform_submission_id=observation.submission_id, target_url=observation.target_url)
        if public:
            if observation.published_at is None:
                raise PublicationCheckError('public check has no platform publication time')
            value.update(platform_work_id=observation.work_id, work_url=observation.work_url,
                published_at=observation.published_at.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z'))
        if public and claim.get('platform_cover_supported') is True and observation.platform_cover_url:
            value['platform_cover_url'] = observation.platform_cover_url
        packet = dict(reservation_id=claim['reservation_id'], generation=claim['generation'], observation=value, profile_disposition=disposition)
        if observation.lookup_result:
            packet['lookup_result'] = observation.lookup_result
        if api_first and observation.lookup_result == 'blocked' and not observation.retryable:
            packet['retryable'] = False
        if browser_used:
            packet['browser_used'] = True
        return packet
