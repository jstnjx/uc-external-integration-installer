"""Docker access, host-port checks and runtime readiness."""
from __future__ import annotations

import threading
import io
import os
import re
import tarfile
from pathlib import Path
from typing import Any
import socket
import shutil
import subprocess
import time

_docker_client = None
_docker_lock = threading.Lock()


def get_docker():
    global _docker_client
    with _docker_lock:
        if _docker_client is None:
            import docker  # imported lazily so the app starts without docker

            _docker_client = docker.from_env()
        return _docker_client


def docker_available() -> bool:
    try:
        get_docker().ping()
        return True
    except Exception:
        return False


def _container_for(integration_id: str):
    import docker

    try:
        return get_docker().containers.get(integration_id)
    except docker.errors.NotFound:
        return None


def _host_port_bound(port: int) -> bool:
    """Check for a conflicting bind, ignoring reusable TCP TIME_WAIT sockets."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("0.0.0.0", int(port)))
            # listen() also detects sockets sharing SO_REUSEADDR that have
            # bound but have not yet started listening.
            sock.listen(1)
            return False
        except OSError:
            return True


def _wait_for_port_release(port: int, job, timeout: float = 25.0) -> None:
    """Allow Docker shutdown and host-network socket cleanup before replacing."""
    deadline = time.monotonic() + timeout
    if not _host_port_bound(port):
        return
    job.log(f"Waiting for TCP port {port} to become available ...")
    while time.monotonic() < deadline:
        time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
        if not _host_port_bound(port):
            job.log(f"TCP port {port} released")
            return
    # Never terminate an unrelated service to claim its port.
    if shutil.which("ss"):
        try:
            result = subprocess.run(["ss", "-ltnp", "sport", "=", f":{port}"],
                                    capture_output=True, text=True, timeout=5)
            if result.stdout.strip():
                job.log("Host TCP listeners:")
                for line in result.stdout.splitlines():
                    job.log(line)
        except (OSError, subprocess.SubprocessError) as exc:
            job.log(f"Could not inspect listeners: {exc}")
    raise RuntimeError(f"TCP port {port} remains unavailable after {timeout:g}s; "
                       f"inspect with sudo ss -ltnp 'sport = :{port}'")


def _startup_logs(container) -> str:
    try:
        data = container.logs(tail=80, stdout=True, stderr=True)
        if isinstance(data, bytes):
            return data.decode("utf-8", errors="replace").strip()
        return str(data).strip()
    except Exception:  # noqa: BLE001
        return ""


def _tcp_port_accepting(port: int) -> bool:
    """Return True once the integration has opened its host-network TCP port."""
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.35):
            return True
    except OSError:
        return False


def _verify_container_started(
    container, job, port: int, timeout: float = 18.0, stable_for: float = 3.0
) -> None:
    """Fail only when a container exits or keeps restart-looping.

    Docker's ``RestartCount`` is historical. A driver can restart a few times
    during initialization and then remain healthy; treating any count above one
    as a permanent failure produced false negatives such as
    ``status=running, restarts=4``. Stability is now measured by an unchanged
    restart count plus a listening TCP socket.
    """
    container.reload()
    healthcheck = (container.attrs.get("Config", {}).get("Healthcheck") or {})
    if healthcheck.get("Test") and healthcheck["Test"] != ["NONE"]:
        # Docker defaults to a 30-second interval. Give real health checks a
        # chance to run instead of treating "starting" as permanent failure.
        interval = (healthcheck.get("Interval") or 30_000_000_000) / 1e9
        start_period = (healthcheck.get("StartPeriod") or 0) / 1e9
        probe_timeout = (healthcheck.get("Timeout") or 30_000_000_000) / 1e9
        timeout = max(timeout, min(120, start_period + 2 * interval + probe_timeout))
    deadline = time.time() + timeout
    stable_since: float | None = None
    last_status = "created"
    last_restart_count: int | None = None
    restart_count = 0

    while time.time() < deadline:
        container.reload()
        now = time.time()
        last_status = str(container.status or "unknown")
        restart_count = int(container.attrs.get("RestartCount", 0) or 0)

        if last_restart_count is not None and restart_count != last_restart_count:
            job.log(
                f"Container restarted during startup ({last_restart_count} -> {restart_count}); "
                "waiting for it to stabilize ..."
            )
            stable_since = None

        if last_status == "running":
            if stable_since is None:
                stable_since = now
            health = (container.attrs.get("State", {}).get("Health") or {}).get("Status")
            if now - stable_since >= stable_for and _tcp_port_accepting(port) and health in (None, "healthy"):
                if restart_count:
                    job.log(
                        f"Container startup check passed after {restart_count} transient restart"
                        f"{'s' if restart_count != 1 else ''}"
                    )
                else:
                    job.log("Container startup check passed")
                return
        else:
            stable_since = None

        last_restart_count = restart_count
        time.sleep(0.4)

    container.reload()
    last_status = str(container.status or last_status)
    restart_count = int(container.attrs.get("RestartCount", restart_count) or 0)
    state = container.attrs.get("State", {}) or {}
    exit_code = state.get("ExitCode")
    state_error = str(state.get("Error") or "").strip()
    oom_killed = bool(state.get("OOMKilled", False))

    logs = _startup_logs(container)
    if logs:
        job.log("Container startup failed. Last container output:")
        for line in logs.splitlines()[-80:]:
            job.log(f"  {line}")
    container_name = str(getattr(container, "name", "") or getattr(container, "id", "unknown"))
    job.log(f"Failed container preserved for diagnostics: {container_name}")
    job.log(f"Inspect it with: docker logs --tail 200 {container_name}")
    details = [f"status={last_status}", f"restarts={restart_count}"]
    # State.ExitCode is zero while a container is currently running and therefore
    # says nothing about the preceding failed attempts. Only report it for a
    # stopped container.
    if last_status != "running" and exit_code is not None:
        details.append(f"exit_code={exit_code}")
    elif last_status == "running" and not _tcp_port_accepting(port):
        details.append(f"port_{port}=not_listening")
    health = (state.get("Health") or {}).get("Status")
    if health and health != "healthy":
        details.append(f"health={health}")
    if oom_killed:
        details.append("oom_killed=true")
    if state_error:
        details.append(f"docker_error={state_error}")
    if last_status == "running":
        reason = "container did not become ready"
    else:
        reason = "container did not remain running"
    raise RuntimeError(f"{reason} ({', '.join(details)})")


def _container_file_text(container, path: str) -> str:
    """Read a small text file from a created container without starting it."""
    try:
        stream, _ = container.get_archive(path)
        data = b"".join(stream)
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as archive:
            member = next((m for m in archive.getmembers() if m.isfile()), None)
            if member is None:
                return ""
            extracted = archive.extractfile(member)
            return extracted.read().decode("utf-8", errors="replace") if extracted else ""
    except Exception:  # noqa: BLE001
        return ""


def _image_runtime_user(image: str) -> tuple[int, int, str]:
    """Resolve the image's configured runtime user to a numeric UID/GID.

    Docker image metadata may contain a numeric user (``1000:1000``), a named
    user (``node``), or a mixed form. Named values are resolved from the image's
    own /etc/passwd and /etc/group files using a temporary, never-started
    container so this also works when the image has no shell.
    """
    client = get_docker()
    img = client.images.get(image)
    user_spec = str((img.attrs.get("Config") or {}).get("User") or "").strip()
    if not user_spec:
        return 0, 0, "root (image default)"

    user_part, sep, group_part = user_spec.partition(":")
    passwd_text = ""
    group_text = ""
    temp = None
    try:
        temp = client.containers.create(image)
        passwd_text = _container_file_text(temp, "/etc/passwd")
        group_text = _container_file_text(temp, "/etc/group")
    finally:
        if temp is not None:
            try:
                temp.remove(force=True)
            except Exception:  # noqa: BLE001
                pass

    passwd_by_name: dict[str, tuple[int, int]] = {}
    passwd_by_uid: dict[int, tuple[str, int]] = {}
    for line in passwd_text.splitlines():
        if not line or line.startswith("#"):
            continue
        fields = line.split(":")
        if len(fields) < 4:
            continue
        try:
            uid = int(fields[2])
            gid = int(fields[3])
        except ValueError:
            continue
        passwd_by_name[fields[0]] = (uid, gid)
        passwd_by_uid[uid] = (fields[0], gid)

    group_by_name: dict[str, int] = {}
    for line in group_text.splitlines():
        if not line or line.startswith("#"):
            continue
        fields = line.split(":")
        if len(fields) < 3:
            continue
        try:
            group_by_name[fields[0]] = int(fields[2])
        except ValueError:
            continue

    primary_gid: int | None = None
    if user_part.isdigit():
        uid = int(user_part)
        primary_gid = passwd_by_uid.get(uid, ("", uid))[1]
    else:
        resolved = passwd_by_name.get(user_part)
        if resolved is None:
            raise RuntimeError(
                f"Image {image} runs as user '{user_part}', but that user could not "
                "be resolved from the image's /etc/passwd file."
            )
        uid, primary_gid = resolved

    if sep and group_part:
        if group_part.isdigit():
            gid = int(group_part)
        else:
            gid = group_by_name.get(group_part)
            if gid is None:
                raise RuntimeError(
                    f"Image {image} runs as group '{group_part}', but that group could not "
                    "be resolved from the image's /etc/group file."
                )
    else:
        gid = primary_gid if primary_gid is not None else uid

    return uid, gid, user_spec


def _prepare_writable_directory(image: str, cfg: Path, job, label: str = "config") -> None:
    """Make a bind-mounted config directory writable by the runtime process.

    Images that declare a non-root Docker USER can be prepared using that exact
    UID/GID. Some images declare no user (or explicitly use root) and then drop
    privileges from their entrypoint. Docker metadata cannot reveal the final
    UID in that case, so the config tree must be writable by the entrypoint-
    managed user.
    """
    if cfg.is_symlink():
        raise RuntimeError("Persistent mount root cannot be a symbolic link")
    cfg.mkdir(parents=True, exist_ok=True)
    uid, gid, user_spec = _image_runtime_user(image)
    entrypoint_managed_user = uid == 0 and gid == 0

    try:
        for root, dirs, files in os.walk(cfg):
            root_path = Path(root)

            if entrypoint_managed_user:
                # The image starts as root but may switch to an unknown UID/GID.
                # Directory write permission is required for atomic temp files
                # such as /config/settings.json.tmp.
                os.chmod(root_path, 0o777)
            else:
                os.chown(root_path, uid, gid)
                os.chmod(root_path, 0o750)

            for name in dirs:
                path = root_path / name
                if path.is_symlink():
                    if not entrypoint_managed_user:
                        os.chown(path, uid, gid, follow_symlinks=False)
                    continue
                if entrypoint_managed_user:
                    os.chmod(path, 0o777, follow_symlinks=False)
                else:
                    os.chown(path, uid, gid, follow_symlinks=False)
                    os.chmod(path, 0o750, follow_symlinks=False)

            for name in files:
                path = root_path / name
                if path.is_symlink():
                    if not entrypoint_managed_user:
                        os.chown(path, uid, gid, follow_symlinks=False)
                    continue
                if entrypoint_managed_user:
                    os.chmod(path, 0o666, follow_symlinks=False)
                else:
                    os.chown(path, uid, gid, follow_symlinks=False)
                    os.chmod(path, 0o640, follow_symlinks=False)

        if entrypoint_managed_user:
            os.chmod(cfg, 0o777)
            job.log(
                "Image starts as root and may drop privileges in its entrypoint; "
                f"prepared the {label} directory for the runtime user"
            )
        else:
            os.chown(cfg, uid, gid)
            os.chmod(cfg, 0o750)
            job.log(f"Prepared {label} directory for image user {user_spec} ({uid}:{gid})")
    except PermissionError as exc:
        raise RuntimeError(
            f"Cannot prepare {cfg} for the integration container. "
            "The installer service must have permission to update its data directory."
        ) from exc


def _prepare_config_directory(image: str, cfg: Path, job) -> None:
    _prepare_writable_directory(image, cfg, job, "config")


def prepare_runtime_volumes(runtime_dir: Path, profile: dict[str, Any], instance_id: str, image: str,
                     job) -> dict[str, dict[str, str]]:
    volumes: dict[str, dict[str, str]] = {}
    mounts = profile.get("persistent_mounts") or []
    if not isinstance(mounts, list):
        return volumes
    for mount in mounts:
        if not isinstance(mount, dict):
            continue
        name = re.sub(r"[^a-zA-Z0-9_.-]", "-", str(mount.get("name") or "data"))
        if name in (".", ".."):
            raise RuntimeError("Invalid persistent mount name")
        if (runtime_dir / instance_id).is_symlink():
            raise RuntimeError("Persistent data root cannot be a symbolic link")
        target = str(mount.get("target") or "").strip()
        if not target.startswith("/"):
            continue
        host_path = runtime_dir / instance_id / name
        _prepare_writable_directory(image, host_path, job, name)
        volumes[str(host_path)] = {"bind": target, "mode": str(mount.get("mode") or "rw")}
    return volumes
