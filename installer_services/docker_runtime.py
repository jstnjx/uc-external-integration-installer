"""Docker access, host-port checks and runtime readiness."""
from __future__ import annotations

import threading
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
