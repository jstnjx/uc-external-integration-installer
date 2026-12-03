"""Retained configuration and persistent-data snapshots from stopped deployments."""
from __future__ import annotations

import io
import json
import os
import re
import tarfile
import time
import uuid
from pathlib import Path

from .advanced import instance_name
from .disaster import private_dir
from .deployment import _sync_dir

SNAPSHOT = re.compile(r"\d{8}T\d{6}Z-[a-f0-9]{8}\.tar\.gz\Z")


def instance_root(root, iid):
    return private_dir(private_dir(root) / instance_name(iid))


def list_snapshots(root, iid):
    directory = instance_root(root, iid)
    return sorted((p for p in directory.iterdir() if SNAPSHOT.fullmatch(p.name)
                   and p.is_file() and not p.is_symlink()), key=lambda p:(p.stat().st_mtime_ns,p.name), reverse=True)


def snapshot_path(root, iid, filename):
    if not SNAPSHOT.fullmatch(filename):
        raise ValueError("Invalid snapshot name")
    path = instance_root(root, iid) / filename
    if not path.is_file() or path.is_symlink():
        raise FileNotFoundError("Snapshot not found")
    return path


def retain_snapshot(root, iid, journal, previous, retain=5):
    """Use the P0 stopped-container snapshot, not mutable live configuration."""
    directory = instance_root(root, iid)
    name = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + uuid.uuid4().hex[:8] + ".tar.gz"
    destination = directory / name
    tmp = directory / ("." + name + ".tmp")
    try:
        with tmp.open("xb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            with tarfile.open(fileobj=stream, mode="w:gz", compresslevel=3) as tar:
                payload = json.dumps(previous).encode()
                info = tarfile.TarInfo(iid + "/instance.json")
                info.size, info.mode = len(payload), 0o600
                tar.addfile(info, io.BytesIO(payload))
                for section in ("config", "integration-data"):
                    source = journal.directory / section
                    if source.exists():
                        tar.add(source, arcname=iid + "/" + section)
                    else:
                        info = tarfile.TarInfo(iid + "/" + section)
                        info.type = tarfile.DIRTYPE
                        info.mode = 0o700
                        tar.addfile(info)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, destination)
        _sync_dir(directory)
        for old in list_snapshots(root, iid)[retain:]:
            old.unlink()
        return destination
    finally:
        tmp.unlink(missing_ok=True)
