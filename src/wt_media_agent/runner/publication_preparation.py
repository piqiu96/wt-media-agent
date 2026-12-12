"""Owner-bound preparation. This module cannot upload or submit a platform post.

The future platform executor must call the durable submission boundary; a
replayed claim or process restart is reconciliation work, never browser work.
"""
from __future__ import annotations
from dataclasses import dataclass
import math
import time
from wt_media_agent.clients.cloud.errors import CloudError
from wt_media_agent.runner.publication import PublicationDelivery
from pathlib import Path
from threading import RLock
from contextlib import contextmanager
from wt_media_agent.runtime.constants import (
    PlatformId,
    PublicationPhase,
    PublicationReport,
    PublicationStage,
    PublicationStatus,
    PublishMethod,
)
import json
from wt_media_agent.storage.publication import ExecutionIdentity, JournalConflict, _environment, publication_content, publication_file_evidence
from wt_media_agent.platforms.publish import PublicationInputError, parse_scheduled_publish_at
from wt_media_agent.services.files.verified_download import ResourceVerificationError, download_verified


_MANUAL_ADMISSION_REFUSALS = frozenset({
    'publication_admission_closed', 'publication_agent_upgrade_required', 'publication_batch_parent_blocked',
    'publication_capacity_wait', 'publication_conflict', 'publication_invalid', 'publication_not_found',
    'publication_profile_use_conflict',
})


class CloudExecutionStopped(PublicationInputError):
    def __init__(self, reason):
        super().__init__('Cloud stopped this execution')
        self.reason = reason


def _has_bilibili_direct_cookies(env) -> bool:
    if not isinstance(env, dict):
        return False
    raw = env.get('cookie')
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return False
    if not isinstance(raw, list):
        return False
    return any(
        isinstance(c, dict)
        and c.get('name') == 'bili_jct'
        and isinstance(c.get('value'), str)
        and bool(c['value'].strip())
        for c in raw
    )


@dataclass(frozen=True)
class PreparedPublication:
    identity: ExecutionIdentity
    video: Path
    cover: Path
    endpoint: str
    portrait_cover: Path | None = None
    space_cover: Path | None = None
    headless: bool = True
    environment: dict | None = None
    publish_method: str = PublishMethod.BROWSER




