"""Backup archive creation shared by full and per-instance backups."""
from __future__ import annotations

import io
import tarfile
from pathlib import Path


def backup_archive(paths: dict[str, Path], files: dict[str, bytes] | None = None) -> io.BytesIO:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, value in (files or {}).items():
            info = tarfile.TarInfo(name)
            info.size = len(value)
            info.mode = 0o600
            tar.addfile(info, io.BytesIO(value))
        for name, path in paths.items():
            if path.exists():
                tar.add(str(path), arcname=name)
    buf.seek(0)
    return buf
