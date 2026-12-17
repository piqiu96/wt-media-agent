"""Bounded read-only metric polling. Supports account-level page sync and direct single-work sync."""

from __future__ import annotations

import logging
from threading import Event
from time import monotonic
from typing import Any, Callable, Mapping

from wt_media_agent.platforms.bilibili.metrics import read_metrics
from wt_media_agent.platforms.core.errors import MetricsError
from wt_media_agent.runtime.agent_token import routing_user_id
from wt_media_agent.runtime.constants import PlatformId
from wt_media_agent.runtime.profile_operation import ProfileOperationBusy

logger = logging.getLogger(__name__)
_READ_BUDGET_SECONDS = 65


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
        interval: float = 5,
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

    def _supports_account_sync(self) -> bool:
        return any(hasattr(c, "collect_account") for c in self.collectors.values()) and hasattr(
            self.cloud, "report_account_work_metrics"
        )

    def tick(self) -> None:
        token = self.agent_token.get()
        if self._stop.is_set() or routing_user_id(token) is None:
            return

        def current() -> bool:
            return not self._stop.is_set() and self.agent_token.get() == token

        deadline = monotonic() + _READ_BUDGET_SECONDS
        if self._supports_account_sync():
            claim = self.cloud.claim_work_metrics(
                token,
                supported_platforms=self.supported_platforms,
                supports_account_sync=True,
            )
        else:
            claim = self.cloud.claim_work_metrics(token, supported_platforms=self.supported_platforms)
        if claim is None or not current():
            return

        mode = claim.get("mode")
        platform = str(claim.get("platform", PlatformId.BILIBILI))
        collector = self.collectors.get(platform)

        if mode == "account_page":
            account_id = str(claim["media_account_id"])
            body: dict[str, Any] = {"lease_token": claim["lease_token"], "items": []}
            if collector is None or not hasattr(collector, "collect_account"):
                body["error"] = "unavailable"
                self.cloud.report_account_work_metrics(token, account_id, body)
                return
            try:
                body["items"] = collector.collect_account(claim, current=current, deadline=deadline)
            except MetricsError as error:
                body["error"] = error.code
                if str(error).strip():
                    body["error_message"] = str(error).strip()[:240]
            except ProfileOperationBusy:
                logger.warning("account metrics collect deferred: platform=%s err=ProfileOperationBusy", platform)
                body["error"] = "profile_busy"
                body["error_message"] = "账号浏览器窗口正被其他任务占用"
            except Exception as error:  # noqa: BLE001
                logger.warning("account metrics collect failed: platform=%s err=%s", platform, type(error).__name__)
                body["error"] = "unavailable"
            self.cloud.report_account_work_metrics(token, account_id, body)
            return

        # direct_work or legacy per-work claim
        body = {key: claim[key] for key in ("lease_token", "platform_work_id", "platform_account_uid")}
        if collector is None:
            body["error"] = "unavailable"
            self.cloud.report_work_metrics(token, claim["work_id"], body)
            return
        try:
            body["counts"] = collector(claim, current=current, deadline=deadline)
        except MetricsError as error:
            body["error"] = "unavailable" if error.code == "work_deleted" and "platform" not in claim else error.code
        except Exception:  # noqa: BLE001
            body["error"] = "unavailable"
        self.cloud.report_work_metrics(token, claim["work_id"], body)

    def start(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as error:
                logger.warning("work metrics deferred: error_type=%s", type(error).__name__)
            self._stop.wait(self.interval)

    def stop(self) -> None:
        self._stop.set()
