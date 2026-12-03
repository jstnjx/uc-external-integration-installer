"""Unfolded Circle Core API transport and driver identity."""
from __future__ import annotations

import re
import socket
import urllib.parse
from typing import Any
import httpx

def _mask(remote: dict[str, Any]) -> dict[str, Any]:
    """Public view of a remote — never leak the PIN or API key."""
    return {
        "id": remote["id"],
        "name": remote.get("name"),
        "scheme": remote.get("scheme", "http"),
        "host": remote.get("host"),
        "port": remote.get("port"),
        "username": remote.get("username", "web-configurator"),
        "has_pin": bool(remote.get("pin")),
        "has_api_key": bool(remote.get("api_key")),
        "verify_tls": remote.get("verify_tls", False),
        "advertise_ip": remote.get("advertise_ip", ""),
    }


def parse_address(addr: str) -> tuple[str, str, int]:
    addr = (addr or "").strip()
    if not re.match(r"^https?://", addr):
        addr = "http://" + addr
    u = urllib.parse.urlparse(addr)
    scheme = u.scheme or "http"
    host = u.hostname or ""
    port = u.port or (443 if scheme == "https" else 80)
    return scheme, host, port


def detect_host_ip(target_host: str) -> str | None:
    """Local IP on the interface that routes to the remote (for driver_url)."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(1.0)
        s.connect((target_host, 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return None


def remote_request(remote: dict[str, Any], method: str, path: str,
                   json_body: Any = None, timeout: float = 15.0) -> httpx.Response:
    base = f"{remote.get('scheme', 'http')}://{remote['host']}:{remote['port']}/api"
    headers = {}
    auth = None
    if remote.get("api_key"):
        headers["Authorization"] = f"Bearer {remote['api_key']}"
    else:
        auth = httpx.BasicAuth(
            remote.get("username") or "web-configurator", remote.get("pin", "")
        )
    return httpx.request(
        method, base + path, json=json_body, auth=auth, headers=headers,
        timeout=timeout, verify=remote.get("verify_tls", False),
    )


def remote_all_drivers(remote: dict[str, Any], driver_type: str | None = None,
                       timeout: float = 10.0, strict: bool = False) -> list[dict[str, Any]]:
    """Fetch the remote's full driver list.

    GET /intg/drivers defaults to limit=10, so an unpaginated call only returns
    the first 10 (which are the pre-installed LOCAL drivers) and hides EXTERNAL
    drivers we register. Page through with the max limit until we've collected
    Pagination-Count items.
    """
    out: list[dict[str, Any]] = []
    page = 1
    while page <= 30:  # hard safety cap
        path = f"/intg/drivers?limit=100&page={page}"
        if driver_type:
            path += f"&driver_type={driver_type}"
        r = remote_request(remote, "GET", path, timeout=timeout)
        if r.status_code >= 400:
            if strict:
                r.raise_for_status()
            break
        try:
            data = r.json()
        except Exception:  # noqa: BLE001
            if strict:
                raise
            break
        if not isinstance(data, list):
            if strict:
                raise ValueError("Invalid driver list")
            break
        if not data:
            if strict and r.headers.get("Pagination-Count") and len(out) < int(r.headers["Pagination-Count"]):
                raise RuntimeError("Incomplete driver list")
            break
        out.extend(data)
        try:
            total = int(r.headers.get("Pagination-Count", len(out)))
        except (TypeError, ValueError):
            total = len(out)
        if len(out) >= total:
            break
        page += 1
    if strict and page > 30:
        raise RuntimeError("Driver pagination limit exceeded")
    return out


def _driver_url_port(url: str) -> str | None:
    m = re.search(r":(\d+)(?:/|$)", url or "")
    return m.group(1) if m else None


def _driver_is_ours(
    d: dict[str, Any], rec: dict[str, Any], expected_url: str | None = None
) -> bool:
    """Identify the external registration belonging to an installed instance.

    When the expected URL is known, compare the full URL rather than only the
    port. This deliberately distinguishes ``ws://host:8008`` from
    ``ws://host:8008/ws`` so stale Home Assistant registrations are not shown
    as healthy after upgrading the installer.
    """
    if not isinstance(d, dict) or d.get("driver_id") != rec.get("driver_id"):
        return False
    url = str(d.get("driver_url") or "")
    if url and expected_url:
        return url == expected_url
    recport = str(rec.get("port") or "")
    if url:
        # Fallback used only when the caller cannot determine the advertised URL.
        return bool(recport) and _driver_url_port(url) == recport
    # no url in the listing → only trust an explicitly EXTERNAL type (never CUSTOM/LOCAL)
    return (d.get("driver_type") or "").upper() == "EXTERNAL"


def driver_payload(entry: dict[str, Any], rec: dict[str, Any], profile: dict[str, Any],
                         advertise_ip: str, port: int) -> dict[str, Any]:
    # instance-specific driver_id/name so multiple instances register distinctly
    driver_id = rec.get("driver_id") or entry.get("driver_id") or rec.get("id") or entry.get("id")
    name = rec.get("label") or entry.get("name") or rec.get("name") or driver_id
    ws_path = str(profile.get("ws_path") or "").strip()
    if ws_path and not ws_path.startswith("/"):
        ws_path = "/" + ws_path
    ws_path = ws_path.rstrip("/") if ws_path not in ("", "/") else ""
    payload: dict[str, Any] = {
        "driver_id": driver_id,
        "name": {"en": name},
        "version": rec.get("version") or entry.get("version") or "1.0.0",
        "driver_url": f"ws://{advertise_ip}:{port}{ws_path}",
    }
    if entry.get("description"):
        payload["description"] = {"en": entry["description"]}
    if entry.get("author"):
        payload["developer"] = {"name": entry["author"]}
    return payload
