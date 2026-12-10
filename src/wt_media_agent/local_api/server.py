"""Local Agent HTTP/SSE API：状态、事件、本机操作，以及 Agent Token 配置。"""

from __future__ import annotations

from wt_media_agent.local_api.profile_operation import ProfileOperations, profile_operation

import argparse
import json
import logging
import queue
import secrets
import signal
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer
from pathlib import Path
from typing import Optional, Protocol
from urllib import parse as urlparse
from urllib import request as urlrequest

from wt_media_agent.bootstrap.app import build_components
from wt_media_agent.local_api.health import CloudReachability, health_report
from wt_media_agent.local_api.reporting import (
    _build_account_check_items,
    _duration_ms,
    _safe_groups,
)
from wt_media_agent.local_api.interaction_run import interaction_run_response
from wt_media_agent.local_api.publication_run import publication_manual_response, publication_run_response
from wt_media_agent.local_api.publication_draft import publication_draft_response, refusal
from wt_media_agent.storage.publication_draft import PublicationDraftStore, MAX_DRAFT_BYTES
from wt_media_agent.local_api.state import LocalAgentState
from wt_media_agent.storage.checkpoint_store import CheckpointStore
from wt_media_agent.storage.download_sink import DownloadSink
from wt_media_agent.storage.save_directory import SaveDirectoryStore
from wt_media_agent.drivers.browser.bitbrowser import (
    BitBrowserError,
    BitBrowserIdentityError,
    BitBrowserResponseError,
    BitBrowserUnavailableError,
    ProfileSnapshot,
)
from wt_media_agent.drivers.browser.bitbrowser.errors import BitBrowserRejectedError
from wt_media_agent.clients.cloud import CloudAgentClient
from wt_media_agent.clients.cloud.errors import (
    AgentAuthError,
    CloudError,
    CloudUnavailableError,
    StaleAttemptError,
)
from wt_media_agent.platforms import registry as platform_registry
from wt_media_agent.platforms.baidu import identity as baidu_identity
from wt_media_agent.platforms.bilibili import identity as bilibili_identity
from wt_media_agent.platforms.xhs import identity as xhs_identity
from wt_media_agent.services.browser import cookies as browser_cookies
from wt_media_agent.services.browser import account_cookie
from wt_media_agent.drivers.browser.session import ProfileReadSession, ProfileWindowOccupied
from wt_media_agent.services.net.proxy import parse_first_proxy_address
from wt_media_agent.runtime.constants import BITBROWSER_SCAN_REUSE_SECONDS
from wt_media_agent.runtime.environment import (
    BitBrowserScanCache,
    RuntimeEnvironmentCollector,
)
from wt_media_agent.runtime.logging import begin_operation, end_operation
from wt_media_agent.runtime.agent_token import AgentToken, routing_user_id

#: Spelled out rather than `__name__`. `scripts/verify-health.sh` and
#: `bin/control.sh` both run this module with `-m`, where `__name__`
#: is `__main__` -- so the logger was named `__main__` and every HTTP-side
#: record lost the component it came from (T-07 measured it, T-09 fixed it).
#: The literal is what `__name__` already produced on the import path, so
#: nothing moved for the entry points that import the module.
LOGGER_NAME = "wt_media_agent.local_api.server"

logger = logging.getLogger(LOGGER_NAME)


class ProfileScanner(Protocol):
    def scan_profiles(self) -> ProfileSnapshot: ...
    def create_profile(self, config: dict[str, object]) -> str: ...
    def open_profile(self, profile_id: str) -> None: ...
    def close_profile(self, profile_id: str) -> None: ...
    def update_profile(self, profile_id: str, config: dict[str, object]) -> None: ...
    def delete_profile(self, profile_id: str) -> None: ...
    def group_list(self) -> list[dict[str, object]]: ...


