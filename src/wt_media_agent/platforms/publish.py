"""Public publication boundary: fixed local inputs, execution control and receipt."""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, TypedDict

from wt_media_agent.runtime.constants import PublishMethod


class PublicationInputError(RuntimeError):
    """Publication input or execution control does not permit the next action."""


class PublicationCoverPreviewUnavailable(PublicationInputError):
    def __init__(self):
        super().__init__('平台未确认所选封面的预览。请核对封面后重新执行。')


class PublicationAccountActionRequired(PublicationInputError):
    """An explicitly detected login or verification requirement."""

    def __init__(self, *, verification: bool = False, login_status: str | None = None):
        self.verification = bool(verification)
        self.login_status = login_status
        reason = '平台要求安全验证' if verification else '发布账号未登录或登录已失效'
        super().__init__(f'{reason}，请在账号窗口处理后重试。')


class PublicationAccountUidMismatch(PublicationInputError):
    """Observed logged-in account UID does not match the task account."""


class PublicationTagRejected(PublicationInputError):
    """The platform explicitly rejected configured tags; no upstream text."""
    def __init__(self, position: int | None = None):
        if position is not None and (type(position) is not int or not 1 <= position <= 10):
            raise ValueError('invalid tag position')
        self.position = position
        super().__init__(self.operator_message)

    @property
    def operator_message(self) -> str:
        if self.position is None:
            return 'B站未接受所有标签，本次尚未投稿。请调整标签后重新安排发布。'
        return f'平台未接受第{self.position}个标签，本次尚未投稿。请核对标签配置后重新安排发布。'


class ExistingPublicationDraft(PublicationInputError):
    """A platform restored an unsent video that this attempt cannot own."""


class PublicationScheduleUnavailable(PublicationInputError):
    @property
    def operator_message(self) -> str:
        return '百家号无法选择原预约时间。本次未投稿。百家号要求至少提前 1 小时预约，请复制任务并设置新的预约时间。'


@contextmanager
def publication_field(label, *, check, incomplete, errors):
    """Record recoverable field errors only in an owned manual editor."""
    if incomplete is None:
        yield
        return

    from playwright.sync_api import Error as PlaywrightError

    check()
    try:
        yield
    except (PlaywrightError, *errors):
        check()
        incomplete.append(label)


PLATFORM_TIMEZONE = timezone(timedelta(hours=8))


def parse_scheduled_publish_at(value: str | None) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError('scheduled_publish_at must be an RFC3339 timestamp')
    match = re.fullmatch(
            r'[0-9]{4}-[0-9]{2}-[0-9]{2}T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]'
            r'(?:\.(?P<fraction>[0-9]+))?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])', value)
    if match is None:
        raise ValueError('scheduled_publish_at must be an RFC3339 timestamp')
    if value[17:19] != '00' or (match['fraction'] or '').strip('0'):
        raise ValueError('scheduled_publish_at requires exact minute precision')
    return datetime.fromisoformat(value).astimezone(PLATFORM_TIMEZONE)


@dataclass(frozen=True)
class PublishPayload:
    video: Path
    cover: Path
    content: Mapping[str, Any]
    platform_uid: str
    portrait_cover: Path | None = None
    space_cover: Path | None = None
    scheduled_publish_at: datetime | None = None


class PublishReceipt(TypedDict):
    platform_work_id: str


@dataclass(frozen=True)
class ManualPublishReceipt:
    id: str
    scheduled_unix: int


@dataclass(frozen=True)
class PublishControl:
    stopped: Callable[[], bool]
    on_prepared: Callable[[], None]
    before_submit: Callable[[], None]
    # Runner proves the previous same-input attempt safely ended before submit.
    replace_matching_draft: bool = False
    on_tag_skipped: Callable[[int], None] | None = None
    on_activity: Callable[[str], None] | None = None
    auto_submit: bool = True
    on_field_incomplete: Callable[[str], None] | None = None
    on_manual_receipt: Callable[[ManualPublishReceipt | None], None] | None = None
    on_manual_ready: Callable[[], None] | None = None

    def check_stopped(self) -> None:
        if self.stopped():
            raise PublicationInputError('publication execution stopped')


class Publisher(Protocol):
    def publish(self, payload: PublishPayload, control: PublishControl, *,
                method: PublishMethod = PublishMethod.BROWSER) -> PublishReceipt | None: ...
