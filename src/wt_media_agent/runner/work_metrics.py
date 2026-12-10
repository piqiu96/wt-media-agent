"""Bounded read-only metric polling. Cloud owns scheduling, scope and leases."""
import logging
from threading import Event
from time import monotonic

from wt_media_agent.clients.bilibili.metrics import MetricsError, read_metrics
from wt_media_agent.runtime.agent_token import routing_user_id

logger = logging.getLogger(__name__)
_BAIDU_READ_BUDGET_SECONDS = 65  # Cloud leases for 90 s. Reserve time to close and report.


class WorkMetricsLoop:
    def __init__(self, cloud, agent_token, *, collect=read_metrics, baidu_collect=None, interval=30):
        self.cloud, self.agent_token, self.collect = cloud, agent_token, collect
        self.baidu_collect = baidu_collect
        self.supported_platforms = ['bilibili', 'baidu'] if baidu_collect is not None else ['bilibili']
        self.interval = interval
        self._stop = Event()

    def tick(self):
        token = self.agent_token.get()
        if self._stop.is_set() or routing_user_id(token) is None:
            return

        def current():
            return not self._stop.is_set() and self.agent_token.get() == token

        deadline = monotonic() + _BAIDU_READ_BUDGET_SECONDS
        claim = self.cloud.claim_work_metrics(token, supported_platforms=self.supported_platforms)
        if claim is None:
            return
        # No new platform request after the operator changes or logs out.
        if not current():
            return
        body = {key: claim[key] for key in ('lease_token', 'platform_work_id', 'platform_account_uid')}
        try:
            if claim.get('platform', 'bilibili') == 'baidu':
                body['counts'] = self.baidu_collect(claim, current=current, deadline=deadline)
            else:
                body['counts'] = self.collect(claim['platform_work_id'], claim['platform_account_uid'])
        except MetricsError as error:
            # 旧 Cloud 的领取缺少平台字段，也不接受独立的作品不可见错误码。
            body['error'] = 'unavailable' if error.code == 'work_deleted' and 'platform' not in claim else error.code
        self.cloud.report_work_metrics(token, claim['work_id'], body)

    def start(self):
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as error:
                # No tokens, platform response bodies or raw URLs in logs.
                logger.warning('work metrics deferred: error_type=%s', type(error).__name__)
            self._stop.wait(self.interval)

    def stop(self):
        self._stop.set()