class PublicationPreparation:
    def __init__(self, cloud, bitbrowser, journal, claims, directory, *, cloud_env: str, capacity=None, preparation_timeout=3600.0, blob_cache=None):
        self.cloud_env=_environment(cloud_env)
        self.cloud=cloud;self.bitbrowser=bitbrowser;self.journal=journal;self.claims=claims;self.directory=Path(directory);self.blob_cache=blob_cache;self._fresh=set();self._prepared=set();self._report_locks={};self._locks_guard=RLock()
        if type(preparation_timeout) not in (int, float) or not math.isfinite(preparation_timeout) or preparation_timeout <= 0:
            raise ValueError('positive preparation timeout required')
        self.preparation_timeout=preparation_timeout
        self.capacity=capacity or {'automatic_slots':5,'window_slots':10}

    @contextmanager
    def reporting(self, identity):
        with self._locks_guard:
            lock = self._report_locks.setdefault(identity.key, RLock())
        with lock:
            yield

    def claim(self, token: str, user_id: str, *, capacity=None):
        key=self.claims.pending(self.cloud_env,user_id)
        value=self.cloud.claim_publication(token,key,capacity=capacity or self.capacity)
        if value is None:
            self.claims.acknowledge(self.cloud_env,user_id,key)
            return None
        return self._register_claim(value, user_id, key)

    def claim_manual(self, token, user_id, task_id, revision):
        scope = (task_id, revision)
        key = self.claims.pending(self.cloud_env, user_id, manual_scope=scope)
        try:
            value = self.cloud.claim_manual_publication(token, task_id, revision, key, capacity=self.capacity)
        except CloudError as error:
            if error.code in _MANUAL_ADMISSION_REFUSALS:
                self.claims.acknowledge(self.cloud_env, user_id, key, manual_scope=scope)
            raise
        return self._register_claim(value, user_id, key, manual_scope=scope)

    def _register_claim(self, value, user_id, key, *, manual_scope=None):
        identity, snapshot = self._claim_snapshot(value, user_id, manual_scope)
        fresh = self.journal.register(identity, snapshot)
        if manual_scope is None:
            self.claims.acknowledge(self.cloud_env, user_id, key)
        else:
            self.claims.acknowledge(self.cloud_env, user_id, key, manual_scope=manual_scope)
        task, attempt = value['task'], value['attempt']
        if not fresh or value['replayed'] or task['status'] != PublicationStatus.RUNNING or attempt['status'] != PublicationStatus.RUNNING or attempt['stage'] != PublicationStage.CLAIMED:
            raise JournalConflict('original attempt requires verification; browser re-entry forbidden')
        self._fresh.add(identity.key)
        return value, identity

    def recover_manual_claims(self, token, user_id, *, current):
        for scope, key in self.claims.pending_manual(self.cloud_env, user_id):
            if not current():
                return
            value = self.cloud.claim_manual_publication(token, *scope, key, capacity=self.capacity, recovery_only=True)
            # 空查询可能早于原请求提交，不能丢弃原键。
            if value is None:
                continue
            identity, snapshot = self._claim_snapshot(value, user_id, scope)
            if value['replayed'] is not True:
                raise JournalConflict('manual reconciliation requires the original claim')
            attempt = value['attempt']
            if (value['task'].get('current_attempt_id') == identity.attempt_id
                    and not attempt.get('result_hash') and not attempt.get('resolved_at')):
                seq = attempt['report_seq']
                if type(seq) is not int or seq < 0:
                    raise JournalConflict('invalid recovered manual report sequence')
                self.journal.register(identity, snapshot, report_seq=seq)
            self.claims.acknowledge(self.cloud_env, user_id, key, manual_scope=scope)

    def _claim_snapshot(self, value, user_id, manual_scope):
        # No browser access or request-key rotation until the response has been
        # checked and the original input is durable.
        try:
            task=value['task'];attempt=value['attempt'];source=attempt['input_snapshot']
            if (type(value['replayed']) is not bool or task['operator_id'] != user_id
                    or attempt['executor_user_id'] != user_id or attempt['publication_id'] != task['id']
                    or (not value['replayed'] and task['current_attempt_id'] != attempt['id'])):
                raise ValueError('owner/attempt differs')
            identity=ExecutionIdentity(self.cloud_env,user_id,task['id'],attempt['id'],source['bit_profile_id'])
            manual = manual_scope is not None
            auto_submit = source.get('auto_submit', True)
            if auto_submit is not (not manual) or (manual and identity.task_id != manual_scope[0]):
                raise ValueError('frozen publication mode or task differs')
            scheduled_value = source.get('scheduled_publish_at')
            scheduled = parse_scheduled_publish_at(scheduled_value)
            platform = task['platform']
            if platform not in (PlatformId.BAIDU, PlatformId.BILIBILI) or source.get('platform', PlatformId.BAIDU) != platform:
                raise ValueError('frozen platform differs')
            secondary = 'space_cover' if platform == PlatformId.BILIBILI else 'portrait_cover'
            if platform == PlatformId.BILIBILI and (source.get('portrait_cover_sha256', '') != '' or source.get('portrait_cover_size', 0) != 0):
                raise ValueError('foreign secondary cover in Bilibili input')
            snapshot={k:source[k] for k in ('platform_uid','video_sha256','video_size','cover_sha256','cover_size',secondary+'_sha256',secondary+'_size')}
            snapshot['platform']=platform;snapshot['content']=publication_content(platform,source['content'])
            if scheduled is not None:
                snapshot['scheduled_publish_at'] = scheduled_value
            if manual:
                snapshot['auto_submit'] = False
            return identity, snapshot
        except (KeyError, TypeError, ValueError, OverflowError):
            raise PublicationInputError('invalid owner-bound claim input') from None

    def prepare(self, token: str, claim, identity: ExecutionIdentity, *, current=lambda: True, task_log=lambda message, level="INFO": None, on_activity=lambda _: None) -> PreparedPublication:
        if identity.key not in self._fresh:
            raise JournalConflict('preparation requires a fresh claim in this process')
        self._fresh.remove(identity.key)
        state=self.journal.get(identity)
        if state['phase']!=PublicationPhase.CLAIMED:
            raise JournalConflict('preparation cannot be replayed')
        deadline=time.monotonic()+self.preparation_timeout
        def check_current():
            if not current() or time.monotonic() >= deadline:
                raise CloudExecutionStopped('credentials_changed')
        check_current()
        task=claim['task'];i=claim['attempt']['input_snapshot']
        profile=next((p for p in self.bitbrowser.scan_profiles().profiles if p.bit_profile_id==identity.bit_profile_id),None)
        if profile is None or profile.main_user_id!=i['bit_main_user_id']:
            raise PublicationInputError('BitBrowser owner or Profile differs')
        grants=claim.get('files',{})
        secondary = 'space_cover' if task['platform'] == PlatformId.BILIBILI else 'portrait_cover'
        labels = {'video': '成片', 'cover': '发布封面', 'portrait_cover': '竖版封面', 'space_cover': '空间封面'}
        for name in ('video', 'cover', secondary):
            grant = grants.get(name)
            if not isinstance(grant, dict):
                reason = f'{labels[name]}下载授权缺失（Cloud 未返回该文件的授权）'
                task_log(reason, 'ERROR')
                raise PublicationInputError(reason)
            expected_size, actual_size = i[name + '_size'], grant.get('size')
            expected_sha, actual_sha = i[name + '_sha256'], grant.get('sha256')
            differences = []
            if type(actual_size) is not int or actual_size != expected_size:
                observed = actual_size if type(actual_size) is int else '缺失或格式无效'
                differences.append(f'字节数，任务快照 {expected_size}，Cloud 下载授权 {observed}')
            if actual_sha != expected_sha:
                valid_sha = isinstance(actual_sha, str) and len(actual_sha) == 64 and all(c in '0123456789abcdef' for c in actual_sha)
                observed = actual_sha if valid_sha else '缺失或格式无效'
                differences.append(f'SHA-256，任务快照 {expected_sha}，Cloud 下载授权 {observed}')
            if differences:
                reason = f'{labels[name]}下载授权与任务快照不符（' + '。'.join(differences) + '）'
                task_log(reason, 'ERROR')
                raise PublicationInputError(reason)
        folder=self.directory/identity.key.replace(':','-')
        video=folder/'video.mp4';cover=folder/'cover'
        secondary_cover=folder/secondary.replace('_','-')
        # All grants are minted together. Open small resources first so a slow
        # video cannot consume their validity before their requests even start.
        resources=(('video',video),('cover',cover),(secondary,secondary_cover))
        for name, target in sorted(resources,key=lambda item:grants[item[0]]['size']):
            check_current()
            label = labels[name]
            on_activity('download_video' if name == 'video' else 'download_cover')
            started = time.monotonic()
            task_log(f'开始下载{label}（任务快照 {grants[name]["size"]} 字节，下载后校验字节数和 SHA-256）')
            try:
                if self.blob_cache is not None:
                    cache_hit = self.blob_cache.materialize(
                        grants[name],
                        target,
                        fetch=download_verified,
                        current=current,
                        deadline=deadline,
                        on_fallback=lambda reason: task_log(f'{label}分段下载失败（{reason}），改用完整下载', 'WARN'),
                    )
                else:
                    cache_hit = False
                    download_verified(grants[name], target, current=current, deadline=deadline,
                        on_fallback=lambda reason: task_log(f'{label}分段下载失败（{reason}），改用完整下载', 'WARN'))
            except ResourceVerificationError as error:
                task_log(f'{label}准备失败，耗时 {time.monotonic() - started:.2f} 秒。{error}', 'ERROR')
                raise
            if cache_hit:
                task_log(f'命中本机媒体缓存，跳过重复下载{label}（{grants[name]["size"]} 字节，耗时 {time.monotonic() - started:.2f} 秒）')
            else:
                task_log(f'{label}字节数和 SHA-256 校验通过，耗时 {time.monotonic() - started:.2f} 秒')
        on_activity('check_account')
        check_current()
        headless = state['input'].get('auto_submit') is not False
        endpoint = ''
        environment = None
        publish_method = PublishMethod.BROWSER
        with self.journal.profile_operations.registration(identity.bit_profile_id):
            if not self.journal.profile_available(identity):
                raise JournalConflict('Profile has another unresolved local holder')
            check_current()
            requested_method = claim.get('publish_method')
            if task['platform'] == PlatformId.BILIBILI and headless and requested_method != 'browser_ui':
                read_env = getattr(self.bitbrowser, 'read_request_environment', None)
                if callable(read_env):
                    try:
                        candidate = read_env(identity.bit_profile_id)
                    except Exception:
                        candidate = None
                    if _has_bilibili_direct_cookies(candidate):
                        environment = candidate
                        publish_method = PublishMethod.API
                        task_log('使用直连 API（UPOS）模式执行 B 站发布，无需启动浏览器窗口')
            if publish_method != PublishMethod.API:
                task_log('以无头模式启动原账号窗口' if headless else '以有头模式启动原账号窗口')
                if headless:
                    endpoint = self.bitbrowser.open_profile_for_publication(identity.bit_profile_id)
                else:
                    def before_open():
                        self.journal.mark_manual_window(identity)
                    endpoint = self.bitbrowser.open_profile_for_publication(identity.bit_profile_id,
                                                                            headless=False, before_open=before_open)
                    self.journal.mark_manual_window(identity, endpoint=endpoint)
        self._prepared.add(identity.key)
        return PreparedPublication(identity,video,cover,endpoint,
            portrait_cover=secondary_cover if secondary=='portrait_cover' else None,
            space_cover=secondary_cover if secondary=='space_cover' else None,
            headless=headless, environment=environment, publish_method=publish_method)

    def mark_ready(self, token: str, identity: ExecutionIdentity):
        """The platform calls back only after initial live identity verification."""
        source=self.journal.get(identity)['input']
        # Persist before reporting progress. Losing this response never reopens
        # the browser; this attempt then requires explicit reconciliation.
        with self.reporting(identity):
            seq=self.journal.advance(identity,PublicationPhase.PREPARED)
            feedback=self.cloud.report_publication(token,identity.task_id,PublicationReport.REPORT,{
                'attempt_id':identity.attempt_id,'report_seq':seq,'stage':PublicationStage.READY,
                'bit_profile_id':identity.bit_profile_id, **publication_file_evidence(source)})
        if feedback.get('stop_requested') is not False:
            raise CloudExecutionStopped(feedback.get('stop_reason'))
        return feedback

    def consume_prepared(self, prepared: PreparedPublication):
        # In-memory, one-use capability. A restarted process cannot turn an old
        # prepared record into a new browser action or another submission.
        if prepared.identity.key not in self._prepared:
            raise JournalConflict('only fresh preparation may enter the platform')
        self._prepared.remove(prepared.identity.key)

    def flush(self, token: str, user_id: str):
        def send(packet):
            task_id=packet.pop('task_id')
            return self.cloud.report_publication(token,task_id,PublicationReport.COMPLETE,packet)
        return PublicationDelivery(self.journal).flush(self.cloud_env,user_id,send)
