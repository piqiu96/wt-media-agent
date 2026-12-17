"""Centralized constants for the WT Media Agent."""

from __future__ import annotations

from enum import StrEnum


class PublishMethod(StrEnum):
    BROWSER = "browser"
    API = "api"


class PlatformId(StrEnum):
    """Canonical identifiers for supported content platforms."""

    BILIBILI = "bilibili"
    BAIDU = "baidu"
    XHS = "xhs"
    DOUYIN = "douyin"


ALL_PLATFORMS: frozenset[str] = frozenset(PlatformId)
PLATFORM_COOKIE_DOMAINS: dict[str, tuple[str, ...]] = {
    PlatformId.BILIBILI: ("bilibili.com", "biliapi.net", "biliapi.com"),
    PlatformId.BAIDU: ("baidu.com",),
    PlatformId.XHS: ("xiaohongshu.com", "xhscdn.com"),
    PlatformId.DOUYIN: ("douyin.com",),
}

# 下载与发布分别使用各自的领取协议，不使用通用任务领取接口。
TASK_TYPE_MATERIAL_DOWNLOAD = "material_download_task"
TASK_TYPE_PUBLICATION = "publication"


class PublicationStatus(StrEnum):
    """Cloud 定义的发布任务 9 态状态；Agent 只消费和报告，不自行裁决。"""

    PENDING = "pending"
    QUEUED = "queued"
    RUNNING = "running"
    UNCERTAIN = "uncertain"
    REVIEWING = "reviewing"
    SCHEDULED = "scheduled"
    FAILED = "failed"
    PUBLISHED = "published"
    CANCELLED = "cancelled"


class PublicationStage(StrEnum):
    """Cloud 执行尝试的阶段，区别于本机提交屏障。"""

    CLAIMED = "claimed"
    PREPARING = "preparing"
    READY = "ready"
    SUBMITTING = "submitting"


class PublicationPhase(StrEnum):
    """本地执行阶段；重启后只用于核实，不授权继续点击。"""

    CLAIMED = "claimed"
    PREPARED = "prepared"
    SUBMITTING = "submitting"
    CLICK_STARTED = "click_started"
    RESULT_SAVED = "result_saved"
    SETTLED = "settled"


class PublicationCheckpointStatus(StrEnum):
    OPEN = "publication_open"
    RESULT = "publication_result"
    SETTLED = "publication_settled"


class PublicationReport(StrEnum):
    REPORT = "report"
    COMPLETE = "complete"


PUBLICATION_REPORT_OPERATIONS = tuple(PublicationReport)
PUBLICATION_RESULT_STATUSES = (
    PublicationStatus.REVIEWING, PublicationStatus.SCHEDULED, PublicationStatus.FAILED, PublicationStatus.UNCERTAIN,
)
PUBLICATION_RESOLVED_STATUSES = (PublicationStatus.REVIEWING, PublicationStatus.SCHEDULED, PublicationStatus.PUBLISHED, PublicationStatus.FAILED, PublicationStatus.CANCELLED)
PUBLICATION_SETTLED_STATUSES = (
    PublicationStatus.PUBLISHED, PublicationStatus.REVIEWING, PublicationStatus.SCHEDULED, PublicationStatus.FAILED,
    PublicationStatus.CANCELLED,
)
# 10 类分类前缀标准错误码 / 阻塞码（与 Cloud contracts/cloud-error-codes/v1/publish.yaml 对齐）
CODE_AGENT_DOWNLOAD_FAILED = "agent_download_failed"
CODE_AGENT_HEARTBEAT_TIMEOUT = "agent_heartbeat_timeout"
CODE_AGENT_STOPPED_PRE_SUBMIT = "agent_stopped_pre_submit"
CODE_BROWSER_SERVICE_UNAVAILABLE = "browser_service_unavailable"
CODE_BROWSER_OPEN_UNCONFIRMED = "browser_open_unconfirmed"
CODE_BROWSER_CLOSE_UNCONFIRMED = "browser_close_unconfirmed"
CODE_BROWSER_CLOSED_UNEXPECTEDLY = "browser_closed_unexpectedly"
CODE_BROWSER_UPLOAD_TIMEOUT = "browser_upload_timeout"
CODE_BROWSER_DOM_BROKEN = "browser_dom_broken"
CODE_NETWORK_CONNECTION_FAILED = "network_connection_failed"
CODE_NETWORK_TIMEOUT = "network_timeout"
CODE_ACCOUNT_NOT_LOGGED_IN = "account_not_logged_in"
CODE_ACCOUNT_AUTH_EXPIRED = "account_auth_expired"
CODE_ACCOUNT_UID_MISMATCH = "account_uid_mismatch"
CODE_PLATFORM_CAPTCHA_REQUIRED = "platform_captcha_required"
CODE_PLATFORM_DRAFT_EXISTS = "platform_draft_exists"
CODE_PLATFORM_COVER_REJECTED = "platform_cover_rejected"
CODE_PLATFORM_SCHEDULE_INVALID = "platform_schedule_invalid"
CODE_PLATFORM_TAG_REJECTED = "platform_tag_rejected"
CODE_CONTENT_INPUT_CHANGED = "content_input_changed"
CODE_SUBMIT_MANUAL_PENDING = "submit_manual_pending"
CODE_SUBMIT_RESULT_UNCERTAIN = "submit_result_uncertain"

