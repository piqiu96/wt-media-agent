"""A fresh owner-bound publication, with durable barriers and original-packet recovery."""
from __future__ import annotations

import logging
import re
from contextlib import nullcontext
from pathlib import Path
from threading import Event, Thread, RLock

from wt_media_agent.runtime.constants import (
    DEFAULT_PUBLICATION_HEARTBEAT_SECONDS,
    PUBLICATION_RESOLVED_STATUSES,
    PUBLICATION_INPUT_CHANGED,
    PUBLICATION_NOT_SUBMITTED,
    PUBLICATION_RESULT_UNCERTAIN,
    PUBLICATION_RESULT_UNCERTAIN_MESSAGE,
    PublicationPhase,
    PublicationReport,
    PublicationStage,
    PublicationStatus,
    PlatformId,
    PublishMethod,
)
from wt_media_agent.drivers.browser.bitbrowser.errors import BitBrowserProfileOpenUnconfirmed
from wt_media_agent.clients.cloud.errors import CloudError, CloudUnavailableError
from wt_media_agent.runner.publication_preparation import CloudExecutionStopped
from wt_media_agent.platforms.registry import capture_verified_session
from wt_media_agent.drivers.browser.session import BrowserSession
from wt_media_agent.services.files.verified_download import ResourceVerificationError
from wt_media_agent.storage.publication import JournalConflict, publication_file_evidence
from wt_media_agent.platforms.baidu.publisher import validate_schedule_window as validate_baidu_schedule_window
from wt_media_agent.platforms.publish import (
    ExistingPublicationDraft, PublicationAccountActionRequired, PublicationCoverPreviewUnavailable,
    PublicationScheduleUnavailable, PublicationTagRejected, PublishControl, PublishPayload, parse_scheduled_publish_at,
)

logger = logging.getLogger(__name__)


def _browser_error_kind(error):
    message = str(error)
    network = re.search(r"net::ERR_[A-Z_]+\b", message)
    if network:
        return network.group(0)
    # Fixed categories only: Playwright call logs can contain user content,
    # private browser endpoints and credentials.
    for marker, kind in (
        ('strict mode violation', 'multiple_controls'),
        ('intercepts pointer events', 'pointer_intercepted'),
        ('not a checkbox or radio button', 'not_checkbox'),
        ('not visible', 'not_visible'),
        ('not enabled', 'not_enabled'),
        ('not stable', 'not_stable'),
        ('has been closed', 'closed'),
    ):
        if marker in message:
            return kind
    return 'timeout' if type(error).__name__ == 'TimeoutError' else 'unknown'


