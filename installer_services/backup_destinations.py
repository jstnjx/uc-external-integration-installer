"""Copy only completed encrypted backups to explicitly configured destinations."""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import posixpath
import re
import shutil
import socket
import urllib.parse
import uuid
from pathlib import Path, PurePosixPath

import httpx

from .disaster import FILENAME
from .deployment import _sync_dir


SECRET_FIELDS = ("password", "access_key", "secret_key")


def _text(data, key, required=False, limit=2048):
    value = data.get(key, "")
    if not isinstance(value, str) or len(value) > limit or any(ord(c) < 32 for c in value):
        raise ValueError(f"Invalid {key}")
    if required and not value.strip():
        raise ValueError(f"{key} is required")
    return value


def _https(url, allow_empty=False):
    if not url and allow_empty:
        return ""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Use an HTTPS URL without embedded credentials, query or fragment")
    return url.rstrip("/")


def _remote_path(path, absolute=False):
    if absolute and not path.startswith("/"):
        raise ValueError("Remote directory must be absolute")
    if "\\" in path or ".." in PurePosixPath(path).parts:
        raise ValueError("Invalid remote path")
    return path


def destination_settings(value, old=None):
    old = old or {}
    kind = value.get("kind", "none")
    if kind not in ("none", "local", "sftp", "webdav", "s3"):
        raise ValueError("Unsupported backup destination")
    if kind == "none":
        return {"kind": "none"}
    data = {"kind": kind}
    if old.get("kind") == kind:
        for key in SECRET_FIELDS:
            if value.get(key) in (None, ""):
                value = {**value, key: old.get(key, "")}
    if kind == "local":
        directory = Path(_text(value, "directory", True))
        if not directory.is_absolute() or directory.is_symlink() or not directory.is_dir():
            raise ValueError("Local destination must be an existing absolute directory")
        data["directory"] = str(directory.resolve())
    elif kind == "webdav":
        data["url"] = _https(_text(value, "url", True))
        data["username"] = _text(value, "username")
        data["password"] = _text(value, "password")
    elif kind == "sftp":
        data["host"] = _text(value, "host", True, 255)
        port = value.get("port", 22)
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ValueError("Invalid SFTP port")
        data["port"] = port
        data["username"] = _text(value, "username", True)
        data["password"] = _text(value, "password", True, 4096)
        data["directory"] = _remote_path(_text(value, "directory", True), True)
        fingerprint = _text(value, "fingerprint", True)
        if not re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}=?", fingerprint):
            raise ValueError("Enter the verified SSH host key SHA256 fingerprint")
        data["fingerprint"] = fingerprint.rstrip("=")
    else:
        data["endpoint"] = _https(_text(value, "endpoint"), allow_empty=True)
        data["region"] = _text(value, "region") or "us-east-1"
        bucket = _text(value, "bucket", True, 63)
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket):
            raise ValueError("Invalid S3 bucket")
        data["bucket"] = bucket
        data["prefix"] = _remote_path(_text(value, "prefix")).strip("/")
        data["access_key"] = _text(value, "access_key", True)
        data["secret_key"] = _text(value, "secret_key", True, 4096)
    return data


def public_destination(value):
    return {k:v for k,v in value.items() if k not in SECRET_FIELDS} | {
        key + "_set": bool(value.get(key)) for key in SECRET_FIELDS}


def _local(source, settings):
    directory = Path(settings["directory"])
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("Local backup destination unavailable")
    dest = directory / source.name
    if source.resolve() == dest.resolve():
        return
    temporary = directory / ("." + source.name + ".partial-" + uuid.uuid4().hex)
    try:
        with source.open("rb") as src, temporary.open("xb") as dst:
            os.fchmod(dst.fileno(), 0o600)
            shutil.copyfileobj(src, dst, 1024*1024)
            dst.flush()
            os.fsync(dst.fileno())
        # Hard-link publication is atomic and refuses an existing filename.
        os.link(temporary, dest)
        _sync_dir(directory)
    finally:
        temporary.unlink(missing_ok=True)


def _webdav(source, settings):
    url = settings["url"] + "/" + urllib.parse.quote(source.name, safe="")
    auth = (settings["username"], settings["password"]) if settings["username"] else None
    with httpx.Client(timeout=httpx.Timeout(120, connect=10), follow_redirects=False, trust_env=False, auth=auth) as client:
        with source.open("rb") as stream:
            response = client.put(url, content=iter(lambda:stream.read(1024*1024), b""),
                                  headers={"Content-Length": str(source.stat().st_size), "If-None-Match": "*",
                                           "Content-Type": "application/octet-stream"})
        response.raise_for_status()


def _sftp(source, settings):
    import paramiko

    with socket.create_connection((settings["host"], settings["port"]), timeout=10) as sock:
        transport = paramiko.Transport(sock)
        transport.banner_timeout = 15
        transport.auth_timeout = 15
        try:
            transport.start_client(timeout=15)
            digest = hashlib.sha256(transport.get_remote_server_key().asbytes()).digest()
            actual = "SHA256:" + base64.b64encode(digest).decode().rstrip("=")
            if not hmac.compare_digest(actual, settings["fingerprint"]):
                raise RuntimeError("SFTP host key fingerprint mismatch")
            transport.auth_password(settings["username"], settings["password"])
            sftp = paramiko.SFTPClient.from_transport(transport)
            try:
                sftp.get_channel().settimeout(120)
                destination = posixpath.join(settings["directory"], source.name)
                temporary = destination + ".partial-" + uuid.uuid4().hex
                try:
                    sftp.put(str(source), temporary, confirm=True)
                    sftp.chmod(temporary, 0o600)
                    # Standard rename fails if the destination already exists.
                    sftp.rename(temporary, destination)
                except Exception:
                    try:
                        sftp.remove(temporary)
                    except OSError:
                        pass
                    raise
            finally:
                sftp.close()
        finally:
            transport.close()


def _s3(source, settings):
    import boto3
    from botocore.config import Config

    client = boto3.client("s3", endpoint_url=settings["endpoint"] or None,
                          region_name=settings["region"], aws_access_key_id=settings["access_key"],
                          aws_secret_access_key=settings["secret_key"],
                          config=Config(connect_timeout=10, read_timeout=120,
                                        retries={"max_attempts": 2}, s3={"addressing_style": "path"}))
    key = "/".join(x for x in (settings["prefix"], source.name) if x)
    client.upload_file(str(source), settings["bucket"], key,
                       ExtraArgs={"ContentType": "application/octet-stream"})


def copy_backup(source, settings):
    source = Path(source)
    if source.is_symlink() or not source.is_file() or not FILENAME.fullmatch(source.name):
        raise ValueError("Only completed encrypted backup files may be copied")
    kind = settings.get("kind", "none")
    if kind == "none":
        return
    {"local": _local, "webdav": _webdav, "sftp": _sftp, "s3": _s3}[kind](source, settings)
