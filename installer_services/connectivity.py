"""Read-only Integration API and Remote Core API connectivity checks."""
from __future__ import annotations

import json
import socket
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect


def result(status, detail, **extra):
    return {"status": status, "detail": detail, **extra}


def tcp_probe(port, timeout=1.5):
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
            return result("ok", "Local TCP listener accepts connections")
    except (OSError, ValueError, TypeError):
        return result("error", "Local TCP listener is not reachable")


def websocket_probe(port, path="", timeout=5.0, connector=connect):
    """Verify the UC protocol, not just HTTP upgrade. Never issue device commands.

    The installer does not possess the authentication token stored on a Remote.
    A recognized auth challenge is therefore reported separately from success.
    """
    if not path or path == "/":
        path = "/"
    elif not path.startswith("/"):
        path = "/" + path
    url = f"ws://127.0.0.1:{int(port)}{path}"
    deadline = time.monotonic() + timeout
    upgraded = False
    try:
        with connector(url, open_timeout=timeout, close_timeout=1, max_size=65536, proxy=None) as ws:
            upgraded = True
            while time.monotonic() < deadline:
                message = json.loads(ws.recv(timeout=max(0.01, deadline - time.monotonic())))
                if not isinstance(message, dict):
                    continue
                if message.get("msg") == "auth_required":
                    return result("auth_required", "UC Integration API requested authentication", upgraded=True, protocol=True)
                if message.get("msg") == "authentication":
                    if message.get("code") != 200:
                        return result("auth_required" if message.get("code") in (401, 403) else "error",
                                      "Driver did not accept unauthenticated access", upgraded=True, protocol=True)
                    break
            else:
                return result("error", "No UC Integration API authentication message", upgraded=True, protocol=False)
            ws.send(json.dumps({"kind": "req", "id": 1, "msg": "get_driver_version"}))
            while time.monotonic() < deadline:
                message = json.loads(ws.recv(timeout=max(0.01, deadline - time.monotonic())))
                if not isinstance(message, dict) or message.get("req_id") != 1:
                    continue
                if message.get("msg") != "driver_version" or message.get("code") != 200:
                    return result("error", "Driver rejected the Integration API version request", upgraded=True, protocol=True)
                data = message.get("msg_data")
                if not isinstance(data, dict):
                    return result("error", "Driver returned invalid version metadata", upgraded=True, protocol=True)
                version = data.get("version")
                if not isinstance(version, dict):
                    return result("error", "Driver returned invalid version metadata", upgraded=True, protocol=True)
                return result("ok", "UC Integration API version request succeeded", upgraded=True, protocol=True,
                              driver_version=str(version.get("driver") or "")[:100],
                              api_version=str(version.get("api") or "")[:100])
            return result("error", "Driver did not answer the version request", upgraded=True, protocol=True)
    except InvalidStatus as exc:
        status = exc.response.status_code
        if status in (401, 403):
            return result("auth_required", "WebSocket authentication is required; protocol not verified",
                          upgraded=False, protocol=False)
        return result("error", f"WebSocket upgrade rejected (HTTP {status})", upgraded=False, protocol=False)
    except Exception as exc:
        # Never expose URLs with credentials, HTTP response bodies or driver messages.
        return result("error", f"Integration API probe failed ({type(exc).__name__})",
                      upgraded=upgraded, protocol=False)


def driver_path(driver_id):
    return "/intg/drivers/" + urllib.parse.quote(str(driver_id), safe="")


