"""Portable authenticated backups, retention, and crash-safe local import."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import stat
import tarfile
import tempfile
import time
import uuid
from pathlib import Path, PurePosixPath

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from .advanced import instance_name
from .deployment import atomic_json, _sync_dir, _remove, _stop


MAGIC = b"UCIBACKUP\x01"
BLOCK = 1024 * 1024
HEADER_SIZE = len(MAGIC) + 16 + 12
TAG_SIZE = 16
FILENAME = re.compile(r"uc-disaster-\d{8}T\d{6}Z-[a-f0-9]{8}\.ucbackup\Z")
IMAGE_ID = re.compile(r"sha256:[a-f0-9]{64}\Z")
FILES = {"state.json", "settings.json", "remotes.json", "alerts.json", "repository-credentials.json", "recovery-policies.json", "backup-destination.json", "build-profiles.json"}
TREES = {"config", "integration-data", "apps"}


def password_key(password, salt):
    if not isinstance(password, str) or not 12 <= len(password) <= 1024:
        raise ValueError("Backup passphrase must contain 12–1024 characters")
    return Scrypt(salt=salt, length=32, n=2**15, r=8, p=1).derive(password.encode("utf-8"))


def encrypt_archive(source, destination, password):
    salt, nonce = os.urandom(16), os.urandom(12)
    header = MAGIC + salt + nonce
    encryptor = Cipher(algorithms.AES(password_key(password, salt)), modes.GCM(nonce)).encryptor()
    encryptor.authenticate_additional_data(header)
    with Path(source).open("rb") as src, Path(destination).open("xb") as dst:
        os.chmod(destination, 0o600)
        dst.write(header)
        while chunk := src.read(BLOCK):
            dst.write(encryptor.update(chunk))
        dst.write(encryptor.finalize())
        dst.write(encryptor.tag)
        dst.flush()
        os.fsync(dst.fileno())


def decrypt_stream(src, dst, password):
    """Authenticate the complete ciphertext before exposing the output."""
    src.seek(0, os.SEEK_END)
    length = src.tell() - HEADER_SIZE - TAG_SIZE
    src.seek(0)
    header = src.read(HEADER_SIZE)
    if len(header) != HEADER_SIZE or not header.startswith(MAGIC):
        raise ValueError("Unsupported encrypted backup format")
    if length < 1:
        raise ValueError("Truncated encrypted backup")
    src.seek(-TAG_SIZE, os.SEEK_END)
    tag = src.read(TAG_SIZE)
    src.seek(HEADER_SIZE)
    salt = header[len(MAGIC):len(MAGIC)+16]
    nonce = header[-12:]
    decryptor = Cipher(algorithms.AES(password_key(password, salt)), modes.GCM(nonce, tag)).decryptor()
    decryptor.authenticate_additional_data(header)
    remaining = length
    while remaining:
        chunk = src.read(min(BLOCK, remaining))
        if not chunk:
            raise ValueError("Truncated encrypted backup")
        remaining -= len(chunk)
        dst.write(decryptor.update(chunk))
    dst.write(decryptor.finalize())
    dst.flush()


def decrypt_archive(source, destination, password):
    """Authenticate all ciphertext before allowing any archive extraction."""
    source, destination = Path(source), Path(destination)
    created = False
    try:
        with source.open("rb") as src, destination.open("xb") as dst:
            created = True
            os.chmod(destination, 0o600)
            decrypt_stream(src, dst, password)
            os.fsync(dst.fileno())
    except Exception:
        if created:
            destination.unlink(missing_ok=True)
        raise


def private_dir(path):
    path = Path(path)
    if path.is_symlink():
        raise ValueError("Backup directory cannot be a symbolic link")
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def backup_files(root):
    root = private_dir(root)
    return sorted((p for p in root.iterdir() if FILENAME.fullmatch(p.name)
                   and not p.is_symlink() and p.is_file()), key=lambda p:(p.stat().st_mtime_ns,p.name), reverse=True)


def backup_path(root, filename):
    if not FILENAME.fullmatch(filename):
        raise ValueError("Invalid backup filename")
    path = Path(root) / filename
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError("Backup not found")
    return path


def prune_backups(root, retain):
    for path in backup_files(root)[retain:]:
        path.unlink()
    _sync_dir(Path(root))


def schedule_settings(value, old=None):
    old = old or {}
    enabled = bool(value.get("enabled", False))
    interval = value.get("interval_hours", 24)
    retain = value.get("retain", 7)
    if isinstance(interval, bool) or not isinstance(interval, int) or not 1 <= interval <= 720:
        raise ValueError("Backup interval must be between 1 and 720 hours")
    if isinstance(retain, bool) or not isinstance(retain, int) or not 1 <= retain <= 100:
        raise ValueError("Retain between 1 and 100 backups")
    password = value.get("passphrase") or old.get("passphrase", "")
    if enabled or password:
        if not isinstance(password, str) or not 12 <= len(password) <= 1024:
            raise ValueError("Set a backup passphrase of at least 12 characters")
    return {"enabled": enabled, "interval_hours": interval, "retain": retain,
            "passphrase": password if enabled else "",
            "last_success": old.get("last_success", 0), "last_attempt": old.get("last_attempt", 0),
            "last_error": old.get("last_error", "")}


def public_schedule(value):
    return {k:v for k,v in value.items() if k != "passphrase"} | {"passphrase_set": bool(value.get("passphrase"))}


def schedule_due(value, now=None):
    now = time.time() if now is None else now
    return (value.get("enabled") and bool(value.get("passphrase"))
            and now >= value.get("last_success", 0) + value.get("interval_hours", 24)*3600
            and now >= value.get("last_attempt", 0) + 1800)


def resume_frozen(path, lookup):
    path = Path(path)
    if not path.exists():
        return
    rows = json.loads(path.read_text())
    for row in rows:
        c = lookup(row["container_id"])
        if c is None or c.id != row["container_id"]:
            raise RuntimeError("Backup recovery requires the original container")
        c.reload()
        if c.status == "paused" and row["state"] != "paused":
            c.unpause()
        elif c.status not in ("running", "paused"):
            c.start()
        if row["state"] == "paused":
            c.reload()
            if c.status != "paused":
                c.pause()
    path.unlink()
    _sync_dir(path.parent)


def create_backup(root, freeze_path, records, files, trees, client, lookup, password, job):
    """Export immutable Docker images, then gracefully stop running containers for data capture."""
    if not isinstance(password, str) or not 12 <= len(password) <= 1024:
        raise ValueError("Backup passphrase must contain 12–1024 characters")
    root = private_dir(root)
    if Path(freeze_path).exists():
        raise RuntimeError("Previous backup requires container recovery")
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    filename = f"uc-disaster-{stamp}-{uuid.uuid4().hex[:8]}.ucbackup"
    with tempfile.TemporaryDirectory(prefix=".work-", dir=root) as work:
        work = Path(work)
        archive = work / "payload.tar.gz"
        exported = {}
        rows, frozen, containers = {}, [], []
        for index, (iid, rec) in enumerate(records.items()):
            instance_name(iid)
            c = lookup(iid)
            if c is not None:
                c.reload()
                if c.attrs.get("Config", {}).get("Labels", {}).get("uc.installer") != "managed":
                    raise RuntimeError(f"Unmanaged container conflicts with {iid}")
                state = c.status
                image = c.image
                if state in ("running", "restarting", "paused"):
                    frozen.append({"container_id": c.id, "state": state})
                    containers.append(c)
            else:
                state = "missing"
                image = client.images.get(rec.get("image_id") or rec["image"])
            if not IMAGE_ID.fullmatch(image.id):
                raise ValueError("Docker returned an invalid image ID")
            rows[iid] = {"image_id": image.id, "state": state}
            if image.id not in exported:
                job.stage(5 + int(40 * index / max(1,len(records))), "Exporting Docker images")
                job.log(f"Exporting image for {iid}")
                dest = work / (image.id[7:] + ".tar")
                with dest.open("wb") as stream:
                    for chunk in image.save(named=False):
                        stream.write(chunk)
                exported[image.id] = dest
        state_data = {"integrations": {iid: {**rec, "image_id": rows[iid]["image_id"]}
                                       for iid, rec in records.items()}}
        manifest = {"format": 1, "created_at": time.time(), "instances": rows,
                    "images": sorted(exported)}
        # Persist recovery intent before touching container state.
        atomic_json(freeze_path, frozen)
        try:
            for c in containers:
                _stop(c)
            job.stage(50, "Capturing consistent persistent data")
            with tarfile.open(archive, "w:gz", compresslevel=3) as tar:
                def add_json(name, data):
                    payload = json.dumps(data, ensure_ascii=False).encode()
                    info = tarfile.TarInfo(name)
                    info.mode, info.size = 0o600, len(payload)
                    tar.addfile(info, io.BytesIO(payload))
                add_json("manifest.json", manifest)
                add_json("state.json", state_data)
                for name, value in files.items():
                    if name in FILES and name != "state.json":
                        add_json(name, value)
                for name, path in trees.items():
                    path = Path(path)
                    if name not in TREES or not path.exists():
                        continue
                    if path.is_symlink():
                        raise ValueError("Backup data root cannot be a symbolic link")
                    def backup_filter(member):
                        root_name = PurePosixPath(member.name).parts[0]
                        if member.issym():
                            target = PurePosixPath(member.linkname)
                            resolved = os.path.normpath(str(PurePosixPath(member.name).parent / target))
                            if target.is_absolute() or (resolved != root_name and not resolved.startswith(root_name + "/")):
                                raise ValueError("Backup includes a symbolic link escaping its data tree")
                        if not (member.isfile() or member.isdir() or member.issym() or member.islnk()):
                            return None
                        return member
                    tar.add(path, arcname=name, filter=backup_filter)
                # Docker image tar files are added after metadata; no secrets are written outside the private work directory.
                for image_id, path in exported.items():
                    tar.add(path, arcname="images/" + image_id[7:] + ".tar", recursive=False)
        finally:
            resume_frozen(freeze_path, lookup)
        job.stage(85, "Encrypting portable backup")
        encrypted = work / filename
        encrypt_archive(archive, encrypted, password)
        destination = root / filename
        os.replace(encrypted, destination)
        _sync_dir(root)
        job.log(f"Saved {filename} ({destination.stat().st_size} bytes)")
        return filename


def extract_portable(archive, staging, max_bytes=None):
    """Reject unexpected paths, special files, and unsafe links before extracting."""
    if not hasattr(tarfile, "data_filter"):
        raise RuntimeError("A security-patched Python tarfile.data_filter is required")
    staging = Path(staging)
    free = shutil.disk_usage(staging).free if max_bytes is None else max_bytes
    total, seen = 0, set()
    with tarfile.open(archive, "r:gz") as tar:
        members = tar.getmembers()
        if len(members) > 500000:
            raise ValueError("Backup contains too many entries")
        for member in members:
            path = PurePosixPath(member.name)
            parts = path.parts
            if not parts or path.is_absolute() or ".." in parts or "\\" in member.name or member.name in seen:
                raise ValueError("Unsafe or duplicate archive path")
            seen.add(member.name)
            root = parts[0]
            is_image = root == "images" and len(parts) == 2 and re.fullmatch(r"[a-f0-9]{64}\.tar", parts[1])
            is_meta = root in FILES | {"manifest.json"} and len(parts) == 1
            if not (root in TREES or is_image or is_meta):
                raise ValueError("Unexpected portable backup entry")
            if not (member.isfile() or member.isdir() or member.issym() or member.islnk()):
                raise ValueError("Special files are not allowed in portable backups")
            if (is_image or is_meta) and not member.isfile():
                raise ValueError("Backup metadata and images must be regular files")
            if member.issym():
                # Keep links within their top-level data tree, never into image or metadata files.
                link = PurePosixPath(member.linkname)
                if link.is_absolute():
                    raise ValueError("Absolute symbolic links cannot be restored")
                resolved = os.path.normpath(str(path.parent / link))
                if resolved != root and not resolved.startswith(root + "/"):
                    raise ValueError("Symbolic link escapes data tree")
            if member.islnk() and (PurePosixPath(member.linkname).parts[:1] != (root,) or ".." in PurePosixPath(member.linkname).parts):
                raise ValueError("Hard link escapes data tree")
            total += member.size
            if total > free:
                raise ValueError("Insufficient storage for backup extraction")
        def safe(member, dest):
            # data_filter rejects escaping links and special files. Numeric ownership
            # is restored only for data directories from an authenticated archive.
            checked = tarfile.data_filter(member, dest)
            if checked is None:
                return None
            if PurePosixPath(member.name).parts[0] in TREES:
                return checked.replace(uid=member.uid, gid=member.gid, uname=None, gname=None,
                                       mode=(member.mode & 0o777) if not member.issym() else None)
            return checked.replace(mode=0o600, uid=None, gid=None, uname=None, gname=None)
        tar.extractall(staging, members=members, filter=safe, numeric_owner=True)
    manifest = json.loads((staging / "manifest.json").read_text())
    state = json.loads((staging / "state.json").read_text())
    if manifest.get("format") != 1 or not isinstance(manifest.get("instances"), dict) or not isinstance(state.get("integrations"), dict):
        raise ValueError("Invalid backup manifest")
    if set(state["integrations"]) != set(manifest["instances"]):
        raise ValueError("Backup instance records do not match manifest")
    images = manifest.get("images")
    if not isinstance(images, list) or not all(isinstance(i,str) and IMAGE_ID.fullmatch(i) for i in images):
        raise ValueError("Invalid image list")
    for iid, rec in state["integrations"].items():
        instance_name(iid)
        instance_name(rec.get("integration_id") or iid)
        if rec.get("id") != iid or rec.get("instance_id") not in (None, iid):
            raise ValueError("Invalid instance record")
        image = rec.get("image_id")
        if image not in images or image != manifest["instances"][iid].get("image_id"):
            raise ValueError("Missing or mismatched image")
        if not isinstance(rec.get("port"), int) or not 1 <= rec["port"] <= 65535:
            raise ValueError("Invalid instance port")
    for image in images:
        if not (staging / "images" / (image[7:] + ".tar")).is_file():
            raise ValueError("Image archive missing")
    return manifest, state


def recover_import(data_dir):
    """Roll back an uncommitted local import, or clean up a committed one."""
    root = Path(data_dir) / ".disaster-import"
    journal = root / "journal.json"
    if not journal.exists():
        if root.exists():
            old = root / "old"
            if old.exists() and any(old.iterdir()):
                raise RuntimeError("Import journal missing while original files remain")
            shutil.rmtree(root)
        return
    data = json.loads(journal.read_text())
    if data["phase"] != "committed":
        for name, existed in data["original"].items():
            if name not in FILES | TREES | {"restore-manifest.json"}:
                raise ValueError("Invalid import journal")
            old = root / "old" / name
            destination = Path(data_dir) / name
            if old.exists() or old.is_symlink():
                _remove(destination)
                os.replace(old, destination)
            elif not existed:
                _remove(destination)
    shutil.rmtree(root)
    _sync_dir(Path(data_dir))


def import_fresh(data_dir, staging, names, manifest):
    """Commit files as a recoverable multi-file transaction, state.json last."""
    data_dir, staging = Path(data_dir), Path(staging)
    root = data_dir / ".disaster-import"
    if root.exists():
        raise RuntimeError("Interrupted disaster import requires recovery")
    root.mkdir(mode=0o700)
    (root / "old").mkdir(mode=0o700)
    atomic_json(staging / "restore-manifest.json", manifest)
    names = sorted(name for name in names if (staging / name).exists() and name != "state.json")
    names = [*names, "restore-manifest.json", "state.json"]
    original = {name:(data_dir / name).exists() for name in names}
    journal = root / "journal.json"
    atomic_json(journal, {"phase": "importing", "original": original})
    try:
        for name in names:
            destination = data_dir / name
            if destination.is_symlink():
                raise ValueError("Import destination cannot be a symbolic link")
            if destination.exists():
                os.replace(destination, root / "old" / name)
            os.replace(staging / name, destination)
            _sync_dir(data_dir)
        atomic_json(journal, {"phase": "committed", "original": original})
    except Exception:
        recover_import(data_dir)
        raise
    recover_import(data_dir)
