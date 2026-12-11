"""Cross-platform private filesystem helpers."""

from __future__ import annotations

import os
from pathlib import Path


def write_private_file(path: Path, data: bytes | str) -> None:
    """Write a private file (owner-only 0o600 on POSIX, binary-safe on Windows)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
    payload = data.encode("utf-8") if isinstance(data, str) else data
    descriptor = os.open(path, flags, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        if hasattr(os, "fchmod"):
            os.fchmod(stream.fileno(), 0o600)
        stream.write(payload)


__all__ = ["write_private_file"]
