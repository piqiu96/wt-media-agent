"""Download immutable resources through the basic client and verify local bytes."""
import hashlib
import math
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from pathlib import Path
from threading import Event
from urllib.parse import urlsplit

from wt_media_agent.clients.transfer.source import open_source

READ_BYTES = 128 * 1024
PARALLEL_MIN_BYTES = 32 * 1024 * 1024
PARALLEL_RANGES = 4


class ResourceVerificationError(RuntimeError):
    """Invalid input or bytes; signed addresses must never appear in errors."""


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
    for chunk in _read_chunks(response, check_current):
        received += len(chunk)
        if received > size:
            raise ResourceVerificationError('resource exceeds frozen size')
        stream.write(chunk)
        if sha is not None:
            sha.update(chunk)
    if received != size:
        raise ResourceVerificationError('resource size differs')


def _download_ranges(url, part, size, check_current, timeout):
    stopped = Event()

    def check_range():
        check_current()
        if stopped.is_set():
            raise ResourceVerificationError('another resource range stopped')

    def fetch(start, end):
        check_range()
        with closing(open_source(url, start, end=end, timeout=timeout())) as response:
            if not response.range_honoured:
                raise RangeIgnored()
            if response.total_bytes != size:
                raise ResourceVerificationError('resource range differs from frozen size')
            with part.open('r+b') as stream:
                stream.seek(start)
                _write_stream(response, stream, end - start + 1, check_range)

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


def download_verified(grant: dict, target: Path, *, current=lambda: True, deadline=None):
    """The grant remains in memory. Size and digest are checked from actual bytes."""
    raw=grant.get('url'); size=grant.get('size'); digest=grant.get('sha256')
    u=urlsplit(raw) if isinstance(raw,str) else None
    if u is None or u.scheme!='https' or not u.hostname or u.username or u.password or type(size) is not int or size<=0 or not isinstance(digest,str) or len(digest)!=64 or any(c not in '0123456789abcdef' for c in digest):
        raise ResourceVerificationError('invalid single-object download grant')
    deadline = time.monotonic() + 900.0 if deadline is None else deadline
    if type(deadline) not in (int, float) or not math.isfinite(deadline):
        raise ResourceVerificationError('invalid resource deadline')
    def check_current():
        if not current() or time.monotonic() >= deadline:
            raise ResourceVerificationError('resource preparation stopped or exceeded deadline')

    def timeout():
        return min(30.0, max(.001, deadline - time.monotonic()))

    check_current()
    target.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    part = target.with_suffix(target.suffix + '.part')
    sha = hashlib.sha256()
    try:
        parallel = size >= PARALLEL_MIN_BYTES
        if parallel:
            try:
                _download_ranges(raw, part, size, check_current, timeout)
            except RangeIgnored:
                parallel = False
        if parallel:
            with part.open('rb') as stream:
                for chunk in _read_chunks(stream, check_current):
                    sha.update(chunk)
        else:
            check_current()
            with closing(open_source(raw, timeout=timeout())) as response, part.open('wb') as stream:
                part.chmod(0o600)
                _write_stream(response, stream, size, check_current, sha)
        if sha.hexdigest() != digest:
            raise ResourceVerificationError('resource digest differs')
        check_current()
        part.replace(target)
    except Exception:
        part.unlink(missing_ok=True)
        # Never surface a signed address, including urllib's redirect errors.
        raise ResourceVerificationError('resource download or verification failed') from None