class RemoteConnectivity:
    def __init__(self, request, expected_url, matches, remotes):
        self.request = request
        self.expected_url = expected_url
        self.matches = matches
        self.remotes = remotes

    def _read(self, remote, driver_id, timeout=4):
        response = self.request(remote, "GET", driver_path(driver_id), timeout=timeout)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError("Invalid driver metadata")
        return data

    def _owns(self, driver, rec, expected):
        return (driver is not None
                and str(driver.get("driver_type") or "").upper() in ("", "EXTERNAL")
                and self.matches(driver, rec, expected))

    def _inspect(self, rid, remote, rec):
        row = {"remote_id": rid, "name": remote.get("name") or rid}
        try:
            expected = self.expected_url(remote, rec)
            driver = self._read(remote, rec["driver_id"])
            if driver is None:
                return {**row, "registration": result("not_registered", "Driver is not registered"),
                        "connection": result("unknown", "Not registered")}
            if not self._owns(driver, rec, expected):
                return {**row, "registration": result("error", "Driver ID or URL belongs to a different registration"),
                        "connection": result("unknown", "Registration does not match")}
            state = str(driver.get("driver_state") or "UNKNOWN").upper()
            connection_status = {"ACTIVE": "ok", "ERROR": "error", "CONNECTING": "pending",
                                 "RECONNECTING": "pending", "NOT_CONFIGURED": "not_configured",
                                 "IDLE": "idle"}.get(state, "unknown")
            return {**row, "registration": result("ok", "Matching external driver is registered"),
                    "connection": result(connection_status, state.replace("_", " ").title(), driver_state=state),
                    "version": str(driver.get("version") or "")[:100]}
        except Exception as exc:
            return {**row, "registration": result("unknown", f"Remote query failed ({type(exc).__name__})"),
                    "connection": result("unknown", "Remote unavailable or access denied")}

    def inspect(self, rec):
        remotes = list(self.remotes().items())
        if not remotes:
            return []
        with ThreadPoolExecutor(max_workers=min(8, len(remotes))) as pool:
            return list(pool.map(lambda item: self._inspect(item[0], item[1], rec), remotes))

    def capture(self, previous, current, job, known_remote_ids=()):
        """Capture reachable, matching registrations before replacing the container."""
        if not previous or not previous.get("driver_id"):
            return []
        remotes = list(self.remotes().items())

        def read(item):
            rid, remote = item
            expected = self.expected_url(remote, previous)
            driver = self._read(remote, previous["driver_id"])
            if not self._owns(driver, previous, expected):
                if driver is not None:
                    job.log(f"WARNING: Remote {rid} has a conflicting registration; not modifying it")
                return None
            if current.get("driver_id") != previous.get("driver_id"):
                raise RuntimeError("Deployment would change a registered driver ID")
            url = driver.get("driver_url") or expected
            new_url = self.expected_url(remote, current)
            if not url or not new_url:
                raise RuntimeError("Cannot determine registered driver URL")
            # Refuse to replace an integration during a native setup session.
            try:
                response = self.request(remote, "GET", "/intg/setup/" +
                                        urllib.parse.quote(str(previous["driver_id"]), safe=""), timeout=4)
                if response.status_code == 200:
                    state = response.json().get("state")
                elif response.status_code in (404, 405, 501):
                    state = None
                else:
                    response.raise_for_status()
                    state = None
            except Exception:
                # A known registration must not disappear from the baseline
                # merely because its setup-status endpoint is unavailable.
                job.log(f"WARNING: Remote {rid} setup status could not be checked")
                state = None
            if state in ("NEW", "SETUP", "WAIT_USER_ACTION"):
                raise RuntimeError("Native integration setup is currently running")
            return {"remote_id": rid, "driver_id": previous["driver_id"],
                    "old_url": url, "new_url": new_url,
                    "remote_endpoint": [remote.get("scheme", "http"), remote.get("host"), remote.get("port")],
                    "state": str(driver.get("driver_state") or "UNKNOWN").upper(),
                    "version": str(driver.get("version") or ""),
                    "enabled": driver.get("enabled")}

        def safe_read(item):
            try:
                return read(item)
            except RuntimeError:
                raise
            except Exception as exc:
                if item[0] in known_remote_ids:
                    raise RuntimeError(f"Known registered Remote {item[0]} is unavailable; update deferred") from exc
                job.log(f"WARNING: Remote {item[0]} baseline unavailable ({type(exc).__name__}); connectivity cannot be verified")
                return None

        if not remotes:
            return []
        with ThreadPoolExecutor(max_workers=min(8, len(remotes))) as pool:
            return [row for row in pool.map(safe_read, remotes) if row is not None]

    def _ensure(self, row, rollback, timeout, expected_version):
        rid = row["remote_id"]
        remote = self.remotes().get(rid)
        if remote is None:
            raise RuntimeError(f"Remote {rid} is no longer configured")
        if row.get("remote_endpoint") and row["remote_endpoint"] != [remote.get("scheme", "http"), remote.get("host"), remote.get("port")]:
            raise RuntimeError(f"Remote {rid}: configured endpoint changed during deployment")
        expected = row["old_url"] if rollback else row["new_url"]
        other = row["new_url"] if rollback else row["old_url"]
        driver_id = row["driver_id"]
        path = driver_path(driver_id)
        deadline = time.monotonic() + timeout
        reconnect_after = time.monotonic() + 3
        patched = False
        expected_version = row.get("version") if rollback else expected_version
        while True:
            try:
                driver = self._read(remote, driver_id)
            except Exception:
                if time.monotonic() >= deadline:
                    raise RuntimeError(f"Remote {rid}: could not read driver status")
                time.sleep(1)
                continue
            if driver is None:
                raise RuntimeError(f"Remote {rid}: registered driver is missing")
            if str(driver.get("driver_type") or "").upper() not in ("", "EXTERNAL"):
                raise RuntimeError(f"Remote {rid}: driver is no longer external")
            actual = driver.get("driver_url")
            if actual not in (expected, other):
                raise RuntimeError(f"Remote {rid}: registration changed independently")
            if actual != expected:
                if patched:
                    if time.monotonic() >= deadline:
                        raise RuntimeError(f"Remote {rid}: driver URL did not change")
                else:
                    response = self.request(remote, "PATCH", path,
                                            json_body={"driver_url": expected}, timeout=15)
                    response.raise_for_status()
                    patched = True
            elif row["state"] != "ACTIVE" or row.get("enabled") is False:
                state = str(driver.get("driver_state") or "UNKNOWN")
                if row["state"] == "IDLE" and row.get("enabled") is not False and state in ("ERROR", "NOT_CONFIGURED"):
                    raise RuntimeError(f"Remote {rid}: idle registered driver regressed to {state}")
                return state
            elif driver.get("driver_state") == "ACTIVE":
                actual_version = str(driver.get("version") or "").lstrip("v")
                if not expected_version or actual_version == str(expected_version).lstrip("v"):
                    return "ACTIVE"
                if not patched:
                    response = self.request(remote, "PATCH", path,
                                            json_body={"driver_url": expected}, timeout=15)
                    response.raise_for_status()
                    patched = True
                elif time.monotonic() >= deadline:
                    raise RuntimeError(f"Remote {rid}: active driver reports a different version")
            elif time.monotonic() >= deadline:
                raise RuntimeError(f"Remote {rid}: previously active driver did not reconnect")
            elif not patched and time.monotonic() >= reconnect_after:
                # A Remote may retain a disconnected session after replacement.
                # PATCH the same URL to reconnect without deleting its instances.
                response = self.request(remote, "PATCH", path,
                                        json_body={"driver_url": expected}, timeout=15)
                response.raise_for_status()
                patched = True
            time.sleep(1)

    def verify(self, baseline, job, rollback=False, timeout=30, expected_version=None):
        if not baseline:
            return 0
        # Run in parallel so sleeping or slow Remotes don't multiply downtime.
        def verify_one(row):
            state = self._ensure(row, rollback, timeout, expected_version)
            job.log(f"Remote {row['remote_id']}: registration verified; connection {state}")
            return state == "ACTIVE"

        with ThreadPoolExecutor(max_workers=min(8, len(baseline))) as pool:
            return sum(pool.map(verify_one, baseline))
