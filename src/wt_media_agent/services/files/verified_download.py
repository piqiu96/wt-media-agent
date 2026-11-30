"""Download immutable resources through the basic client and verify local bytes."""
import errno
import hashlib
import math
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from pathlib import Path
from threading import Event
from urllib.parse import urlsplit

from wt_media_agent.clients.transfer.source import SourceStalledError, SourceUnavailableError, open_source

READ_BYTES = 128 * 1024
PARALLEL_MIN_BYTES = 32 * 1024 * 1024
PARALLEL_RANGES = 4


class ResourceVerificationError(RuntimeError):
    """Invalid input or bytes; signed addresses must never appear in errors."""


class _IntegrityError(ResourceVerificationError):
    """Received bytes or metadata do not match the frozen resource."""


class RangeIgnored(Exception):
    """The source returned a full body to a bounded range request."""


def _read_chunks(response, check_current):
    read = getattr(response, 'read_available', response.read)
    while True:
        check_current()
        chunk = read(READ_BYTES)
        check_current()
        if not chunk:
            return
        yield chunk


def _write_stream(response, stream, size, check_current, sha=None):
    received = 0
    try:
        for chunk in _read_chunks(response, check_current):
            received += len(chunk)
            if received > size:
                break
            stream.write(chunk)
            if sha is not None:
                sha.update(chunk)
    except SourceStalledError:
        raise ResourceVerificationError(f'HTTP 响应体读取中断或超时（预计 {size} 字节，已收到 {received} 字节）') from None
    if received != size:
        expected = '任务快照' if sha is not None else '请求分段'
        observed = '至少收到' if received > size else '实际收到'
        raise _IntegrityError(f'字节数校验失败（{expected} {size} 字节，HTTP 响应体{observed} {received} 字节）')


def _download_ranges(url, part, size, check_current, timeout):
    stopped = Event()

    def check_range():
        check_current()
        if stopped.is_set():
            raise RangeIgnored()

    def fetch(start, end):
        check_range()
        try:
            with closing(open_source(url, start, end=end, timeout=timeout())) as response:
                if not response.range_honoured:
                    raise RangeIgnored()
                if response.total_bytes != size:
                    raise _IntegrityError(f'总字节数校验失败（任务快照 {size} 字节，HTTP Content-Range {response.total_bytes} 字节）')
                with part.open('r+b') as stream:
                    stream.seek(start)
                    _write_stream(response, stream, end - start + 1, check_range)
        except (RangeIgnored, SourceUnavailableError, SourceStalledError, ResourceVerificationError) as error:
            raise _IntegrityError(f'请求字节 {start}–{end}：{_download_failure(error)}') from None

    with part.open('wb') as stream:
        part.chmod(0o600)
        stream.truncate(size)
    boundaries = [size * index // PARALLEL_RANGES for index in range(PARALLEL_RANGES + 1)]
    with ThreadPoolExecutor(max_workers=PARALLEL_RANGES, thread_name_prefix='publication-download') as pool:
        futures = [pool.submit(fetch, start, stop - 1) for start, stop in zip(boundaries, boundaries[1:])]
        try:
            for future in as_completed(futures):
                future.result()
        finally:
            stopped.set()


def _require_digest(sha, expected):
    actual = sha.hexdigest()
    if actual != expected:
        raise _IntegrityError(f'SHA-256 校验失败（任务快照 {expected}，下载文件 {actual}）')


def _download_failure(error):
    # Build messages from known codes only. Exception text can contain a signed URL.
    if isinstance(error, ResourceVerificationError):
        return error
    if isinstance(error, RangeIgnored):
        return ResourceVerificationError('请求分段 HTTP 206，存储服务返回完整响应 HTTP 200')
    if isinstance(error, SourceUnavailableError):
        status = error.http_status
        if error.content_range is not None:
            start, end, total = (value if value is not None else '不可读' for value in error.content_range)
            return ResourceVerificationError(f'HTTP {status} 分段响应头 Content-Range 不匹配（返回起点 {start}，终点 {end}，总大小 {total}）')
        message = f'存储请求返回 HTTP {status}' if status else '存储响应无效或下载地址不可用'
        return ResourceVerificationError(message)
    if isinstance(error, SourceStalledError):
        return ResourceVerificationError('下载连接中断或超时')
    if isinstance(error, OSError):
        message = '本机磁盘空间不足' if error.errno == errno.ENOSPC else f'本机文件操作失败（errno {error.errno}）'
        return ResourceVerificationError(message)
    return ResourceVerificationError('资源下载或校验失败')


def download_verified(grant: dict, target: Path, *, current=lambda: True, deadline=None, on_fallback=lambda _: None):
    """Download by ranges when possible and verify the exact immutable file before use."""
    raw, size, digest = grant.get('url'), grant.get('size'), grant.get('sha256')
    try:
        url = urlsplit(raw) if isinstance(raw, str) else None
    except ValueError:
        url = None
    if (url is None or url.scheme != 'https' or not url.hostname or url.username or url.password
            or type(size) is not int or size <= 0 or not isinstance(digest, str)
            or len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest)):
        raise ResourceVerificationError('下载授权无效')
    deadline = time.monotonic() + 900.0 if deadline is None else deadline
    if type(deadline) not in (int, float) or not math.isfinite(deadline):
        raise ResourceVerificationError('下载时限无效')

    def check_current():
        if not current():
            raise ResourceVerificationError('任务已停止，取消下载')
        if time.monotonic() >= deadline:
            raise ResourceVerificationError('资源准备已超时')

    def timeout():
        return min(30.0, max(.001, deadline - time.monotonic()))

    part = target.with_suffix(target.suffix + '.part')
    check_current()
    try:
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        use_full_request = size < PARALLEL_MIN_BYTES
        if not use_full_request:
            try:
                _download_ranges(raw, part, size, check_current, timeout)
                sha = hashlib.sha256()
                with part.open('rb') as stream:
                    for chunk in _read_chunks(stream, check_current):
                        sha.update(chunk)
                _require_digest(sha, digest)
            except (RangeIgnored, SourceUnavailableError, SourceStalledError, _IntegrityError) as error:
                # All range workers have left before the full request truncates the part.
                check_current()
                on_fallback(str(_download_failure(error)))
                use_full_request = True
        if use_full_request:
            check_current()
            sha = hashlib.sha256()
            with closing(open_source(raw, timeout=timeout())) as response, part.open('wb') as stream:
                part.chmod(0o600)
                _write_stream(response, stream, size, check_current, sha)
            _require_digest(sha, digest)
        check_current()
        part.replace(target)
    except Exception as error:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass  # Preserve the original failure, including when the filesystem is unavailable.
        raise _download_failure(error) from None
