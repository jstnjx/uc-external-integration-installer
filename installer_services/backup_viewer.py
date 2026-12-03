"""Read-only, short-lived authenticated portable backup inspection."""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import shutil
import tarfile
import tempfile
import threading
import time
from pathlib import PurePosixPath

from .disaster import decrypt_stream, FILES, TREES

TTL = 15 * 60
MAX_ENTRIES = 500000
MAX_PREVIEW = 1024 * 1024
MAX_DOWNLOAD = 32 * 1024 * 1024
MAX_UNCOMPRESSED = 128 * 1024**3


class ViewerBusy(Exception):
    pass


class ViewerExpired(Exception):
    pass


class BackupView:
    def __init__(self, source, password, directory, name):
        self.lock = threading.RLock()
        self.closed = False
        self.name = name
        self.expires = time.monotonic() + TTL
        self.file = tempfile.TemporaryFile(dir=directory)
        self.tar = None
        self.entries = {}
        self.children = {"": {}}
        try:
            source.seek(0, os.SEEK_END)
            if source.tell() > shutil.disk_usage(directory).free - 64 * 1024**2:
                raise ValueError("Insufficient free space to inspect this backup")
            decrypt_stream(source, self.file, password)
            self.file.seek(0)
            self.tar = tarfile.open(fileobj=self.file, mode="r:gz")
            total = 0
            seen = set()
            for member in self.tar:
                path = PurePosixPath(member.name)
                parts = path.parts
                normalized = path.as_posix()
                if (not parts or path.is_absolute() or ".." in parts or "\\" in member.name
                        or any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in member.name)
                        or normalized in seen or len(normalized) > 4096 or len(parts) > 128):
                    raise ValueError("Unsafe or duplicate archive path")
                root = parts[0]
                if not (root in TREES or (root in FILES | {"manifest.json"} and len(parts) == 1)
                        or (root == "images" and len(parts) == 2 and parts[1].endswith(".tar"))):
                    raise ValueError("Unexpected portable backup entry")
                if not (member.isfile() or member.isdir() or member.issym() or member.islnk()):
                    raise ValueError("Unsupported archive member")
                seen.add(normalized)
                total += member.size
                if len(seen) > MAX_ENTRIES or total > MAX_UNCOMPRESSED:
                    raise ValueError("Backup exceeds viewer indexing limits")
                self.entries[normalized] = member
                for index in range(len(parts)):
                    parent = "/".join(parts[:index])
                    child = "/".join(parts[:index+1])
                    last = index == len(parts)-1
                    kind = ("folder" if member.isdir() else "file" if member.isfile() else "link") if last else "folder"
                    row = {"name": parts[index], "path": child, "kind": kind,
                           "size": member.size if last and member.isfile() else 0}
                    self.children.setdefault(parent, {})[child] = row
                    if kind == "folder":
                        self.children.setdefault(child, {})
                if len(self.children) > MAX_ENTRIES:
                    raise ValueError("Too many archive directories")
            for path in self.children:
                if path in self.entries and not self.entries[path].isdir():
                    raise ValueError("Archive contains conflicting file and directory paths")
            if not all(name in self.entries and self.entries[name].isfile()
                       for name in ("manifest.json", "state.json")):
                raise ValueError("Missing portable backup metadata")
            self.expires = time.monotonic() + TTL
        except BaseException:
            self.close()
            raise

    def close(self):
        with self.lock:
            self.closed = True
            if self.tar is not None:
                self.tar.close()
            self.file.close()
            self.entries.clear()
            self.children.clear()

    def check(self):
        if self.closed or time.monotonic() >= self.expires:
            raise ViewerExpired()

    def listing(self, folder, offset, query):
        with self.lock:
            self.check()
            if folder not in self.children:
                raise FileNotFoundError("Folder not found")
            rows = sorted((row for row in self.children[folder].values()
                           if query.casefold() in row["name"].casefold()),
                          key=lambda row: (row["kind"] != "folder", row["name"].casefold()))
            return {"folder": folder, "entries": rows[offset:offset+200],
                    "total": len(rows), "offset": offset}

    def read(self, path, limit):
        with self.lock:
            self.check()
            member = self.entries.get(path)
            if member is None or not member.isfile():
                raise FileNotFoundError("Regular file not found")
            if member.size > limit:
                raise ValueError("File exceeds the viewer size limit")
            with self.tar.extractfile(member) as stream:
                return stream.read(limit+1)


class BackupViews:
    def __init__(self):
        self.lock = threading.Lock()
        self.rows = {}
        self.slots = threading.BoundedSemaphore(2)

    @staticmethod
    def owner(auth):
        return hashlib.sha256(auth.encode()).digest()

    def open(self, source, password, directory, name, auth):
        if not self.slots.acquire(blocking=False):
            raise ViewerBusy()
        try:
            view = BackupView(source, password, directory, name)
        except BaseException:
            self.slots.release()
            raise
        ticket = secrets.token_urlsafe(32)
        with self.lock:
            self.rows[ticket] = (self.owner(auth), view)
        timer = threading.Timer(TTL, self.expire, args=(ticket,))
        timer.daemon = True
        timer.start()
        return ticket, view

    def expire(self, ticket):
        with self.lock:
            row = self.rows.pop(ticket, None)
        if row:
            try:
                row[1].close()
            finally:
                self.slots.release()

    def get(self, ticket, auth):
        with self.lock:
            row = self.rows.get(ticket)
        if row is None or not hmac.compare_digest(row[0], self.owner(auth)):
            raise ViewerExpired()
        row[1].check()
        return row[1]

    def close(self, ticket, auth):
        self.get(ticket, auth)
        self.expire(ticket)