PUBLICATION_RESULT_UNCERTAIN = CODE_SUBMIT_RESULT_UNCERTAIN
PUBLICATION_RESULT_UNCERTAIN_MESSAGE = "投稿结果尚未核实，请核对原账号后台后再补录结案。"
PUBLICATION_MANUAL_SUBMISSION_PENDING = CODE_SUBMIT_MANUAL_PENDING
PUBLICATION_CLOSE_UNCONFIRMED_MESSAGE = "窗口关闭尚未确认，请核对并关闭原浏览器窗口后再重试。"
DEFAULT_PUBLICATION_HEARTBEAT_SECONDS = 15.0
DEFAULT_PUBLICATION_POLL_SECONDS = 5.0
DEFAULT_PUBLICATION_AUTOMATIC_SLOTS = 5
DEFAULT_PUBLICATION_WINDOW_SLOTS = 10

# Agent modes.
AGENT_MODE_LOCAL = "local"
AGENT_MODE_CLOUD = "cloud"

# Agent status.
AGENT_STATUS_ONLINE = "online"
AGENT_STATUS_DRAINING = "draining"
AGENT_STATUS_IDLE = "idle"
AGENT_STATUS_RUNNING = "running"

# Default network endpoints.
DEFAULT_CLOUD_BASE_URL = "http://127.0.0.1:8188"
DEFAULT_LOCAL_API_HOST = "127.0.0.1"
DEFAULT_LOCAL_API_PORT = 8765
DEFAULT_BITBROWSER_API_URL = "http://127.0.0.1:54345"
DEFAULT_BITBROWSER_TIMEOUT = 5.0

# How long a caller that explicitly asked to reuse may be served an earlier
# profile scan. `GET /api/v1/status?scan=reuse` is the only way to ask; the live
# scan stays the default because the account id it carries is what the bind
# flow acts on.
BITBROWSER_SCAN_REUSE_SECONDS = 300.0

# Log retention (CHG-057 T-07, rewritten by CHG-058 T-02; the rulings 六 and 三).
# Two bounds remain: a record too large for one line is truncated and marked
# rather than allowed to grow the file, and a rolled file older than 14 days is
# deleted. Neither bounds volume -- how long history stays is bounded, how much of
# it there is is not.
#
# The single-file cap (20 MB) and the three files' shared total (400 MB) are
# gone. The user's 2026-09-24 ruling is explicit that volume is not bounded --
# only how long history is kept ("不需要控制总量，只需要控制能保留多少天超过7天
# 或14天自动删除"). 1 MiB is the answer to CHG-058 Q-01: large enough for any real
# traceback, and the same number the Desktop truncates at, so a line that is
# marked on one side is marked at the same length on the other.
DEFAULT_LOG_MAX_RECORD_BYTES = 1024 * 1024
DEFAULT_LOG_RETENTION_DAYS = 14

# Storage and Cloud routing. These are separate from the application's build mode.
class Environment(StrEnum):
    DEV = 'dev'
    TEST = 'test'
    PRE = 'pre'
    PROD = 'prod'

ENVIRONMENTS = frozenset(Environment)
CLOUD_ENVS = ENVIRONMENTS
DEFAULT_ENVIRONMENT = Environment.DEV
DEFAULT_CLOUD_ENV = Environment.DEV
DEFAULT_DB_NAME = 'local-agent.sqlite3'
DEFAULT_DATABASE_SYNCHRONOUS = 'FULL'
DEFAULT_DATABASE_TIMEOUT_SECONDS = 5.0
SAVE_DIRECTORY_KEY = 'download.save_directory'

DATABASE_RETRY_INTERVAL_SECONDS = 0.01
DEFAULT_EXECUTION_TIMEOUT_SECONDS = 300

PUBLICATION_INPUT_CHANGED = CODE_CONTENT_INPUT_CHANGED
PUBLICATION_NOT_SUBMITTED = CODE_AGENT_STOPPED_PRE_SUBMIT
LEGACY_PUBLICATION_INPUT_CHANGED = "PUBLICATION_INPUT_CHANGED"