class LocalApiServer:
    """Exposes the Local Agent health, status, events, and task control surface."""

    def __init__(
        self,
        state: LocalAgentState,
        *,
        bitbrowser: ProfileScanner,
        checkpoint_store: Optional[CheckpointStore] = None,
        save_directories: Optional[SaveDirectoryStore] = None,
        publication_draft: Optional[PublicationDraftStore] = None,
        publication_job=None,
        publication_loop=None,
        interaction_loop=None,
        session_cache=None,
        publication_logs=None,
        agent_token: Optional[AgentToken] = None,
        cloud_agent: Optional[CloudAgentClient] = None,
        auth_token: str = "",
        cloud_base_url: str = "",
        profile_operations: Optional[ProfileOperations] = None,
    ) -> None:
        # Mandatory, like `bitbrowser` below and for the same reason (T-09):
        # `state or LocalAgentState()` gave a caller that forgot the argument a
        # fresh, plausible-looking state -- agent_id "local-agent-dev", status
        # "idle" -- so `/api/v1/status` would have described an agent that was
        # not the one running, with nothing to show that it had.
        self.state = state
        self.store = checkpoint_store
        # Optional for the same reason `checkpoint_store` is: dozens of tests
        # build this server to exercise one unrelated route. The difference is
        # that an absent store is *answered* rather than ignored -- see
        # `save_directory_response` -- so a server wired without one says so
        # instead of reporting a machine that has chosen no directory.
        self.save_directories = save_directories
        self.publication_draft = publication_draft
        self.publication_job = publication_job
        self.publication_loop = publication_loop
        self.interaction_loop = interaction_loop
        self.session_cache = session_cache
        self.publication_logs = publication_logs
        # Desktop 通过本机路由写入 Token，任务循环读取同一个对象。没装配时
        # 如实回答不可用，而不是丢弃写入。
        self.agent_token = agent_token
        # 绑定与敏感预检以 Token 用户的身份访问 Cloud。事实（BitBrowser 主账号、
        # 观察时间、Profile 是否可见）必须来自这里实读，不能由调用方转述。
        self.cloud_agent = cloud_agent
        self.auth_token = auth_token or ""
        # The configured Cloud endpoint, handed in rather than read here (the
        # configuration layer is the only reader of `config/` and the
        # environment). Empty means this process has no Cloud to report on,
        # which `/api/v1/health` says as `unknown`.
        self.cloud = CloudReachability(base_url=cloud_base_url)
        self._event_queue: queue.Queue[dict[str, object]] = queue.Queue()
        # Mandatory, and with no default: this class used to build a client
        # from the environment when none was passed, which meant every route
        # here could reach BitBrowser without anyone deciding it should. The
        # client comes from `bootstrap` (ADR-0016 §2).
        self.bitbrowser = bitbrowser
        self.profile_operations = profile_operations or ProfileOperations()
        # Lives here rather than on the collector because the collector is built
        # per request; only `/api/v1/status?scan=reuse` passes it down.
        self._bitbrowser_scan = BitBrowserScanCache(
            ttl_seconds=BITBROWSER_SCAN_REUSE_SECONDS
        )

    def _check_auth(self, headers: dict[str, str]) -> bool:
        if not self.auth_token:
            return True
        auth = headers.get("authorization", "")
        return auth == f"Bearer {self.auth_token}"

    def health(self) -> dict[str, str]:
        """`/healthz`. Frozen: three keys, and it stays that way.

        Desktop's `http/local_agent.rs` parses exactly this body, and the
        architecture baseline §5.6 lists the path as a contract that must not be
        extended. The aggregate belongs to `health_report` below.
        """
        return {"status": "ok", "service": "wt-media-agent", "mode": "m1"}

    def health_report_response(self) -> dict[str, object]:
        """`/api/v1/health`: the aggregate, and never a raised dependency error.

        `local_api/health.py` owns the probes and the degradation vocabulary;
        this is the surface that exposes them, with the same arguments the
        process was assembled with.
        """
        return health_report(
            self.state, self.bitbrowser, self.store, self.cloud
        ).to_dict()

    def status(self, *, reuse_scan: bool = False) -> dict[str, object]:
        """`/api/v1/status`. `reuse_scan` is opt-in; the live scan is the default.

        The account id this response carries is what Cloud's bind/ownership checks and
        the bind flow act on, so only a caller that wants a verdict and not an
        account id -- the top bar's automatic tick -- may ask for a reused scan.
        """
        started_at = time.monotonic()
        logger.info("local_api.status.start")
        base = self.state.snapshot()
        try:
            environment = RuntimeEnvironmentCollector(
                bitbrowser=self.bitbrowser,
                scan_cache=self._bitbrowser_scan if reuse_scan else None,
            ).collect().to_dict()
            base.update(environment)
            if self.store:
                incomplete = self.store.get_incomplete_checkpoints()
                if incomplete:
                    cp = incomplete[0]
                    base["current_task_id"] = cp.task_id
                    base["current_task_progress"] = cp.progress
                    base["current_task_status"] = cp.checkpoint_status
                base["pending_result_count"] = self.store.count_undelivered_results()
            logger.info(
                "local_api.status.success duration_ms=%d bitbrowser_status=%s main_user_id=%s profile_count=%d",
                _duration_ms(started_at),
                base.get("bitbrowser_status", ""),
                base.get("main_user_id", ""),
                len(base.get("bit_profile_ids", []) or []),
            )
            return base
        except Exception:
            logger.exception("local_api.status.failure duration_ms=%d", _duration_ms(started_at))
            raise

    def push_event(self, event_type: str, data: dict[str, object]) -> None:
        self._event_queue.put({"event": event_type, "data": data})

    def event_stream_snapshot(self) -> str:
        return self.state.sse_snapshot()

    def consume_event(self) -> Optional[dict[str, object]]:
        try:
            return self._event_queue.get_nowait()
        except queue.Empty:
            return None

    def profile_scan_response(self) -> tuple[int, dict[str, object]]:
        try:
            snapshot = self.bitbrowser.scan_profiles()
            self._bitbrowser_scan.record(snapshot)
            # Cloud 用 observed_at 判断扫描事实是否新鲜；它就是这次实读的时刻。
            return 200, {**snapshot.to_dict(), "observed_at": _utc_now_iso()}
        except BitBrowserIdentityError:
            return 409, {"error": {"code": "bitbrowser_identity_unverifiable"}}
        except BitBrowserUnavailableError:
            return _bitbrowser_offline_response()
        except BitBrowserResponseError:
            return 502, {"error": {"code": "bitbrowser_response_error"}}

    def profile_create_response(self, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        if body.get("creation_marker"):
            from wt_media_agent.services.browser.import_window import prepare_window
            return prepare_window(self.bitbrowser, body, lambda e: isinstance(e, BitBrowserRejectedError))
        started_at = time.monotonic()
        profile_name = str(body.get("name", "")).strip()
        group_id = str(body.get("groupId", "") or body.get("group_id", "")).strip()
        logger.info("local_api.profile_create.start name=%s group_id=%s", profile_name, group_id)
        try:
            profile_id = self.bitbrowser.create_profile(body)
            logger.info(
                "local_api.profile_create.success profile_id=%s duration_ms=%d",
                profile_id,
                _duration_ms(started_at),
            )
            return 201, {"data": {"id": profile_id}}
        except BitBrowserUnavailableError as e:
            logger.warning("local_api.profile_create.offline name=%s group_id=%s error=%s", profile_name, group_id, e)
            return _bitbrowser_offline_response()
        except BitBrowserResponseError as e:
            logger.warning(
                "local_api.profile_create.failure name=%s group_id=%s duration_ms=%d error=%s",
                profile_name,
                group_id,
                _duration_ms(started_at),
                e,
            )
            return 502, {"error": {"code": "bitbrowser_response_error", "message": str(e)}}

    def profile_groups_response(self) -> tuple[int, dict[str, object]]:
        try:
            return 200, {"data": {"groups": _safe_groups(self.bitbrowser.group_list())}}
        except BitBrowserUnavailableError:
            return _bitbrowser_offline_response()
        except BitBrowserResponseError as e:
            return 502, {"error": {"code": "bitbrowser_response_error", "message": str(e)}}

    # ---- save directory ----

    def save_directory_response(self) -> tuple[int, dict[str, object]]:
        """`GET /api/v1/save-directory`: the stored choice and its facts now."""
        store = self.save_directories
        if store is None:
            return self._no_save_directory_store()
        return 200, {"data": _save_directory_facts(store)}

    def set_save_directory_response(
        self, body: dict[str, object]
    ) -> tuple[int, dict[str, object]]:
        """`POST /api/v1/save-directory`: store the operator's choice.

        The answer is read back from what was **stored**, not from the request,
        so a caller learns the same facts `GET` would report. Two consequences
        are deliberate and both are the contract's:

        - A directory that is not writable is still **accepted**. Refusing the
          choice would leave the operator nowhere to see which of the two facts
          is wrong, and the download executor refuses to save into it anyway.
        - Only absolute paths that are already directories are accepted, and the
          refusal carries no path. This is a local API whose responses the
          Desktop renders and the log records (CHG-061 §4), and the path is the
          one thing in the request that is neither a code nor a fact.
        """
        store = self.save_directories
        if store is None:
            return self._no_save_directory_store()
        raw = body.get("save_dir")
        if not isinstance(raw, str):
            return 400, {"error": {"code": "save_directory_invalid"}}
        directory = Path(raw.strip())
        if not directory.is_absolute() or not directory.is_dir():
            return 400, {"error": {"code": "save_directory_invalid"}}
        store.set(str(directory))
        return 200, {"data": _save_directory_facts(store)}

    # ---- Agent Token ----

    def record_agent_token(self, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        """`POST /api/v1/agent-token`：Desktop 交来 Cloud 签发的 Agent Token。

        Token 只进内存，应答只说是否持有、何时过期，不回显 Token 本身。
        `has_agent_token` 从已保存的状态读回，写入被丢弃时不会谎报成功。
        """
        raw = body.get("token")
        if not isinstance(raw, str) or not raw.strip():
            return 400, {"error": {"code": "agent_token_required"}}
        store = self.agent_token
        if store is None:
            return 503, {"error": {"code": "agent_token_unavailable"}}
        expires_at = body.get("expires_at")
        if isinstance(expires_at, bool) or not isinstance(expires_at, int):
            expires_at = None
        store.set(raw.strip(), expires_at)
        return 200, {
            "data": {
                "has_agent_token": store.has_token(),
                "expires_at": store.expires_at(),
            }
        }

    # ---- 需要 Agent Token 的 Cloud 操作 ----

    def _agent_cloud(
        self,
    ) -> tuple[
        Optional[CloudAgentClient],
        Optional[str],
        Optional[tuple[int, dict[str, object]]],
    ]:
        """这些路由缺 Cloud 客户端或 Token 就不能代表用户，如实回答。"""
        if self.cloud_agent is None:
            return None, None, (503, {"error": {"code": "cloud_unavailable"}})
        store = self.agent_token
        if store is None:
            return None, None, (503, {"error": {"code": "agent_token_unavailable"}})
        token = store.get()
        if not token:
            return None, None, (400, {"error": {"code": "agent_token_required"}})
        return self.cloud_agent, token, None

    def _scan_for_cloud(self) -> tuple[Optional[ProfileSnapshot], Optional[tuple[int, dict[str, object]]]]:
        """实读一次 BitBrowser；失败按离线回答，不把旧快照当事实。"""
        try:
            return self.bitbrowser.scan_profiles(), None
        except BitBrowserIdentityError:
            return None, (503, {"error": {"code": "bitbrowser_identity_unverifiable"}})
        except BitBrowserError:
            return None, (
                503,
                {
                    "error": {
                        "code": "bit_browser_offline",
                        "message": "BitBrowser 未运行或不可达",
                        "retryable": True,
                        "recovery_action": "start_bitbrowser",
                    }
                },
            )

    def bit_account_bind_response(self, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        """`POST /api/v1/bit-account/bind`：主账号取本机实读，不取调用方输入。

        调用方只表达是否确认换绑；`main_user_id` 来自 BitBrowser 的实时应答。
        """
        client, token, refusal = self._agent_cloud()
        if refusal is not None:
            return refusal
        snapshot, refusal = self._scan_for_cloud()
        if refusal is not None:
            return refusal
        main_user_id = snapshot.main_user_id.strip()
        if not main_user_id:
            return 503, {"error": {"code": "bitbrowser_identity_unverifiable"}}
        try:
            data = client.bind_bit_account(
                token,
                main_user_id=main_user_id,
                observed_at=_utc_now_iso(),
                rebind=body.get("rebind") is True,
            )
        except (CloudError, CloudUnavailableError) as exc:
            return _cloud_failure(exc)
        return 200, {"data": data}

    def _no_save_directory_store(self) -> tuple[int, dict[str, object]]:
        """What a server with no local storage answers.

        The frozen contract names only `200` and `400` here, because it describes
        an Agent that has a database -- which is every Agent that runs. This
        build can be assembled without one, and the truthful answer to "store my
        choice" is that it cannot, not that it did.
        """
        logger.warning("local_api.save_directory.reject reason=no_store")
        return 503, {"error": {"code": "save_directory_unavailable"}}

    @profile_operation("id")
    def profile_open_response(self, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        profile_id = body.get("id", "")
        if not profile_id:
            logger.warning("local_api.profile_open.reject reason=profile_id_required")
            return 400, {"error": {"code": "profile_id_required"}}
        started_at = time.monotonic()
        logger.info("local_api.profile_open.start profile_id=%s", profile_id)
        try:
            self.bitbrowser.open_profile(profile_id)
            logger.info(
                "local_api.profile_open.success profile_id=%s duration_ms=%d",
                profile_id,
                _duration_ms(started_at),
            )
            return 200, {"data": {"status": "opened"}}
        except BitBrowserUnavailableError as e:
            logger.warning("local_api.profile_open.offline profile_id=%s error=%s", profile_id, e)
            return _bitbrowser_offline_response()
        except BitBrowserResponseError as e:
            logger.warning(
                "local_api.profile_open.failure profile_id=%s duration_ms=%d error=%s",
                profile_id,
                _duration_ms(started_at),
                e,
            )
            return 502, {"error": {"code": "bitbrowser_response_error", "message": str(e)}}

    @profile_operation("id", closing=True)
    def profile_close_response(self, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        profile_id = body.get("id", "")
        if not profile_id:
            logger.warning("local_api.profile_close.reject reason=profile_id_required")
            return 400, {"error": {"code": "profile_id_required"}}
        started_at = time.monotonic()
        logger.info("local_api.profile_close.start profile_id=%s", profile_id)
        try:
            self.bitbrowser.close_profile(profile_id)
            logger.info(
                "local_api.profile_close.success profile_id=%s duration_ms=%d",
                profile_id,
                _duration_ms(started_at),
            )
            return 200, {"data": {"status": "closed"}}
        except BitBrowserUnavailableError as e:
            logger.warning("local_api.profile_close.offline profile_id=%s error=%s", profile_id, e)
            return _bitbrowser_offline_response()
        except BitBrowserResponseError as e:
            logger.warning(
                "local_api.profile_close.failure profile_id=%s duration_ms=%d error=%s",
                profile_id,
                _duration_ms(started_at),
                e,
            )
            return 502, {"error": {"code": "bitbrowser_response_error", "message": str(e)}}

    @profile_operation("id")
    def profile_update_response(self, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        profile_id = body.get("id", "")
        if not profile_id:
            return 400, {"error": {"code": "profile_id_required"}}
        try:
            self.bitbrowser.update_profile(profile_id, body)
            return 200, {"data": {"status": "updated"}}
        except BitBrowserUnavailableError:
            return _bitbrowser_offline_response()
        except BitBrowserResponseError as e:
            return 502, {"error": {"code": "bitbrowser_response_error", "message": str(e)}}

    @profile_operation("id")
    def profile_delete_response(self, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        profile_id = body.get("id", "")
        if not profile_id:
            return 400, {"error": {"code": "profile_id_required"}}
        try:
            self.bitbrowser.delete_profile(profile_id)
            if self.session_cache is not None:
                try:
                    self.session_cache.discard_profile(profile_id)
                except Exception as error:
                    logger.warning('deleted profile session cleanup deferred error_type=%s', type(error).__name__)
            return 200, {"data": {"status": "deleted"}}
        except BitBrowserUnavailableError:
            return _bitbrowser_offline_response()
        except BitBrowserResponseError as e:
            return 502, {"error": {"code": "bitbrowser_response_error", "message": str(e)}}

    def proxy_extract_response(self, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        """Fetch and parse one provider response without touching BitBrowser."""
        extract_url = str(body.get("extract_url", "")).strip()
        protocol = str(body.get("proxy_protocol", "http")).strip().lower() or "http"
        parsed_url = urlparse.urlsplit(extract_url)
        if protocol not in {"http", "https", "socks5"} or parsed_url.scheme not in {"http", "https"} or not parsed_url.hostname:
            return 400, {"error": {"code": "proxy_extract_input_invalid"}}
        try:
            request = urlrequest.Request(extract_url, headers={"Accept": "text/plain"})
            with urlrequest.urlopen(request, timeout=7) as response:
                raw = response.read(64 * 1024).decode("utf-8", errors="replace")
            address = parse_first_proxy_address(raw, protocol)
        except ValueError:
            return 400, {"error": {"code": "proxy_extract_response_invalid"}}
        except (OSError, TimeoutError):
            return 502, {"error": {"code": "proxy_extract_request_failed"}}
        return 200, {"data": address}

    @profile_operation("profile_id")
    def proxy_assignment_response(self, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        """Apply a proxy and report only an explicit BitBrowser acknowledgement."""
        profile_id = str(body.get("profile_id", "")).strip()
        protocol = str(body.get("proxy_protocol", "")).strip().lower()
        host = str(body.get("host", "")).strip()
        try:
            port = int(body.get("port", 0))
        except (TypeError, ValueError):
            port = 0
        if not profile_id or protocol not in {"http", "https", "socks5"} or not host or not 1 <= port <= 65535:
            return 400, {"error": {"code": "proxy_mutation_input_invalid"}}
        try:
            self.bitbrowser.update_profile(profile_id, {
                "proxyType": protocol, "host": host, "port": port,
                "proxyUserName": str(body.get("username", "")),
                "proxyPassword": str(body.get("password", "")),
            })
        except BitBrowserRejectedError:
            return 409, {"error": {"code": "proxy_assignment_rejected"}}
        except (BitBrowserResponseError, BitBrowserIdentityError):
            return 503, {"error": {"code": "proxy_assignment_unconfirmed"}}
        return 200, {"data": {"profile_id": profile_id, "accepted": True}}

    @profile_operation("profile_id", readonly_verify=True)
    def proxy_write_response(self, body: dict[str, object], *, verify: bool = False) -> tuple[int, dict[str, object]]:
        """Acknowledge a write, or explicitly compare an uncertain write locally."""
        profile_id = str(body.get("profile_id", "")).strip()
        operation = str(body.get("operation", "assign")).strip().lower()
        if operation not in {"assign", "unbind"} or not profile_id:
            return 400, {"error": {"code": "proxy_mutation_input_invalid"}}
        try:
            port = int(body.get("port", 0))
        except (ValueError, TypeError):
            return 400, {"error": {"code": "proxy_mutation_input_invalid"}}
        protocol = str(body.get("proxy_protocol", "")).lower()
        host = str(body.get("host", "")).strip()
        if operation == "assign" and (protocol not in {"http", "https", "socks5"} or not host or not 1 <= port <= 65535):
            return 400, {"error": {"code": "proxy_mutation_input_invalid"}}
        expected = {"proxyType": "noproxy" if operation == "unbind" else protocol,
                    "host": "" if operation == "unbind" else host,
                    "port": 0 if operation == "unbind" else port,
                    "proxyUserName": "" if operation == "unbind" else str(body.get("username", "")),
                    "proxyPassword": "" if operation == "unbind" else str(body.get("password", ""))}
        try:
            if verify:
                comparison = self.bitbrowser.compare_proxy(profile_id, expected)
                return 200, {"data": {"comparison": comparison if comparison in {"matches", "different", "unverifiable"} else "unverifiable"}}
            if operation == "unbind":
                expected["proxyMethod"] = 2
            self.bitbrowser.update_profile(profile_id, expected)
        except BitBrowserRejectedError:
            return 409, {"error": {"code": "proxy_operation_rejected" if not verify else "proxy_verification_unavailable"}}
        except (BitBrowserResponseError, BitBrowserIdentityError):
            return 503, {"error": {"code": "proxy_operation_unconfirmed" if not verify else "proxy_verification_unavailable"}}
        return 200, {"data": {"accepted": True}}

    @profile_operation("profile_id")
    def proxy_mutation_response(self, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        """Write or remove one Profile proxy, then return verified secret-free facts."""
        profile_id = str(body.get("profile_id", "")).strip()
        operation = str(body.get("operation", "assign")).strip().lower() or "assign"
        if operation == "unbind":
            if not profile_id:
                return 400, {"error": {"code": "proxy_mutation_input_invalid"}}
            try:
                self.bitbrowser.update_profile(profile_id, {
                    "proxyType": "noproxy",
                    "proxyMethod": 2,
                    # BitBrowser keeps the old address and credentials unless the
                    # clear values are sent explicitly. They must disappear before
                    # Cloud can record the formal unbind.
                    "host": "",
                    "port": 0,
                    "proxyUserName": "",
                    "proxyPassword": "",
                })
                snapshot = self.bitbrowser.scan_profiles()
            except BitBrowserIdentityError:
                return 409, {"error": {"code": "bitbrowser_identity_unverifiable"}}
            except BitBrowserUnavailableError:
                return _bitbrowser_offline_response()
            except BitBrowserResponseError:
                return 502, {"error": {"code": "bitbrowser_response_error"}}
            found = next((item for item in snapshot.profiles if item.bit_profile_id == profile_id), None)
            if found is None or found.proxy_type.lower() != "noproxy" or found.proxy_host or found.proxy_port:
                return 409, {"error": {"code": "proxy_mutation_readback_mismatch"}}
            return 200, {"data": {"operation": "unbind", "profile_id": profile_id, "readback": True}}
        if operation != "assign":
            return 400, {"error": {"code": "proxy_mutation_input_invalid"}}
        protocol = str(body.get("proxy_protocol", "")).strip().lower()
        host = str(body.get("host", "")).strip()
        try:
            port = int(body.get("port", 0))
        except (TypeError, ValueError):
            port = 0
        if not profile_id or protocol not in {"http", "https", "socks5"} or not host or not 1 <= port <= 65535:
            return 400, {"error": {"code": "proxy_mutation_input_invalid"}}
        try:
            self.bitbrowser.update_profile(profile_id, {
                "proxyType": protocol,
                "host": host,
                "port": port,
                "proxyUserName": str(body.get("username", "")),
                "proxyPassword": str(body.get("password", "")),
            })
            snapshot = self.bitbrowser.scan_profiles()
        except BitBrowserIdentityError:
            return 409, {"error": {"code": "bitbrowser_identity_unverifiable"}}
        except BitBrowserUnavailableError:
            return _bitbrowser_offline_response()
        except BitBrowserResponseError:
            return 502, {"error": {"code": "bitbrowser_response_error"}}
        found = next((item for item in snapshot.profiles if item.bit_profile_id == profile_id), None)
        if found is None or found.proxy_type.lower() != protocol or found.proxy_host != host or found.proxy_port != port:
            return 409, {"error": {"code": "proxy_mutation_readback_mismatch"}}
        return 200, {"data": {
            "profile_id": profile_id,
            "proxy_protocol": protocol,
            "host": host,
            "port": port,
            "readback": True,
        }}

    @profile_operation("profile_id")
    def account_check_response(self, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        """Synchronously inspect one BitBrowser profile and return safe account identity facts."""
        profile_id = str(body.get("profile_id", "")).strip()
        platform = str(body.get("platform", "")).strip().lower()
        expected_id = str(body.get("expected_platform_account_id", "")).strip()
        if not profile_id or platform not in platform_registry.LOGIN_URLS:
            return 400, {"error": {"code": "account_check_input_invalid"}}
        account_id = body.get('media_account_id')
        operation_id = body.get('operation_id')
        token = self.agent_token.get() if self.agent_token else None
        user = routing_user_id(token)

        def authorized():
            if not user or not self.cloud_agent or self.agent_token.get() != token:
                return False
            try:
                fact = self.cloud_agent.authorize_account_check(token, account_id, operation_id)
            except Exception:
                return False
            return (fact.get('account_id'), fact.get('operation_id'), fact.get('bit_profile_id'),
                    fact.get('platform'), fact.get('expected_platform_account_id', '')) == (
                        account_id, operation_id, profile_id, platform, expected_id)

        if account_id and not authorized():
            return 409, {'error': {'code': 'account_check_scope_unconfirmed', 'message': '无法确认账号检查操作与当前窗口的绑定'}}
        result = None
        try:
            session = ProfileReadSession(self.bitbrowser, profile_id, api_first=True, reuse_existing=True,
                                         protect_owned=True, headless=True)
            with session.browser() as devtools:
                cookies = browser_cookies.read_account_cookies(self.bitbrowser, profile_id, devtools)
                if platform == "bilibili":
                    result = bilibili_identity.identify_bilibili(cookies, bilibili_identity.fetch_nav_via_cdp(devtools))
                elif platform == "baidu":
                    result = baidu_identity.identify_baidu(cookies, devtools=devtools)
                elif platform == "xhs":
                    result = xhs_identity.identify_xhs(cookies, devtools=devtools)
                else:
                    result = platform_registry.identify_platform_account(platform, cookies)
            if not session.untouched and not session.closed:
                raise BitBrowserResponseError("无法确认账号检查窗口已关闭")
        except ProfileWindowOccupied:
            return 409, {"error": {"code": "profile_operation_busy", "message": "窗口正在打开，请稍后重试"}}
        except BitBrowserIdentityError:
            return 409, {"error": {"code": "bitbrowser_identity_unverifiable"}}
        except BitBrowserUnavailableError:
            return _bitbrowser_offline_response()
        except BitBrowserResponseError as e:
            return 502, {"error": {"code": "bitbrowser_response_error", "message": str(e)}}

        except browser_cookies.LiveCookieReadError as exc:
            return 502, {"error": {"code": "account_check_live_read_failed", "message": str(exc)}}
        if result.get("login_status") == "environment_error":
            return 502, {"error": {"code": "account_check_platform_unavailable", "message": result.get("message", "平台检查暂不可用")}}
        if expected_id and result.get("platform_account_id"):
            matched = result["platform_account_id"] == expected_id or (
                platform == "baidu" and str(result.get("legacy_uid") or "") == expected_id
            )
            if not matched:
                result["login_status"] = "account_mismatch"
                result["message"] = "当前窗口登录账号与媒体账号台账不一致"
        result["check_items"] = _build_account_check_items(result, bool(expected_id))
        if account_id and not authorized():
            return 409, {'error': {'code': 'account_check_scope_unconfirmed', 'message': '账号检查操作已变更，请重新检查'}}
        if account_id and self.agent_token.get() == token:
            result['session_cache_saved'] = False
            try:
                verified = account_cookie.scoped(cookies, platform) if result['login_status'] == 'normal' and result.get('platform_account_id') else []
                if verified:
                    result['verified_cookies'] = verified
                if self.session_cache is not None:
                    scope = self.session_cache.scope(user, platform, account_id, profile_id)
                    if verified:
                        self.session_cache.save(scope, verified)
                        result['session_cache_saved'] = True
                    elif result['login_status'] in ('expired', 'not_logged_in', 'account_mismatch'):
                        self.session_cache.discard(scope)
            except Exception as error:
                logger.warning('account session cache update unavailable error_type=%s', type(error).__name__)
        return 200, {"data": result}

    @profile_operation("profile_id")
    def account_cookie_response(self, stage, body):
        def identify(platform, cookies, endpoint):
            if not cookies:
                return {"login_status": "not_logged_in", "platform_account_id": "", "name": "", "avatar_url": "", "message": "窗口暂无此平台登录信息"}
            if platform == "bilibili":
                return bilibili_identity.identify_bilibili(cookies, bilibili_identity.fetch_nav_via_cdp(endpoint))
            if platform == "baidu":
                return baidu_identity.identify_baidu(cookies, devtools=endpoint)
            if platform == "xhs":
                return xhs_identity.identify_xhs(cookies, devtools=endpoint)
            return platform_registry.identify_platform_account(platform, cookies)
        try:
            return 200, {"data": account_cookie.execute(self.bitbrowser, stage, body, identify)}
        except (ValueError, TypeError):
            return 400, {"error": {"code": "account_cookie_input_invalid", "message": "Cookie 格式或操作参数不正确"}}
        except Exception:
            return 502, {"error": {"code": "account_cookie_live_read_failed", "message": "无法读取窗口状态，请核实后继续"}}

    def publication_logs_response(self, body):
        token = self.agent_token.get() if self.agent_token else None
        user = routing_user_id(token)
        if not user or body.get('user_id', user) != user:
            return 401, {'error': {'code': 'publication_logs_session_unavailable'}}
        if self.publication_logs is None:
            return 503, {'error': {'code': 'publication_logs_unavailable'}}
        try:
            action = body.get('action')
            if action == 'list':
                data = self.publication_logs.list(user)
            elif action in ('read', 'metadata'):
                data = self.publication_logs.read(user, body.get('task_id'), body.get('offset', 0),
                                                  body.get('file_key', ''), metadata=action == 'metadata')
            elif action == 'cleanup':
                data = self.publication_logs.cleanup(token, user)
            else:
                raise ValueError('unknown operation')
            if self.agent_token.get() != token:
                return 401, {'error': {'code': 'publication_logs_session_unavailable'}}
            return 200, {'data': data}
        except (TypeError, ValueError):
            return 400, {'error': {'code': 'publication_logs_input_invalid'}}
        except OSError:
            return 503, {'error': {'code': 'publication_logs_unavailable'}}

    @profile_operation("profile_id")
    def cookie_read_response(self, body):
        profile_id = str(body.get("profile_id", "")).strip()
        platform = str(body.get("platform", "")).strip()
        if not profile_id or platform not in account_cookie.DOMAINS:
            return 400, {"error": {"code": "cookie_read_input_invalid"}}
        try:
            endpoint = self.bitbrowser.open_profile_with_devtools(profile_id)
            cookies = browser_cookies.read_account_cookies(self.bitbrowser, profile_id, endpoint)
            return 200, {"data": {"cookies": account_cookie.scoped(cookies, platform), "source": "live"}}
        except Exception:
            return 502, {"error": {"code": "account_cookie_live_read_failed", "message": "实时 Cookie 读取失败"}}


def _bitbrowser_offline_response() -> tuple[int, dict[str, object]]:
    return 503, {"error": {
        "code": "bit_browser_offline",
        "message": "比特浏览器未运行或无法连接",
        "retryable": True,
        "recovery_action": "start_bitbrowser",
    }}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _path_id(path: str, prefix: str, suffix: str) -> Optional[str]:
    """取出 `/prefix/<id>/suffix` 里的 id；形状不符时返回 None。"""
    if not path.startswith(prefix) or not path.endswith(suffix):
        return None
    middle = path[len(prefix) : len(path) - len(suffix)]
    return middle or None


def _path_pair(path: str, prefix: str, separator: str, suffix: str) -> tuple[str, str] | None:
    middle = _path_id(path, prefix, suffix)
    if middle is None:
        return None
    parent, found, child = middle.partition(separator)
    if not found or not parent or not child or '/' in parent or '/' in child:
        return None
    return parent, child


def _cloud_failure(exc: Exception) -> tuple[int, dict[str, object]]:
    """把 Cloud 的拒绝转成本机应答，码、可否重试和下一步都以 Cloud 为准。"""
    if isinstance(exc, CloudUnavailableError):
        return 502, {
            "error": {
                "code": "cloud_unavailable",
                "message": "Cloud 不可达",
                "retryable": True,
                "recovery_action": "",
            }
        }
    assert isinstance(exc, CloudError)
    return (
        401 if isinstance(exc, AgentAuthError) else 409,
        {
            "error": {
                "code": exc.code or "cloud_request_failed",
                "message": exc.message,
                "retryable": exc.retryable,
                "recovery_action": exc.recovery_action,
            }
        },
    )


def _save_directory_facts(store: SaveDirectoryStore) -> dict[str, object]:
    """The stored choice plus the facts read now.

    `GET` and `POST` both answer from here so that a directory just handed in and
    the same directory read back later cannot describe themselves differently.

    `free_bytes` is clamped at zero because the contract says `minimum: 0` while
    `DownloadSink.free_bytes()` answers `-1` for a volume it cannot read -- "not
    knowable" and "no room" are different facts, and the one field has room for
    only the second. An unreadable volume still reports `writable: false`, which
    is what the executor acts on.
    """
    directory = store.get()
    if directory is None:
        return {"save_dir": None, "writable": False, "free_bytes": 0}
    sink = DownloadSink(directory)
    return {
        "save_dir": directory,
        "writable": sink.is_writable(),
        "free_bytes": max(sink.free_bytes(), 0),
    }


def make_handler(api: LocalApiServer) -> type[BaseHTTPRequestHandler]:
    class AgentHandler(BaseHTTPRequestHandler):
        server_version = "WTMediaAgentM1/0.1"

        def handle_one_request(self) -> None:
            """One request, with one id of its own (T-21).

            Every request begins here, so the id is set here rather than in each
            `do_*`: a 401, a 404, an OPTIONS preflight and a malformed request
            line all pass through this method, so all of them are inside an id by
            construction -- and a route added later cannot forget to set one. The
            reset is in a `finally` because the id must not outlive the request it
            names, including when the request ends by raising.

            The generator lives here, not in `runtime.logging`: that module owns
            where the field goes in a line, while "what counts as one request" is
            this module's question. `secrets` is already imported for the binding
            token, so this adds no dependency.

            One consequence, deliberate and registered: an SSE stream is a single
            `handle_one_request` call, so every record a stream writes shares its
            id rather than getting one per event.
            """
            token = begin_operation(secrets.token_hex(8))
            try:
                super().handle_one_request()
            finally:
                end_operation(token)

        def _check_auth(self) -> bool:
            if not api.auth_token:
                return True
            auth = self.headers.get("authorization", "")
            return auth == f"Bearer {api.auth_token}"

        def do_GET(self) -> None:
            if not self._check_auth():
                self._write_json(401, {"error": "unauthorized"})
                return
            # Only `/api/v1/status` reads a query string; every other branch below
            # keeps matching the raw `self.path` it always has.
            route = urlparse.urlsplit(self.path)
            if _path_id(route.path, "/api/v1/publication-draft/", "") is not None:
                self._handle_publication_draft("GET")
            elif route.path == "/healthz":
                self._write_json(200, api.health())
            elif route.path == "/api/v1/health":
                self._write_json(200, api.health_report_response())
            elif route.path == "/api/v1/status":
                scan = urlparse.parse_qs(route.query).get("scan", ["live"])[0]
                self._write_json(200, {"data": api.status(reuse_scan=scan == "reuse")})
            elif self.path == "/api/v1/save-directory":
                status, payload = api.save_directory_response()
                self._write_json(status, payload)
            elif self.path == "/api/v1/events":
                self._handle_sse_stream()
            else:
                self._write_json(404, {"error": "not_found"})

        def do_PUT(self) -> None:
            if _path_id(urlparse.urlsplit(self.path).path, "/api/v1/publication-draft/", "") is not None:
                self._handle_publication_draft("PUT")
            else:
                self._write_json(404, {"error": "not_found"})

        def do_DELETE(self) -> None:
            if _path_id(urlparse.urlsplit(self.path).path, "/api/v1/publication-draft/", "") is not None:
                self._handle_publication_draft("DELETE")
            else:
                self._write_json(404, {"error": "not_found"})

        def _handle_publication_draft(self, method) -> None:
            if not api.auth_token or not self._check_auth():
                self._write_json(401, {"error": "unauthorized"})
                return
            route = urlparse.urlsplit(self.path)
            prefix = "/api/v1/publication-draft/"
            if not route.path.startswith(prefix) or route.query or '/' in route.path[len(prefix):]:
                self._write_json(404, {"error": "not_found"})
                return
            body = None
            if method != "GET":
                try:
                    length = int(self.headers.get("content-length", "0"))
                    if length > MAX_DRAFT_BYTES + 512:
                        self.close_connection = True
                        self._write_json(*refusal(413, 'draft_input_too_large', '续编输入超过大小限制'))
                        return
                    if length <= 0:
                        raise ValueError('body required')
                    body = json.loads(self.rfile.read(length))
                except (ValueError, UnicodeDecodeError, RecursionError):
                    self._write_json(*refusal(400, 'draft_input_invalid', '续编输入无效'))
                    return
            status, payload = publication_draft_response(api.publication_draft, method,
                route.path[len(prefix):], self.headers.get('X-Publication-User-ID', ''), body)
            self._write_json(status, payload)

        def _read_scene_body(self):
            length = int(self.headers.get('content-length', '0'))
            if not 0 < length <= 1024:
                self.close_connection = True
                raise ValueError('invalid body length')
            return json.loads(self.rfile.read(length))

        def _handle_publication_run(self) -> None:
            if not api.auth_token:
                self._write_json(401,{"error":"unauthorized"})
                return
            route=urlparse.urlsplit(self.path)
            parts=route.path.split('/')
            if route.query or len(parts) != 6 or parts[:4] != ['','api','v1','publication-run']:
                self._write_json(404,{"error":"not_found"})
                return
            try:
                body = self._read_scene_body()
            except (ValueError,UnicodeDecodeError,RecursionError):
                self._write_json(*refusal(400,'publication_input_invalid','发布现场输入无效'))
                return
            token = api.agent_token.get() if api.agent_token else None
            user = self.headers.get('X-Publication-User-ID', '')
            if parts[5] == 'manual':
                self._write_json(*publication_manual_response(api.publication_loop, token, user, parts[4], body))
            else:
                self._write_json(*publication_run_response(api.publication_job, token, user, parts[4], parts[5], body))

        def _handle_interaction_run(self, ids, operation) -> None:
            if not api.auth_token:
                self._write_json(401, {"error": "unauthorized"})
                return
            if urlparse.urlsplit(self.path).query:
                self._write_json(404, {"error": "not_found"})
                return
            try:
                body = self._read_scene_body()
            except (ValueError, UnicodeDecodeError, RecursionError):
                self._write_json(*refusal(400, 'interaction_input_invalid', '互动现场输入无效'))
                return
            token = api.agent_token.get() if api.agent_token else None
            user = self.headers.get('X-Interaction-User-ID', '')
            self._write_json(*interaction_run_response(
                api.interaction_loop, token, user, *ids, operation, body,
            ))

        def do_POST(self) -> None:
            if not self._check_auth():
                self._write_json(401, {"error": "unauthorized"})
                return
            route = urlparse.urlsplit(self.path).path
            if (_path_id(route, '/api/v1/publication-run/', '/scene') is not None
                    or _path_id(route, '/api/v1/publication-run/', '/resume') is not None
                    or _path_id(route, '/api/v1/publication-run/', '/manual') is not None):
                self._handle_publication_run()
            elif (ids := _path_pair(route, '/api/v1/interaction-run/', '/items/', '/scene')) is not None:
                self._handle_interaction_run(ids, 'scene')
            elif (ids := _path_pair(route, '/api/v1/interaction-run/', '/items/', '/resume')) is not None:
                self._handle_interaction_run(ids, 'resume')
            elif self.path == "/api/v1/bit-account/bind":
                status, payload = api.bit_account_bind_response(self._read_body())
                self._write_json(status, payload)
            elif self.path == "/api/v1/bit-browser/profile-scans":
                status, payload = api.profile_scan_response()
                self._write_json(status, payload)
            elif self.path == "/api/v1/bit-browser/profile-groups":
                status, payload = api.profile_groups_response()
                self._write_json(status, payload)
            elif self.path == "/api/v1/bit-browser/profile-create":
                status, payload = api.profile_create_response(self._read_body())
                self._write_json(status, payload)
            elif self.path == "/api/v1/bit-browser/profile-open":
                status, payload = api.profile_open_response(self._read_body())
                self._write_json(status, payload)
            elif self.path == "/api/v1/bit-browser/profile-close":
                status, payload = api.profile_close_response(self._read_body())
                self._write_json(status, payload)
            elif self.path == "/api/v1/bit-browser/profile-update":
                status, payload = api.profile_update_response(self._read_body())
                self._write_json(status, payload)
            elif self.path == "/api/v1/bit-browser/profile-delete":
                status, payload = api.profile_delete_response(self._read_body())
                self._write_json(status, payload)
            elif self.path == "/api/v1/proxy-extract":
                status, payload = api.proxy_extract_response(self._read_body())
                self._write_json(status, payload)
            elif self.path == "/api/v1/proxy-write":
                status, payload = api.proxy_write_response(self._read_body())
                self._write_json(status, payload)
            elif self.path == "/api/v1/proxy-verification":
                status, payload = api.proxy_write_response(self._read_body(), verify=True)
                self._write_json(status, payload)
            elif self.path == "/api/v1/proxy-mutation":
                status, payload = api.proxy_mutation_response(self._read_body())
                self._write_json(status, payload)
            elif self.path == "/api/v1/proxy-assignment":
                status, payload = api.proxy_assignment_response(self._read_body())
                self._write_json(status, payload)
            elif self.path == "/api/v1/publication-logs":
                status, payload = api.publication_logs_response(self._read_body())
                self._write_json(status, payload)
            elif self.path == "/api/v1/account-check":
                status, payload = api.account_check_response(self._read_body())
                self._write_json(status, payload)
            elif self.path == "/api/v1/account-cookie/prepare":
                status, payload = api.account_cookie_response("prepare", self._read_body())
                self._write_json(status, payload)
            elif self.path == "/api/v1/account-cookie/apply":
                status, payload = api.account_cookie_response("apply", self._read_body())
                self._write_json(status, payload)
            elif self.path == "/api/v1/account-cookie/inspect":
                status, payload = api.account_cookie_response("inspect", self._read_body())
                self._write_json(status, payload)
            elif self.path == "/api/v1/cookie-read":
                status, payload = api.cookie_read_response(self._read_body())
                self._write_json(status, payload)
            elif self.path == "/api/v1/save-directory":
                status, payload = api.set_save_directory_response(self._read_body())
                self._write_json(status, payload)
            elif self.path == "/api/v1/agent-token":
                status, payload = api.record_agent_token(self._read_body())
                self._write_json(status, payload)
            else:
                self._write_json(404, {"error": "not_found"})

        def _handle_sse_stream(self) -> None:
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.send_header("cache-control", "no-cache")
            self.send_header("connection", "keep-alive")
            self._cors_headers()
            self.end_headers()

            # Send initial status snapshot.
            snapshot = json.dumps(api.status(), separators=(",", ":"))
            self._sse_write("status", snapshot)

            # Poll for events until client disconnects.
            try:
                while True:
                    event = api.consume_event()
                    if event:
                        body = json.dumps(event["data"], separators=(",", ":"))
                        self._sse_write(str(event.get("event", "message")), body)
                    else:
                        # Heartbeat every 15s.
                        self._sse_write("heartbeat", "")
                    time.sleep(1)
            except (BrokenPipeError, ConnectionResetError):
                logger.debug("SSE client disconnected")
            finally:
                try:
                    self.wfile.flush()
                except Exception:
                    pass

        def _sse_write(self, event: str, data: str) -> None:
            try:
                if event:
                    self.wfile.write(f"event: {event}\n".encode())
                if data:
                    self.wfile.write(f"data: {data}\n".encode())
                self.wfile.write(b"\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                raise

        def _read_body(self) -> dict[str, object]:
            try:
                length = int(self.headers.get("content-length", 0))
                if not length:
                    return {}
                body = self.rfile.read(length)
                return json.loads(body) if body else {}
            except (ValueError, json.JSONDecodeError):
                return {}

        def _cors_headers(self) -> None:
            self.send_header("access-control-allow-origin", "*")
            self.send_header("access-control-allow-methods", "GET, POST, PUT, DELETE, OPTIONS")
            self.send_header("access-control-allow-headers", "authorization, content-type")

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self._cors_headers()
            self.end_headers()

        def log_message(self, fmt: str, *args: object) -> None:
            return

        def _write_json(self, status: int, payload: dict[str, object]) -> None:
            if status == 204:
                body = b""
            else:
                body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self._cors_headers()
            self.end_headers()
            self.wfile.write(body)

    return AgentHandler


def _answer_sigterm(httpd: ThreadingHTTPServer) -> object:
    """Route SIGTERM to the ordinary exit path, and report the displaced handler.

    Desktop stops this process by **asking**, not by killing
    (`wt-media-desktop/src-tauri/src/sidecar/mod.rs`, CHG-059 T-03): it sends
    SIGTERM, waits a grace window, and only then sends SIGKILL. SIGTERM's default
    disposition is an immediate termination that runs no Python at all, so
    without this the ask *is* a kill that costs a few seconds — the in-flight
    work is lost just as surely, and Desktop's two exit readings become
    indistinguishable.

    What is deliberately **not** written here: any deadline. `shutdown()` stops
    the accept loop, `server_close()` joins the request threads (see the flag
    `serve` sets for that), and the deadline belongs to the side that can
    enforce it — Desktop waits a grace window and then sends SIGKILL. A second
    SIGTERM during that wait terminates outright, which is the conventional
    reading of a repeated signal and the escape hatch if the join ever wedges.

    The handler is dispatched to its own thread because it must be: signals are
    delivered to the main thread, `shutdown()` blocks until `serve_forever`
    returns, and `serve_forever` is what the main thread is inside. Calling it
    directly from the handler would deadlock the process.
    """

    def request_stop(signum: int, frame: object) -> None:  # noqa: ARG001
        logger.info("收到 SIGTERM，停止接受新请求并等在飞请求收尾")
        threading.Thread(
            target=httpd.shutdown, name="wt-media-sigterm", daemon=True
        ).start()

    return signal.signal(signal.SIGTERM, request_stop)



class LocalAgentHTTPServer(ThreadingHTTPServer):
    """Bind the local API without HTTPServer's synchronous reverse DNS lookup."""

    def server_bind(self):
        # The API uses its configured loopback address, not a DNS host name.
        # getfqdn() can block for tens of seconds inside a frozen macOS Agent,
        # longer than Desktop's startup deadline, before it starts listening.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def serve(
    host: str = "127.0.0.1",
    port: int = 8765,
    *,
    bitbrowser: ProfileScanner,
    checkpoint_store: Optional[CheckpointStore] = None,
    save_directory_store: Optional[SaveDirectoryStore] = None,
    publication_draft: Optional[PublicationDraftStore] = None,
    publication_job=None,
    publication_loop=None,
    interaction_loop=None,
    session_cache=None,
    publication_logs=None,
    agent_token: Optional[AgentToken] = None,
    cloud_agent: Optional[CloudAgentClient] = None,
    state: LocalAgentState,
    auth_token: str = "",
    cloud_base_url: str = "",
    profile_operations: Optional[ProfileOperations] = None,
) -> None:
    api = LocalApiServer(
        state,
        bitbrowser=bitbrowser,
        checkpoint_store=checkpoint_store,
        save_directories=save_directory_store,
        publication_draft=publication_draft,
        publication_job=publication_job,
        publication_loop=publication_loop,
        interaction_loop=interaction_loop,
        session_cache=session_cache,
        publication_logs=publication_logs,
        agent_token=agent_token,
        cloud_agent=cloud_agent,
        auth_token=auth_token,
        cloud_base_url=cloud_base_url,
        profile_operations=profile_operations,
    )
    httpd = LocalAgentHTTPServer((host, port), make_handler(api))
    # **One line, and without it the join below is a no-op.** `ThreadingMixIn`
    # tracks a request thread so `server_close()` can join it, but its tracker
    # refuses daemon threads -- `_Threads.append` returns early `if thread.daemon`
    # -- and `ThreadingHTTPServer` sets `daemon_threads = True`. So the default
    # pair *looks* like "close waits for in-flight requests" (block_on_close is
    # True, and server_close does call `_threads.join()`) while the list being
    # joined is empty. Measured, not read off the class: with a request parked
    # mid-flight the process exited at once, and only after this flag did it wait.
    #
    # The cost of turning it off is that a request that never finishes keeps the
    # interpreter alive at exit. That is the intended trade, and it is not
    # unbounded: the waiting side is Desktop, whose grace window ends in SIGKILL.
    httpd.daemon_threads = False
    logger.info("wt-media-agent local API listening on %s:%s", host, port)
    print(f"wt-media-agent local API listening on {host}:{port}", flush=True)
    # Installed here rather than in `main`, so that "serving" and "answers
    # SIGTERM" are the same promise wherever `serve` is called from. It also
    # means `serve` requires the main thread — `signal.signal` raises otherwise,
    # and that is the right failure: a `serve` that silently cannot be asked to
    # stop is the defect this exists to remove, and it should not be a silent one.
    previous = _answer_sigterm(httpd)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        # In-flight requests finish here, not before: `server_close()` joins the
        # request threads, given the flag set above. The handler is restored
        # **after** that join, so a SIGTERM arriving mid-wait is still answered
        # rather than killing a process that is doing what it was asked.
        httpd.server_close()
        signal.signal(signal.SIGTERM, previous)
    # After the close, not before, and that ordering is the whole value of this
    # line: it is what Desktop reads out of the sidecar's buffered output to tell
    # "asked and closed" from "had to be killed". Printed before the join it
    # would mean only "stopped accepting".
    print("wt-media-agent local API stopped", flush=True)


def main(argv: list[str] | None = None) -> int:
    """Frozen console-script entry (`wt-media-local-health`, verify-health.sh).

    The module path and this symbol are load-bearing: `scripts/verify-health.sh`
    and wt-media-workspace's acceptance scripts both invoke
    `python -m wt_media_agent.local_api.server`. Assembly itself lives in
    `bootstrap`, so this stays an entry point rather than a second init path.

    `--host`/`--port` keep their historical defaults for the same reason. The
    runtime token is read from configuration unless a caller passes one
    explicitly; a sidecar never passes one on a command line (it would be
    visible in `ps`).
    """
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="")
    parser.add_argument("--port", default=0, type=int)
    parser.add_argument("--auth-token", default="")
    args = parser.parse_args(argv)

    components = build_components()
    config = components.config
    # No logging call here, deliberately: `build_components()` has already
    # initialized it (bootstrap/app.py), and the second call this used to make
    # was both redundant and invisible. One initializer, in bootstrap --
    # `test_dependency_boundaries.py` R11 keeps it that way.
    serve(
        args.host or config.local_api_host,
        args.port or config.local_api_port,
        bitbrowser=components.bitbrowser,
        checkpoint_store=components.store,
        save_directory_store=components.save_directories,
        agent_token=components.agent_token,
        cloud_agent=components.cloud,
        state=components.state,
        auth_token=args.auth_token or config.runtime_token,
        cloud_base_url=config.cloud_base_url,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
