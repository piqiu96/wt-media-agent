"""Bounded read-only metric polling. Cloud owns scheduling, scope and leases."""

from __future__ import annotations

import logging
from threading import Event
from time import monotonic
from typing import Any, Callable, Mapping

from wt_media_agent.platforms.bilibili.metrics import read_metrics
from wt_media_agent.platforms.core.errors import MetricsError
from wt_media_agent.runtime.agent_token import routing_user_id
from wt_media_agent.runtime.constants import PlatformId

logger = logging.getLogger(__name__)
_READ_BUDGET_SECONDS = 65  # Cloud leases for 90 s. Reserve time to close and report.


def _wrap_simple_collector(collect: Callable[[str, str], dict[str, int]]):
    def _run(claim: Mapping[str, Any], *, current: Callable[[], bool], deadline: float) -> dict[str, int]:
        return collect(claim["platform_work_id"], claim["platform_account_uid"])

    return _run


class WorkMetricsLoop:
    """Platform-agnostic work metrics polling loop dispatched via collectors map."""

    def __init__(
        self,
        cloud,
        agent_token,
        *,
        collectors: Mapping[str, Callable[..., dict[str, int]]] | None = None,
        collect=read_metrics,
        baidu_collect=None,
        interval: float = 30,
    ) -> None:
        self.cloud = cloud
        self.agent_token = agent_token
        self.collect = collect
        self.baidu_collect = baidu_collect
        if collectors is not None:
            self.collectors: dict[str, Callable[..., dict[str, int]]] = dict(collectors)
        else:
            self.collectors = {PlatformId.BILIBILI: _wrap_simple_collector(collect)}
            if baidu_collect is not None:
                self.collectors[PlatformId.BAIDU] = baidu_collect
        self.supported_platforms = list(self.collectors.keys())
        self.interval = interval
        self._stop = Event()

    def tick(self) -> None:
        token = self.agent_token.get()
        if self._stop.is_set() or routing_user_id(token) is None:
            return

        def current() -> bool:
            return not self._stop.is_set() and self.agent_token.get() == token

        deadline = monotonic() + _READ_BUDGET_SECONDS
        claim = self.cloud.claim_work_metrics(token, supported_platforms=self.supported_platforms)
        if claim is None:
            return
        # No new platform request after the operator changes or logs out.
        if not current():
            return
        body: dict[str, Any] = {key: claim[key] for key in ("lease_token", "platform_work_id", "platform_account_uid")}
        platform = str(claim.get("platform", PlatformId.BILIBILI))
        collector = self.collectors.get(platform)
        if collector is None:
            body["error"] = "unavailable"
            self.cloud.report_work_metrics(token, claim["work_id"], body)
            return
        try:
            body["counts"] = collector(claim, current=current, deadline=deadline)
        except MetricsError as error:
            # 旧 Cloud 的领取缺少平台字段，也不接受独立的作品不可见错误码。
            body["error"] = "unavailable" if error.code == "work_deleted" and "platform" not in claim else error.code
        self.cloud.report_work_metrics(token, claim["work_id"], body)

    def start(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as error:
                # No tokens, platform response bodies or raw URLs in logs.
                logger.warning("work metrics deferred: error_type=%s", type(error).__name__)
            self._stop.wait(self.interval)

    def stop(self) -> None:
        self._stop.set()
