"""Disk-backed content-addressed cache (CAS) for immutable publication media.

Blobs are stored by SHA-256 at `<root>/<sha[:2]>/<sha>` and hard-linked into
per-attempt publication folders so repeated publishes or retries of the same
video/cover incur zero re-download and zero duplicate disk usage.
"""

from __future__ import annotations

import os
import secrets
import shutil
import threading
import time
from pathlib import Path
from typing import Callable

DEFAULT_MAX_BYTES = 10 * 1024 * 1024 * 1024  # 10 GiB
DEFAULT_MAX_AGE_SECONDS = 14 * 24 * 3600  # 14 days
_HEX_CHARS = frozenset("0123456789abcdef")


def _valid_sha256(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in _HEX_CHARS for c in value)


def _link_or_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if dst.exists() or dst.is_symlink():
        dst.unlink()
    try:
        os.link(src, dst)
        return
    except OSError:
        # Cross-device link (EXDEV) or unsupported filesystem: fall back to atomic copy.
        tmp = dst.with_suffix(dst.suffix + ".copy")
        try:
            shutil.copyfile(src, tmp)
            os.chmod(tmp, 0o600)
            os.replace(tmp, dst)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise


class BlobCache:
    """Thread-safe disk CAS with LRU size and TTL eviction."""

    def __init__(
        self,
        root: Path,
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
        max_age_seconds: int = DEFAULT_MAX_AGE_SECONDS,
    ) -> None:
        self.root = Path(root)
        self.max_bytes = max(0, int(max_bytes))
        self.max_age_seconds = max(0, int(max_age_seconds))
        self._lock = threading.Lock()

    def blob_path(self, sha256: str) -> Path:
        return self.root / sha256[:2] / sha256

    def materialize(
        self,
        grant: dict,
        target: Path,
        *,
        fetch: Callable,
        current: Callable[[], bool] = lambda: True,
        deadline: float | None = None,
        on_fallback: Callable[[str], None] = lambda _: None,
    ) -> bool:
        """Ensure `target` contains the verified blob described by `grant`.

        Returns True on cache hit and False when downloaded from remote storage.
        """
        size = grant.get("size")
        digest = grant.get("sha256")
        if type(size) is not int or size <= 0 or not _valid_sha256(digest):
            fetch(grant, target, current=current, deadline=deadline, on_fallback=on_fallback)
            return False

        blob = self.blob_path(digest)
        try:
            st = blob.stat()
            if blob.is_file() and st.st_size == size:
                try:
                    os.utime(blob, None)
                except OSError:
                    pass
                _link_or_copy(blob, target)
                return True
        except OSError:
            pass

        blob.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = blob.parent / f"{digest}.tmp-{secrets.token_hex(6)}"
        try:
            fetch(grant, tmp, current=current, deadline=deadline, on_fallback=on_fallback)
            try:
                os.chmod(tmp, 0o444)
            except OSError:
                pass
            os.replace(tmp, blob)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise

        _link_or_copy(blob, target)
        self.evict()
        return False

    def _scan_blobs(self) -> list[tuple[Path, int, float]]:
        if not self.root.exists():
            return []
        entries: list[tuple[Path, int, float]] = []
        for dirpath, _dirnames, filenames in os.walk(self.root):
            base = Path(dirpath)
            for name in filenames:
                if ".tmp-" in name or not _valid_sha256(name):
                    continue
                path = base / name
                try:
                    st = path.stat()
                except OSError:
                    continue
                if path.is_file():
                    entries.append((path, st.st_size, st.st_mtime))
        return entries

    def stats(self) -> dict[str, int]:
        entries = self._scan_blobs()
        total = sum(item[1] for item in entries)
        return {
            "count": len(entries),
            "total_bytes": total,
            "max_bytes": self.max_bytes,
            "max_age_days": self.max_age_seconds // 86400 if self.max_age_seconds > 0 else 0,
        }

    def evict(self, *, now: float | None = None) -> tuple[int, int]:
        """Evict expired entries first, then oldest entries over max_bytes."""
        with self._lock:
            entries = self._scan_blobs()
            if not entries:
                return 0, 0
            current_ts = time.time() if now is None else float(now)
            removed = 0
            freed = 0
            remaining: list[tuple[Path, int, float]] = []
            for path, size, mtime in entries:
                if self.max_age_seconds > 0 and (current_ts - mtime) > self.max_age_seconds:
                    try:
                        path.unlink()
                        removed += 1
                        freed += size
                    except OSError:
                        remaining.append((path, size, mtime))
                else:
                    remaining.append((path, size, mtime))

            total = sum(item[1] for item in remaining)
            if self.max_bytes > 0 and total > self.max_bytes:
                remaining.sort(key=lambda item: item[2])
                for path, size, _mtime in remaining:
                    if total <= self.max_bytes:
                        break
                    try:
                        path.unlink()
                        total -= size
                        removed += 1
                        freed += size
                    except OSError:
                        continue
            self._prune_empty_dirs()
            return removed, freed

    def clear(self) -> dict[str, int]:
        """Remove all cached blobs from disk.

        In-flight publication attempts hold their own hard links in per-attempt
        directories, so unlinking cached entries never interrupts active runs.
        """
        with self._lock:
            entries = self._scan_blobs()
            removed = 0
            freed = 0
            for path, size, _mtime in entries:
                try:
                    path.unlink()
                    removed += 1
                    freed += size
                except OSError:
                    continue
            self._prune_empty_dirs()
            remaining = self._scan_blobs()
            return {
                "removed_count": removed,
                "freed_bytes": freed,
                "count": len(remaining),
                "total_bytes": sum(item[1] for item in remaining),
            }

    def _prune_empty_dirs(self) -> None:
        if not self.root.exists():
            return
        for child in self.root.iterdir():
            if child.is_dir():
                try:
                    child.rmdir()
                except OSError:
                    pass
