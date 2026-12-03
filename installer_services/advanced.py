"""Validated container configuration and file operations for managed instances."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath


DEFAULT_RUNTIME = {"cpu": None, "memory_mb": None, "restart": "on-failure", "restart_retries": 5,
                   "network": "host", "ports": [], "mounts": [], "devices": []}
MAX_FILE = 1024 * 1024
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}\Z")


def instance_name(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ValueError("Invalid instance or mount identifier")
    return value


def int_range(value, low, high, name):
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"{name} must be between {low} and {high}")
    return value


def target_path(value):
    if not isinstance(value, str) or not value.startswith("/") or value.startswith("//") or "\\" in value:
        raise ValueError("Container path must be absolute")
    p = PurePosixPath(value)
    if ".." in p.parts or str(p) != value or value == "/" or any(ord(c) < 32 for c in value) or ":" in value:
        raise ValueError("Invalid container path")
    return value


def overlaps(a, b):
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def normalize_runtime(value, main_port, builtin_targets=(), check_devices=False):
    v = {**DEFAULT_RUNTIME, **(value or {})}
    cpu = v["cpu"]
    if cpu is not None and (isinstance(cpu, bool) or not isinstance(cpu, (int, float)) or not 0.1 <= cpu <= 256):
        raise ValueError("CPU limit must be between 0.1 and 256 cores")
    mem = v["memory_mb"]
    if mem is not None:
        int_range(mem, 16, 1048576, "Memory limit (MiB)")
    restart = v["restart"]
    if restart not in ("no", "on-failure", "always", "unless-stopped"):
        raise ValueError("Invalid restart policy")
    retries = int_range(v["restart_retries"], 0, 100, "Restart retries") if restart == "on-failure" else 0
    network = v["network"]
    if network not in ("host", "bridge"):
        raise ValueError("Network must be host or bridge")
    if network == "host" and v["ports"]:
        raise ValueError("Additional published ports require bridge networking")
    ports, mounts, devices = [], [], []
    for key in ("ports", "mounts", "devices"):
        if not isinstance(v[key], list) or len(v[key]) > 32 or not all(isinstance(x, dict) for x in v[key]):
            raise ValueError(f"{key}: expected up to 32 objects")
    seen_ports = {(int(main_port), "tcp")}
    seen_container = {(int(main_port), "tcp")}
    for p in v["ports"]:
        host = int_range(p.get("host"), 1, 65535, "Host port")
        container = int_range(p.get("container"), 1, 65535, "Container port")
        protocol = p.get("protocol", "tcp")
        if protocol not in ("tcp", "udp") or (host, protocol) in seen_ports or (container, protocol) in seen_container:
            raise ValueError("Duplicate or invalid port mapping")
        seen_ports.add((host, protocol)); seen_container.add((container, protocol))
        ports.append({"host": host, "container": container, "protocol": protocol})
    targets = ["/config", "/proc", "/sys", "/dev", *builtin_targets]
    names = set()
    for mount in v["mounts"]:
        name = instance_name(mount.get("name"))
        target = target_path(mount.get("target"))
        if name in names or any(overlaps(target, t) for t in targets):
            raise ValueError("Mount name or target conflicts with another or protected mount")
        names.add(name); targets.append(target)
        mounts.append({"name": name, "target": target, "read_only": bool(mount.get("read_only", False))})
    device_targets = set()
    for device in v["devices"]:
        host = target_path(device.get("host"))
        target = target_path(device.get("target") or host)
        permissions = device.get("permissions", "rw")
        if not host.startswith("/dev/") or not target.startswith("/dev/") or permissions not in ("r", "rw", "rwm"):
            raise ValueError("Device passthrough requires explicit /dev paths and r/rw/rwm access")
        if target in device_targets or host in ("/dev/mem", "/dev/kmem", "/dev/port", "/dev/kmsg"):
            raise ValueError("Duplicate or protected device")
        if check_devices:
            real = Path(host).resolve(strict=True)
            if not str(real).startswith("/dev/") or not (stat.S_ISCHR(real.stat().st_mode) or stat.S_ISBLK(real.stat().st_mode)):
                raise ValueError("Device must resolve to a character or block device under /dev")
            if str(real) in ("/dev/mem", "/dev/kmem", "/dev/port", "/dev/kmsg"):
                raise ValueError("Protected device")
        device_targets.add(target)
        devices.append({"host": host, "target": target, "permissions": permissions})
    return {"cpu": cpu, "memory_mb": mem, "restart": restart, "restart_retries": retries,
            "network": network, "ports": ports, "mounts": mounts, "devices": devices}


def docker_options(settings, port):
    result = {"network_mode": settings["network"],
              "restart_policy": {"Name": settings["restart"], "MaximumRetryCount": settings["restart_retries"]}}
    if settings["cpu"] is not None:
        result["nano_cpus"] = int(settings["cpu"] * 1_000_000_000)
    if settings["memory_mb"] is not None:
        result["mem_limit"] = int(settings["memory_mb"] * 1024 * 1024)
    if settings["network"] == "bridge":
        result["ports"] = {f"{port}/tcp": port}
        for p in settings["ports"]:
            result["ports"][f"{p['container']}/{p['protocol']}"] = p["host"]
    if settings["devices"]:
        result["devices"] = [f"{d['host']}:{d['target']}:{d['permissions']}" for d in settings["devices"]]
    return result


def managed_mounts(root, settings, prepare, image, job):
    root = Path(root)
    if root.is_symlink() or root.parent.is_symlink():
        raise ValueError("Managed volume root cannot be a symbolic link")
    volumes = {}
    for mount in settings["mounts"]:
        path = root / mount["name"]
        prepare(image, path, job)
        volumes[str(path)] = {"bind": mount["target"], "mode": "ro" if mount["read_only"] else "rw"}
    return volumes


def safe_config_path(root, relative):
    root = Path(root)
    if root.is_symlink():
        raise ValueError("Configuration root cannot be a symbolic link")
    if not isinstance(relative, str) or not relative or "\\" in relative or "\x00" in relative:
        raise ValueError("Invalid relative file path")
    parts = relative.split("/")
    if any(p in ("", ".", "..") for p in parts) or relative.startswith("/"):
        raise ValueError("Invalid relative file path")
    path = root
    for part in parts:
        path = path / part
        if path.is_symlink():
            raise ValueError("Symbolic links cannot be edited")
    if not path.is_file():
        raise ValueError("File does not exist or is not a regular file")
    return path


def config_files(root, max_files=2000):
    root = Path(root)
    if not root.exists():
        return {"files": [], "truncated": False}
    if root.is_symlink():
        raise ValueError("Configuration root cannot be a symbolic link")
    rows = []
    for base, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = sorted(n for n in dirs if not (Path(base) / n).is_symlink())
        for name in sorted(names):
            p = Path(base) / name
            st = p.lstat()
            if stat.S_ISREG(st.st_mode):
                rows.append({"path": p.relative_to(root).as_posix(), "size": st.st_size,
                             "modified": st.st_mtime, "editable": st.st_size <= MAX_FILE})
                if len(rows) >= max_files:
                    return {"files": rows, "truncated": True}
    return {"files": rows, "truncated": False}


@contextmanager
def config_parent(root, relative):
    # A running integration may replace a directory with a symlink after a
    # path check. Resolve each component using directory file descriptors.
    if not isinstance(relative, str) or not relative or "\\" in relative or "\x00" in relative:
        raise ValueError("Invalid relative file path")
    parts = relative.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError("Invalid relative file path")
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(root, flags)
    try:
        for part in parts[:-1]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd, parts[-1]
    finally:
        os.close(fd)


def _read_at(parent, leaf):
    fd = os.open(leaf, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        st = os.fstat(stream.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("Not a regular file")
        data = stream.read(MAX_FILE + 1)
    if len(data) > MAX_FILE or b"\0" in data:
        raise ValueError("Only UTF-8 text files up to 1 MiB are editable")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("Only UTF-8 text files are editable") from exc
    return text, hashlib.sha256(data).hexdigest(), st


def read_config(root, relative):
    with config_parent(root, relative) as (parent, leaf):
        text, etag, _ = _read_at(parent, leaf)
    return {"path": relative, "content": text, "etag": etag}


def validate_text(relative, content):
    data = content.encode("utf-8")
    if len(data) > MAX_FILE or b"\0" in data:
        raise ValueError("Text file exceeds the 1 MiB limit or contains NUL bytes")
    suffix = Path(relative).suffix.lower()
    if suffix == ".json":
        json.loads(content)
    elif suffix == ".toml":
        import tomllib
        tomllib.loads(content)
    elif suffix in (".yaml", ".yml"):
        import yaml
        try:
            yaml.safe_load(content)
        except yaml.YAMLError as exc:
            raise ValueError("Invalid YAML syntax") from exc
    return data


def write_config(root, relative, content, etag):
    data = validate_text(relative, content)
    with config_parent(root, relative) as (parent, leaf):
        _, old_etag, st = _read_at(parent, leaf)
        if old_etag != etag:
            raise ValueError("Configuration changed since opening it; reload before saving")
        tmp = ".uc-edit-" + os.urandom(8).hex()
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                os.fchown(stream.fileno(), st.st_uid, st.st_gid)
                os.fchmod(stream.fileno(), stat.S_IMODE(st.st_mode))
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, leaf, src_dir_fd=parent, dst_dir_fd=parent)
            os.fsync(parent)
        finally:
            try:
                os.unlink(tmp, dir_fd=parent)
            except FileNotFoundError:
                pass
    return hashlib.sha256(data).hexdigest()


def tree_size(root):
    root = Path(root)
    if root.is_symlink() or not root.exists():
        return 0
    total, seen = 0, set()
    for base, dirs, files in os.walk(root, followlinks=False):
        for name in files:
            try:
                st = (Path(base) / name).lstat()
            except OSError:
                continue
            key = (st.st_dev, st.st_ino)
            if stat.S_ISREG(st.st_mode) and key not in seen:
                seen.add(key); total += st.st_size
    return total


def inspection(container, reveal_env=False):
    container.reload()
    attrs = container.attrs or {}
    config = attrs.get("Config") or {}
    host = attrs.get("HostConfig") or {}
    env = []
    for value in config.get("Env") or []:
        key, _, val = value.partition("=")
        env.append({"name": key, "value": val if reveal_env else None})
    image = container.image
    image_attrs = image.attrs or {}
    return {"id": container.id, "status": container.status, "image_id": image.id,
            "image_tags": image.tags, "image_size": image_attrs.get("Size"),
            "layers": (image_attrs.get("RootFS") or {}).get("Layers", []),
            "mounts": [{k: m.get(k) for k in ("Type", "Source", "Destination", "RW")} for m in attrs.get("Mounts", [])],
            "network_mode": host.get("NetworkMode"), "port_bindings": host.get("PortBindings"),
            "nano_cpus": host.get("NanoCpus"), "memory": host.get("Memory"),
            "restart_policy": host.get("RestartPolicy"), "devices": host.get("Devices"),
            "environment": env, "entrypoint": config.get("Entrypoint") if reveal_env else None,
            "command": config.get("Cmd") if reveal_env else None,
            "restart_count": attrs.get("RestartCount")}