class PublicationJob:
    def __init__(self, preparation, bitbrowser, platform_factory, *, heartbeat_interval=DEFAULT_PUBLICATION_HEARTBEAT_SECONDS, cache_cleanup=None, capacity=None, session_cache=None, task_logs=None):
        self.cache_cleanup = cache_cleanup
        self.session_cache = session_cache
        self.task_logs = task_logs
        self.preparation = preparation
        self.cloud = preparation.cloud
        self.journal = preparation.journal
        self.bitbrowser = bitbrowser
        self.platform_factory = platform_factory
        self.heartbeat_interval = heartbeat_interval
        self._human_lock = RLock()
        self._human = {}
        self.automatic_admission = None
        self.capacity = capacity or {'automatic_slots':5,'window_slots':10}

    def _human_key(self, user_id, task_id, attempt_id):
        return (self.preparation.cloud_env, user_id, task_id, attempt_id)

    def handle_human_action(self, token, user_id, task_id, attempt_id, revision, *, resume):
        identity_key = self._human_key(user_id, task_id, attempt_id)
        with self._human_lock:
            scene = self._human.get(identity_key)
        if scene is None:
            raise JournalConflict('original live human scene is unavailable')
        # No network calls under the shared scene registry lock.
        with scene['action_lock']:
            identity = scene['identity']
            if (not scene['active'] or scene['token'] != token or not scene['current']()
                    or self.journal.get(identity)['phase'] not in {PublicationPhase.CLAIMED, PublicationPhase.PREPARED}):
                raise JournalConflict('original live human scene is unavailable')
            confirmation = scene.get('confirmation')
            if resume and confirmation is not None and confirmation['revision'] == revision:
                return dict(confirmation['result'])
            if not scene['parked'] or scene['resume'].is_set():
                raise JournalConflict('original live human scene is unavailable')
            gate = self.automatic_admission
            admission = gate.resume(identity) if resume and gate is not None else nullcontext(True)
            with admission as admitted:
                if not admitted:
                    raise JournalConflict('automatic publication capacity is busy')
                with self.preparation.reporting(identity):
                    feedback = self.cloud.publication_human(
                        token, task_id, attempt_id, revision, resume=resume, capacity=self.capacity,
                    )
                expected = PublicationStatus.RUNNING if resume else PublicationStatus.AWAITING_HUMAN
                if (feedback.get('attempt_id') != attempt_id or feedback.get('stop_requested') is not False
                        or feedback.get('allow_submit') is not False or feedback.get('task_status') != expected
                        or feedback.get('scene_parked') is not (False if resume else True) or not scene['current']()):
                    raise JournalConflict('Cloud did not confirm the original scene')
                result = {'attempt_id': attempt_id, 'status': expected}
                if resume:
                    scene['confirmation'] = {'revision': revision, 'result': result}
                    scene['parked'] = False
                scene['resume' if resume else 'show'].set()
                return dict(result)

    def run(self, token, claim, identity, *, current=lambda: True):
        if self.journal.get(identity)['phase'] != PublicationPhase.CLAIMED:
            raise JournalConflict('recovered attempts cannot enter the browser')
        done, stopped = Event(), Event()
        prepared = None
        stop_reason = ""
        preparation_message = ""
        receipt = {}
        receipt_status = PublicationStatus.REVIEWING
        submission_denied = False
        open_unconfirmed = False
        last_activity = None
        source = claim['attempt']['input_snapshot']
        manual = source.get('auto_submit') is False
        manual_packet = None
        manual_monitor = Event()
        manual_authorized = False
        incomplete_fields = []
        evidence = publication_file_evidence(source)
        evidence['bit_profile_id'] = identity.bit_profile_id

        def task_log(message, level='INFO'):
            if self.task_logs is not None:
                self.task_logs.append(identity.user_id, identity.task_id, identity.attempt_id, message,
                                      level=level, label=f"第 {claim['attempt'].get('attempt_no') or identity.attempt_id} 次执行")

        def tag_skipped(position):
            task_log(f'B站未接受第{position}个标签，已跳过。', 'WARN')

        def observe_manual_receipt(receipt):
            observation = {'id': receipt.id, 'scheduled_unix': receipt.scheduled_unix} if receipt else None
            if self.journal.observe_manual_receipt(identity, observation):
                task_log(f'已收到平台投稿回执 {receipt.id}，请核对后关闭原窗口。')

        def manual_ready():
            task_log(manual_packet['result']['error_message'], 'WARN' if incomplete_fields else 'INFO')
            manual_monitor.set()

        task_log('开始执行发布任务')

        def progress(stage, seq, **extra):
            nonlocal stop_reason
            task_log({PublicationStage.PREPARING: '准备发布资源', PublicationStage.AWAITING_HUMAN: '等待人工处理',
                      PublicationStage.SUBMITTING: '准备将原窗口交给人工' if manual else '向平台提交原稿'}.get(stage, str(stage)))
            feedback = self.cloud.report_publication(token, identity.task_id, PublicationReport.REPORT,
                dict(evidence, attempt_id=identity.attempt_id, report_seq=seq, stage=stage, **extra))
            if feedback.get('stop_reason') == PUBLICATION_INPUT_CHANGED:
                stop_reason = PUBLICATION_INPUT_CHANGED
            return feedback

        def should_stop():
            return stopped.is_set() or not current()

        def report_activity(activity, *, resumed=False):
            nonlocal last_activity, stop_reason
            if activity is None or (activity == last_activity and not resumed):
                return
            if should_stop():
                raise JournalConflict('execution is no longer current')
            last_activity = activity
            if activity == 'upload_video':
                task_log('开始向平台上传成片')
            elif activity == 'fill_form':
                task_log('开始填写发布信息')
            try:
                with self.preparation.reporting(identity):
                    seq = self.journal.reserve_report(identity)
                    feedback = self.cloud.report_publication(token, identity.task_id, PublicationReport.REPORT,
                        {'attempt_id': identity.attempt_id, 'report_seq': seq, 'activity': activity})
            except (CloudError, CloudUnavailableError):
                # A display-only report may fail independently of execution authorization.
                return
            if feedback.get('stop_requested') is True:
                stop_reason = feedback.get('stop_reason') or stop_reason
                raise JournalConflict('Cloud stopped the execution')

        def on_prepared():
            nonlocal stop_reason
            task_log('发布账号校验通过')
            if not manual and claim['task']['platform'] == PlatformId.BAIDU:
                validate_baidu_schedule_window(scheduled)
            feedback = self.preparation.mark_ready(token, identity)
            if feedback.get('stop_reason') == PUBLICATION_INPUT_CHANGED:
                stop_reason = PUBLICATION_INPUT_CHANGED
            if feedback.get('stop_requested') is not False:
                raise JournalConflict('Cloud stopped the upload')

        def wait_for_human(show):
            if should_stop() or self.journal.get(identity)['phase'] not in {PublicationPhase.CLAIMED,PublicationPhase.PREPARED}:
                raise JournalConflict('human continuation is unavailable after submission')
            identity_key = self._human_key(identity.user_id, identity.task_id, identity.attempt_id)
            scene = {'token':token,'identity':identity,'current':lambda:not should_stop(),
                     'show':Event(),'resume':Event(),'parked':False,'active':True,'action_lock':RLock()}
            # This is the original execution thread at its stopped pre-submit wait point.
            with self._human_lock:
                if identity_key in self._human:
                    raise JournalConflict('this original scene is already registered')
                self._human[identity_key] = scene
            try:
                with self.preparation.reporting(identity):
                    feedback = progress(PublicationStage.AWAITING_HUMAN, self.journal.reserve_report(identity), scene_parked=True)
                if feedback.get('stop_requested') is not False or feedback.get('scene_parked') is not True:
                    raise JournalConflict('Cloud did not confirm reliable scene parking')
                with scene['action_lock']:
                    if should_stop():
                        raise JournalConflict('original human scene stopped')
                    gate = self.automatic_admission
                    if gate is not None:
                        gate.park(identity)
                    scene['parked'] = True
                while not scene['resume'].wait(.1):
                    if should_stop():
                        raise JournalConflict('original human scene stopped')
                    if scene['show'].is_set():
                        scene['show'].clear()
                        show()  # Only the original browser thread touches Playwright.
                if should_stop():
                    raise JournalConflict('original human scene stopped')
                report_activity(last_activity, resumed=True)
            finally:
                with scene['action_lock']:
                    scene['active'] = False
                    scene.pop('confirmation', None)
                    with self._human_lock:
                        if self._human.get(identity_key) is scene:
                            del self._human[identity_key]

        def before_submit():
            nonlocal submission_denied, manual_packet, manual_authorized
            with self.preparation.reporting(identity):
                seq = self.journal.advance(identity, PublicationPhase.SUBMITTING)
                feedback = progress(PublicationStage.SUBMITTING, seq)
                if manual:
                    allowed = (feedback.get('allow_manual_handoff') is True
                               and feedback.get('allow_submit') is False
                               and feedback.get('stop_requested') is False)
                    submission_denied = not allowed and feedback.get('stop_requested') is True
                    if not allowed or should_stop():
                        raise JournalConflict('no fresh manual handoff permission')
                    message = '视频已上传，请在原窗口核对并手动投稿，完成后关闭窗口。未自动取得回执时请补录。'
                    if incomplete_fields:
                        fields = '、'.join(incomplete_fields)
                        message = f'视频已上传。请在原窗口处理{fields}，核对后手动投稿并关闭窗口。未自动取得回执时请补录。'
                    result = {
                        'status': PublicationStatus.UNCERTAIN,
                        'error_code': 'MANUAL_SUBMISSION_PENDING',
                        'error_message': message,
                        'evidence': dict(evidence, scene_closed=False),
                    }
                    BrowserSession(prepared.endpoint)
                    done.set()
                    manual_packet = self.journal.save_result(identity, result,
                        report_seq=seq + 1)
                    acknowledgement = self._send_result(token, identity, manual_packet)
                    if not acknowledgement or acknowledgement.get('task_status') != PublicationStatus.UNCERTAIN:
                        raise JournalConflict('Cloud did not confirm the manual handoff result')
                    manual_authorized = True
                    return
                submission_denied = feedback.get('allow_submit') is False and feedback.get('stop_requested') is True
                if feedback.get('allow_submit') is not True or feedback.get('stop_requested') is not False:
                    raise JournalConflict('no fresh submit permission')
                self.journal.advance(identity, PublicationPhase.CLICK_STARTED)

        def heartbeat():
            while not done.wait(self.heartbeat_interval):
                if not current():
                    stopped.set()
                    return
                try:
                    with self.preparation.reporting(identity):
                        if done.is_set():
                            return
                        seq = self.journal.reserve_report(identity, keepalive=True)
                        feedback = self.cloud.report_publication(token, identity.task_id, PublicationReport.REPORT,
                            {'attempt_id': identity.attempt_id, 'report_seq': seq})
                    if feedback.get('stop_requested') is not False:
                        stopped.set()
                except Exception:
                    stopped.set()  # A missing response never grants a new action.

        pulse = None
        try:
            if should_stop():
                raise JournalConflict('execution credentials changed')
            with self.preparation.reporting(identity):
                feedback = progress(PublicationStage.PREPARING, self.journal.reserve_report(identity))
            if feedback.get('stop_requested') is not False:
                raise JournalConflict('Cloud stopped the preparation')
            pulse = Thread(target=heartbeat, name='publication-heartbeat', daemon=True)
            pulse.start()
            scheduled = parse_scheduled_publish_at(source.get('scheduled_publish_at'))
            if scheduled is not None:
                receipt_status = PublicationStatus.SCHEDULED
                if not manual and claim['task']['platform'] == PlatformId.BAIDU:
                    validate_baidu_schedule_window(scheduled)
            # Reject unsupported platforms before resource preparation opens a Profile.
            publisher_factory = self.platform_factory(claim['task']['platform'])
            prepared = self.preparation.prepare(token, claim, identity, current=lambda: not should_stop(),
                                                on_activity=report_activity,
                                                **({'task_log': task_log} if self.task_logs is not None else {}))
            self.preparation.consume_prepared(prepared)
            if should_stop():
                raise JournalConflict('execution is no longer current')
            publish_method = getattr(prepared, 'publish_method', PublishMethod.BROWSER)
            prepared_env = getattr(prepared, 'environment', None)
            if publish_method == PublishMethod.API and prepared_env is not None:
                publisher = publisher_factory(prepared.endpoint, environment=prepared_env)
            else:
                publish_method = PublishMethod.BROWSER
                publisher = publisher_factory(prepared.endpoint)
            replace_draft=self.journal.may_replace_previous_draft(identity)
            if not replace_draft:
                previous=self.journal.previous_draft_attempt(identity)
                if previous is not None:
                    try:
                        original=self.cloud.original_publication_attempt(token,identity.task_id,previous.attempt_id)
                        self.journal.settle_resolved(previous,original)
                        replace_draft=self.journal.may_replace_previous_draft(identity)
                    except Exception:
                        pass  # Missing verification never grants draft replacement.
            receipt = publisher.publish(
                PublishPayload(prepared.video, prepared.cover, source['content'], source['platform_uid'],
                    portrait_cover=prepared.portrait_cover, space_cover=getattr(prepared, 'space_cover', None),
                    scheduled_publish_at=scheduled),
                PublishControl(stopped=should_stop, on_prepared=on_prepared, before_submit=before_submit,
                    replace_matching_draft=replace_draft,
                    wait_for_human=None if prepared.headless or (manual and claim['task']['platform'] != PlatformId.BAIDU) else wait_for_human,
                    on_tag_skipped=tag_skipped, on_activity=report_activity, auto_submit=not manual,
                    on_field_incomplete=incomplete_fields.append,
                    on_manual_receipt=observe_manual_receipt if manual else None,
                    on_manual_ready=manual_ready if manual else None),
                method=publish_method)
            if manual:
                if manual_packet is None or receipt is not None:
                    raise JournalConflict('manual publisher did not complete the handoff')
                if not manual_monitor.is_set():
                    manual_ready()
                return manual_packet['result']
            work_id = receipt.get('platform_work_id', '')
            if not isinstance(work_id, str) or not work_id.isascii() or not work_id.isdecimal() or len(work_id) > 255 or int(work_id) <= 0 or str(int(work_id)) != work_id:
                raise JournalConflict('no credible platform receipt')
            task_log(f'平台已受理，投稿回执 {work_id}')
        except Exception as error:
            open_unconfirmed = isinstance(error, BitBrowserProfileOpenUnconfirmed)
            if isinstance(error, CloudExecutionStopped) and error.reason == PUBLICATION_INPUT_CHANGED:
                stop_reason = PUBLICATION_INPUT_CHANGED
            location = error.__traceback__
            failure_path=[]
            while location is not None:
                frame_code=location.tb_frame.f_code
                if 'wt_media_agent' in Path(frame_code.co_filename).parts:
                    failure_path.append(f'{Path(frame_code.co_filename).name}:{frame_code.co_name}:{location.tb_lineno}')
                if location.tb_next is None:
                    break
                location=location.tb_next
            code = location.tb_frame.f_code
            logger.warning("publication stopped before a credible result: phase=%s error_type=%s failure_site=%s:%s:%s browser_error=%s failure_path=%s",
                self.journal.get(identity)['phase'], type(error).__name__,
                Path(code.co_filename).name, code.co_name, location.tb_lineno,
                _browser_error_kind(error), ">".join(failure_path))
            if isinstance(error, ExistingPublicationDraft):
                preparation_message = '平台恢复了未提交的视频，本次任务未投稿。请核对原账号窗口中的未提交视频后再重试；系统不会自动覆盖或丢弃。'
            elif isinstance(error, PublicationAccountActionRequired):
                preparation_message = str(error)
            elif isinstance(error, PublicationCoverPreviewUnavailable):
                preparation_message = str(error)
            elif isinstance(error, PublicationScheduleUnavailable):
                preparation_message = error.operator_message
            elif open_unconfirmed:
                preparation_message = '无法确认比特窗口是否已启动，请核对原发布任务和窗口。'
            elif isinstance(error, PublicationTagRejected):
                preparation_message = error.operator_message
            elif isinstance(error, ResourceVerificationError):
                preparation_message = '成片或封面未完成下载或校验，本次尚未投稿。请检查网络与文件后重试。'
            task_log(preparation_message or f'执行中断：{type(error).__name__}（{_browser_error_kind(error)}）', 'ERROR')
            # Do not persist exception text: platform errors may contain private
            # addresses or credentials. Keep the exact local phase and evidence.
            receipt = {}
        finally:
            done.set()
            if pulse is not None:
                pulse.join(timeout=1.0)

        if manual_packet is not None and manual_authorized:
            # 交给操作者后，异常或断线只能结束监听，关窗继续走原窗口验真。
            return manual_packet['result']
        if manual_packet is not None:
            # 结果包已冻结。交接失败时仅关闭本次拥有的窗口，稍后用相同包补报证明。
            try:
                with self.journal.profile_operations.registration(identity.bit_profile_id):
                    if self.bitbrowser.close_profile_verified(identity.bit_profile_id, prepared.endpoint, owned_only=True):
                        self.journal.manual_scene_closed(identity)
                        self._send_result(token, identity, manual_packet, scene_closed=True)
            except Exception as error:
                logger.warning('manual publication cleanup deferred: error_type=%s', type(error).__name__)
            return manual_packet['result']

        if receipt and claim.get('receipt_before_close') is True:
            if not prepared.endpoint:
                result = {'status': receipt_status, 'platform_work_id': work_id,
                          'evidence': dict(evidence, receipt_id=work_id, scene_closed=True)}
                with self.preparation.reporting(identity):
                    seq = self.journal.get(identity)['report_seq'] + 1
                    packet = self.journal.save_result(identity, result, report_seq=seq)
                    task_log('投稿回执已保存，正在回报 Cloud')
                    if self._send_result(token, identity, packet, scene_closed=True):
                        task_log('Cloud 已确认投稿回执')
                return result
            BrowserSession(prepared.endpoint)
            result = {'status': receipt_status, 'platform_work_id': work_id,
                      'evidence': dict(evidence, receipt_id=work_id)}
            with self.journal.profile_operations.registration(identity.bit_profile_id):
                with self.preparation.reporting(identity):
                    seq = self.journal.get(identity)['report_seq'] + 1
                    packet = self.journal.save_result(identity, result, report_seq=seq, receipt_endpoint=prepared.endpoint)
                    task_log('投稿回执已保存，正在回报 Cloud')
                    if self._send_result(token, identity, packet):
                        task_log('Cloud 已确认投稿回执')
                self._cache_receipt_session(claim, identity, source, prepared, current, task_log)
                task_log('正在确认原窗口关闭')
                if self._close_receipt_scene(identity, prepared.endpoint):
                    task_log('已确认原窗口关闭，正在释放窗口占用')
                    self._send_result(token, identity, packet, scene_closed=True)
                else:
                    task_log('原窗口关闭尚未确认，回执已保存，窗口占用将继续核对', 'WARN')
            return result

        if receipt:
            self._cache_receipt_session(claim, identity, source, prepared, current, task_log)
        task_log('正在确认原窗口关闭')
        closed = False
        if prepared is not None and not prepared.endpoint:
            closed = True
        elif prepared is not None:
            try:
                options = {'owned_only': True} if prepared.headless or manual else {}
                with self.journal.profile_operations.registration(identity.bit_profile_id):
                    closed = self.bitbrowser.close_profile_verified(identity.bit_profile_id, prepared.endpoint, **options)
            except Exception:
                pass
        elif manual and not self.journal.get(identity).get('manual_open_attempted'):
            closed = True
        elif not manual and not open_unconfirmed:
            try:
                closed = self.bitbrowser.is_profile_closed(identity.bit_profile_id) is True
            except Exception:
                pass
        task_log('已确认原窗口关闭' if closed is True else '原窗口关闭尚未确认', 'INFO' if closed is True else 'WARN')
        evidence['scene_closed'] = closed is True
        result = {'status': PublicationStatus.UNCERTAIN, 'error_code': PUBLICATION_RESULT_UNCERTAIN,
                  'error_message': PUBLICATION_RESULT_UNCERTAIN_MESSAGE, 'evidence': evidence}
        if not receipt and closed is True and (self.journal.get(identity)['phase'] in {PublicationPhase.CLAIMED, PublicationPhase.PREPARED} or submission_denied):
            evidence['not_submitted'] = True
            result = {'status': PublicationStatus.FAILED,
                      'error_code': stop_reason or PUBLICATION_NOT_SUBMITTED,
                      'error_message': preparation_message or '本次在投稿前停止，尚未向平台提交；浏览器现场已关闭，可核对后重试。',
                      'evidence': evidence}
        if receipt:
            evidence['receipt_id'] = work_id
            result['platform_work_id'] = work_id
            if closed is True:
                result = {'status': receipt_status, 'platform_work_id': work_id, 'evidence': evidence}
        manual_closed = manual and result['status'] == PublicationStatus.UNCERTAIN and closed is True
        if manual and result['status'] == PublicationStatus.UNCERTAIN:
            evidence['scene_closed'] = False
        with self.preparation.reporting(identity):
            seq = self.journal.get(identity)['report_seq'] + 1
            self.journal.save_result(identity, result, report_seq=seq, manual_scene_closed=manual_closed)
        task_log('执行结果已保存，正在回报 Cloud')
        self.recover(token, identity.user_id)
        return result

    def _cache_receipt_session(self, claim, identity, source, prepared, current, task_log):
        if prepared is not None and prepared.endpoint and self.session_cache is not None and current():
            try:
                platform = claim['task']['platform']
                scope = self.session_cache.scope(identity.user_id, platform, claim['task']['media_account_id'], identity.bit_profile_id)
                cookies = capture_verified_session(self.bitbrowser, identity.bit_profile_id, platform,
                                                   source['platform_uid'], prepared.endpoint)
                if cookies and current():
                    self.session_cache.save(scope, cookies)
                    task_log('本机登录态已缓存')
                else:
                    task_log('未确认可缓存的原账号登录态', 'WARN')
            except Exception as error:
                task_log(f'本机登录态保存失败：{type(error).__name__}', 'WARN')

    def _close_receipt_scene(self, identity, endpoint):
        try:
            if self.bitbrowser.close_profile_verified(identity.bit_profile_id, endpoint, owned_only=True) is True:
                self.journal.receipt_scene_closed(identity)
                return True
        except Exception:
            pass
        return False

    def _send_result(self, token, identity, packet, *, scene_closed=False, manual_receipt=None):
        wire = {key: value for key, value in packet.items() if key != 'task_id'}
        if scene_closed:
            wire['scene_closed'] = True
        if manual_receipt is not None:
            wire['manual_receipt'] = manual_receipt
        try:
            with self.preparation.reporting(identity):
                feedback = self.cloud.report_publication(token, identity.task_id, PublicationReport.COMPLETE, wire)
            if (feedback.get('attempt_id'), feedback.get('result_hash')) == (identity.attempt_id, packet['result_hash']):
                if manual_receipt is not None and feedback.get('manual_receipt_id') != manual_receipt['id']:
                    return None
                self.journal.record_delivery(identity.cloud_env, identity.user_id, packet, accepted=True)
                return feedback
        except Exception:
            pass
        return None

    def save_interrupted_manual_results(self, user_id, active_keys):
        for row in self.journal.unresolved_attempts(self.preparation.cloud_env, user_id):
            identity = row['identity']
            if identity.key in active_keys or row['packet'] is not None:
                continue
            with self.preparation.reporting(identity):
                state = self.journal.get(identity)
                source = state.get('input', {})
                if source.get('auto_submit') is not False or state['phase'] in (PublicationPhase.RESULT_SAVED, PublicationPhase.SETTLED):
                    continue
                evidence = dict(publication_file_evidence(source), bit_profile_id=identity.bit_profile_id)
                if not state.get('manual_open_attempted') and state['phase'] == PublicationPhase.CLAIMED:
                    result = {'status': PublicationStatus.FAILED, 'error_code': PUBLICATION_NOT_SUBMITTED,
                              'error_message': '手动投稿准备已中断，本机未打开投稿窗口。',
                              'evidence': dict(evidence, not_submitted=True, scene_closed=True)}
                else:
                    result = {'status': PublicationStatus.UNCERTAIN, 'error_code': PUBLICATION_RESULT_UNCERTAIN,
                              'error_message': PUBLICATION_RESULT_UNCERTAIN_MESSAGE,
                              'evidence': dict(evidence, scene_closed=False)}
                self.journal.save_result(identity, result, report_seq=state['report_seq'] + 1)

    def recover(self, token, user_id, *, attempt_active=lambda key: False):
        confirmed = 0
        pending=self.journal.pending_attempts(self.preparation.cloud_env,user_id)
        attempts={row['identity'].key:row for row in self.journal.unresolved_attempts(self.preparation.cloud_env,user_id)}
        attempts.update({row['identity'].key:row for row in pending})
        for row in attempts.values():
            identity, packet = row['identity'], row['packet']
            was_settled=self.journal.get(identity)['phase']==PublicationPhase.SETTLED
            expected = (identity.attempt_id, packet['result_hash']) if packet is not None else None
            acknowledgement = None
            resolved_status = ''
            scene_resolution = None
            try:
                if packet is not None:
                    monitor_finished = not attempt_active(identity.key)
                    state = self.journal.get(identity)
                    sent_close = state.get('receipt_scene_closed') is True or state.get('manual_scene_closed') is True
                    manual_receipt = state.get('manual_receipt') if sent_close and monitor_finished else None
                    if manual_receipt is not None and not self.cloud.supports_manual_publication_receipt():
                        manual_receipt = None
                    feedback = self._send_result(token, identity, packet, scene_closed=sent_close, manual_receipt=manual_receipt)
                    if feedback is None and manual_receipt is not None:
                        # 旧 Cloud 或回执冲突仍可独立确认关窗。回执留在本地以便重报。
                        self._send_result(token, identity, packet, scene_closed=True)
                    if feedback is not None:
                        acknowledgement = feedback
                        if (sent_close or packet['result'].get('evidence', {}).get('scene_closed') is True) and feedback.get('task_status') in PUBLICATION_RESOLVED_STATUSES:
                            resolved_status = feedback['task_status']
                        # A replay may already have advanced through public verification.
                        if manual_receipt is not None:
                            resolved_status = PublicationStatus.SCHEDULED if manual_receipt['scheduled_unix'] else PublicationStatus.REVIEWING
                    if (not sent_close and state.get('manual_open_attempted')
                            and packet['result']['status'] == PublicationStatus.UNCERTAIN):
                        with self.journal.profile_operations.registration(identity.bit_profile_id):
                            current = self.journal.get(identity)
                            if not current.get('manual_scene_closed') and self.bitbrowser.publication_scene_is_closed(
                                    identity.bit_profile_id, current.get('manual_endpoint')):
                                self.journal.manual_scene_closed(identity)
                                self._send_result(token, identity, packet, scene_closed=True)
                    if state.get('receipt_endpoint'):
                        with self.journal.profile_operations.registration(identity.bit_profile_id):
                            endpoint = self.journal.get(identity).get('receipt_endpoint')
                            if endpoint and self._close_receipt_scene(identity, endpoint):
                                self._send_result(token, identity, packet, scene_closed=True)
            except Exception:
                pass
            if not resolved_status:
                try:
                    # The task may already have advanced. Read this exact old
                    # attempt, not the current task's success or authorization.
                    original = self.cloud.original_publication_attempt(token, identity.task_id, identity.attempt_id)
                    scene_resolution = original
                    if (original.get('attempt_id'), original.get('result_hash')) == expected:
                        acknowledgement = original
                        if original.get('scene_resolved') is True and original.get('resolved_status') in PUBLICATION_RESOLVED_STATUSES:
                            resolved_status = original['resolved_status']
                except Exception:
                    pass
            try:
                if acknowledgement is not None:
                    self.journal.record_delivery(identity.cloud_env, user_id, packet, accepted=True)
                if resolved_status:
                    if scene_resolution and scene_resolution.get('scene_resolved') is True:
                        self.journal.settle_resolved(identity, scene_resolution)
                    else:
                        self.journal.settle(identity, packet['result_hash'], task_status=resolved_status)
                elif acknowledgement is None and scene_resolution is not None and not was_settled:
                    self.journal.settle_resolved(identity, scene_resolution)
                elif acknowledgement is None:
                    continue
                if self.cache_cleanup is not None:
                    self.cache_cleanup.clean(token, identity)
                if self.task_logs is not None and acknowledgement is not None and not was_settled:
                    self.task_logs.append(user_id, identity.task_id, identity.attempt_id,
                                          'Cloud 已确认发布执行结果', label='结果回报')
                confirmed += 1
            except Exception:
                continue
        if self.cache_cleanup is not None:
            self.cache_cleanup.sweep(token, self.preparation.cloud_env, user_id)
        return confirmed
