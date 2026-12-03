"""Backup archive creation shared by full and per-instance backups."""
from __future__ import annotations

import io
import copy
import tarfile
import tempfile
import os
import shutil
from pathlib import Path, PurePosixPath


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

def safe_extract(tar: tarfile.TarFile, dest: Path, only: str | None = None):
    """Extract selected archive members with Python's safe data filter."""
    if not hasattr(tarfile, "data_filter"):
        raise RuntimeError("Update Python to a security-patched version with tarfile.data_filter")
    selected = [m for m in tar.getmembers()
                if not only or m.name == only or m.name.startswith(only.rstrip("/") + "/")]
    tar.extractall(dest.resolve(), members=selected, filter="data")


def restore_backup(data: bytes, dest: Path):
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tar:
        for section in ("state.json", "config", "integration-data"):
            safe_extract(tar, dest, only=section)


def restore_instance_backup(data, destinations: dict[str, Path], replace=False):
    """Restore data from an instance backup, including backups of another instance."""
    if not hasattr(tarfile, "data_filter"):
        raise RuntimeError("Update Python to a security-patched version with tarfile.data_filter")
    source = io.BytesIO(data) if isinstance(data, bytes) else data
    with tarfile.open(fileobj=source, mode="r:*") as tar:
        selected = {section: [] for section in destinations}
        roots = set()
        present = set()
        for member in tar.getmembers():
            path = PurePosixPath(member.name)
            parts = path.parts
            if path.is_absolute() or ".." in parts:
                raise ValueError("Unsafe archive member path")
            if len(parts) < 2 or parts[1] not in destinations:
                continue
            root, section = parts[:2]
            roots.add(root)
            present.add(section)
            if len(parts) == 2:
                continue
            item = copy.copy(member)
            item.name = "/".join(parts[2:])
            if item.islnk():
                link = PurePosixPath(item.linkname)
                if link.is_absolute() or ".." in link.parts or link.parts[:2] != (root, section):
                    raise ValueError("Unsafe archive hard link")
                item.linkname = "/".join(link.parts[2:])
            selected[section].append(item)
        if len(roots) != 1:
            raise ValueError("Expected exactly one instance backup")
        # Hard links must follow their source file; resolve relative targets
        # through tarfile's safe filter and never follow a link outside dest.
        for section, members in selected.items():
            if section not in present:
                continue  # older partial backups must not erase absent sections
            dest = destinations[section]
            if dest.is_symlink():
                raise ValueError("Persistent data root cannot be a symbolic link")
            if not replace:
                dest.mkdir(parents=True, exist_ok=True)
                tar.extractall(dest.resolve(), members=members, filter="data")
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".restore-", dir=dest.parent) as temp:
                staged = Path(temp) / "data"
                staged.mkdir()
                tar.extractall(staged, members=members, filter="data")
                if dest.exists():
                    shutil.rmtree(dest)
                os.replace(staged, dest)
