#!/usr/bin/env python3
"""
UC External Integration Installer
======================

Run directly:
    python uc_installer.py

Or via uvicorn:
    uvicorn uc_installer:app --host 0.0.0.0 --port 8900

Configuration (environment variables):
    UC_INSTALLER_HOST     bind address for the web UI      (default 0.0.0.0)
    UC_INSTALLER_PORT     bind port for the web UI         (default 8900)
    UC_INSTALLER_DATA     data directory                   (default /var/lib/uc-external-integration-installer,
                                                          falls back to ~/.local/share/...)
    UC_INSTALLER_TOKEN    optional bearer token for auth   (default: none = open)
    UC_PORT_START       first integration port           (default 8000)
    UC_REGISTRY_URL     registry JSON url
"""
from __future__ import annotations

import io
from functools import wraps
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import threading
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI, File, Header, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

APP_VERSION = "1.0.12"

REGISTRY_URL = os.environ.get(
    "UC_REGISTRY_URL",
    "https://unfolded.tools/api/integration_registry",
)
PORT_START = int(os.environ.get("UC_PORT_START", "8000"))
TOKEN = os.environ.get("UC_INSTALLER_TOKEN", "").strip()

# Self-update: the installed code is a git checkout of this repo. Updating is a
# fetch + hard reset to the tip of the branch, a dependency refresh, and a
# service restart.
UPDATE_REPO = os.environ.get(
    "UC_INSTALLER_UPDATE_REPO",
    "https://github.com/jstnjx/uc-external-integration-installer",
)
UPDATE_BRANCH = os.environ.get("UC_INSTALLER_UPDATE_BRANCH", "main")
SERVICE_UNIT = os.environ.get("UC_INSTALLER_SERVICE", "uc-external-integration-installer")

# Container labels used to identify things this installer owns.
LABEL_MANAGED = "uc.installer"
LABEL_ID = "uc.integration.id"
LABEL_INSTANCE = "uc.instance.id"
LABEL_ORDINAL = "uc.instance.ordinal"
LABEL_NAME = "uc.integration.name"
LABEL_SOURCE = "uc.integration.source"  # "image", "build", or "official-build"
LABEL_PORT = "uc.integration.port"

ALERT_WEBHOOK = os.environ.get("UC_INSTALLER_ALERT_WEBHOOK", "").strip()

HERE = Path(__file__).resolve().parent
STATIC_DIR = HERE / "static"
APP_DIR = HERE  # the installed code directory / git checkout root

PROCESS_STARTED_AT = time.time()
_host_cpu_lock = threading.Lock()
_host_cpu_sample: tuple[int, int] | None = None


def _resolve_data_dir() -> Path:
    candidate = Path(os.environ.get("UC_INSTALLER_DATA", "/var/lib/uc-external-integration-installer"))
    try:
        candidate.mkdir(parents=True, exist_ok=True)
        # confirm writable
        probe = candidate / ".write-test"
        probe.write_text("ok")
        probe.unlink()
        return candidate
    except Exception:
        fallback = Path.home() / ".local" / "share" / "uc-external-integration-installer"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


DATA_DIR = _resolve_data_dir()
APPS_DIR = DATA_DIR / "apps"
CONFIG_DIR = DATA_DIR / "config"
RUNTIME_DATA_DIR = DATA_DIR / "integration-data"
STATE_FILE = DATA_DIR / "state.json"
EVENTS_FILE = DATA_DIR / "events.jsonl"
REGISTRY_CACHE = DATA_DIR / "registry.json"
for d in (APPS_DIR, CONFIG_DIR, RUNTIME_DATA_DIR):
    d.mkdir(parents=True, exist_ok=True)

# Serializes source builds/installs (the "install queue") so concurrent installs
# don't clobber the shared clone/build directories.
_install_lock = threading.Lock()

# ---------------------------------------------------------------------------
# Event log
# ---------------------------------------------------------------------------

_events_lock = threading.Lock()


def record_event(kind: str, instance_id: str | None, message: str) -> None:
    """Append an event to the log (kept for the UI activity feed + alerts)."""
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "kind": kind,               # install | remove | register | update | state | error | alert
        "instance_id": instance_id,
        "message": message,
    }
    try:
        with _events_lock:
            with EVENTS_FILE.open("a") as fh:
                fh.write(json.dumps(entry) + "\n")
            # trim to the last ~1000 lines occasionally
            if EVENTS_FILE.stat().st_size > 500_000:
                lines = EVENTS_FILE.read_text().splitlines()[-1000:]
                EVENTS_FILE.write_text("\n".join(lines) + "\n")
    except Exception:  # noqa: BLE001
        pass
    category = _KIND_TO_CATEGORY.get(kind)
    if category:
        try:
            notify(category, message, kind=kind, instance_id=instance_id, timestamp=entry["ts"])
        except Exception:  # noqa: BLE001
            pass


def load_events(limit: int = 200) -> list[dict[str, Any]]:
    if not EVENTS_FILE.exists():
        return []
    try:
        lines = EVENTS_FILE.read_text().splitlines()[-limit:]
        out = []
        for ln in lines:
            try:
                out.append(json.loads(ln))
            except Exception:  # noqa: BLE001
                continue
        out.reverse()  # newest first
        return out
    except Exception:  # noqa: BLE001
        return []


# ---------------------------------------------------------------------------
# Notifications (GUI-configurable webhook + per-category toggles)
# ---------------------------------------------------------------------------

NOTIFY_CATEGORIES = ["install", "update", "register", "health", "remove", "maintenance", "error"]
# event kind -> notification category (kinds not listed never notify, e.g. lifecycle)
_KIND_TO_CATEGORY = {
    "install": "install", "update": "update", "register": "register",
    "alert": "health", "remove": "remove", "state": "maintenance", "error": "error",
}
DEFAULT_ALERT_EVENTS = {c: c in ("update", "health", "error") for c in NOTIFY_CATEGORIES}
ALERTS_FILE = DATA_DIR / "alerts.json"
_alerts_lock = threading.Lock()
_alerts_cache: dict[str, Any] | None = None


def load_alert_settings() -> dict[str, Any]:
    global _alerts_cache
    if _alerts_cache is not None:
        return _alerts_cache
    data: dict[str, Any] = {"webhook": "", "events": dict(DEFAULT_ALERT_EVENTS)}
    try:
        if ALERTS_FILE.exists():
            saved = json.loads(ALERTS_FILE.read_text())
            if isinstance(saved.get("webhook"), str):
                data["webhook"] = saved["webhook"].strip()
            ev = saved.get("events") or {}
            for c in NOTIFY_CATEGORIES:
                if c in ev:
                    data["events"][c] = bool(ev[c])
    except Exception:  # noqa: BLE001
        pass
    if not data["webhook"] and ALERT_WEBHOOK:
        data["webhook"] = ALERT_WEBHOOK  # environment fallback
    _alerts_cache = data
    return data


def save_alert_settings(webhook: str, events: dict[str, Any]) -> dict[str, Any]:
    global _alerts_cache
    clean = {
        "webhook": (webhook or "").strip(),
        "events": {c: bool(events.get(c, False)) for c in NOTIFY_CATEGORIES},
    }
    with _alerts_lock:
        ALERTS_FILE.write_text(json.dumps(clean, indent=2))
    _alerts_cache = clean
    return clean


def _notification_context(category: str, message: str, kind: str | None = None,
                          instance_id: str | None = None, timestamp: str | None = None) -> dict[str, Any]:
    """Build a consistent, information-rich notification payload."""
    labels = {
        "install": ("Integration installed", "✅", "white_check_mark"),
        "update": ("Update", "⬆️", "arrow_up"),
        "register": ("Remote registration", "🔗", "link"),
        "health": ("Health alert", "❤️", "warning"),
        "remove": ("Integration removed", "🗑️", "wastebasket"),
        "maintenance": ("Maintenance", "🛠️", "gear"),
        "error": ("Installer error", "❌", "rotating_light"),
    }
    title, emoji, tag = labels.get(category, ("Installer event", "ℹ️", "information_source"))
    rec = load_state().get("integrations", {}).get(instance_id or "", {})
    instance_name = rec.get("label") or rec.get("name") or instance_id
    ts = timestamp or datetime.now(timezone.utc).isoformat()
    return {
        "title": title, "emoji": emoji, "tag": tag, "category": category,
        "kind": kind or category, "message": message, "timestamp": ts,
        "instance_id": instance_id, "instance_name": instance_name,
        "host": socket.gethostname(), "service": service_unit_val(),
    }


def _notification_text(ctx: dict[str, Any]) -> str:
    lines = [f"{ctx['emoji']} **{ctx['title']}**", "", ctx["message"]]
    details = []
    if ctx.get("instance_name"):
        details.append(f"Integration: `{ctx['instance_name']}`")
    if ctx.get("instance_id") and ctx.get("instance_id") != ctx.get("instance_name"):
        details.append(f"Instance ID: `{ctx['instance_id']}`")
    details.extend([f"Host: `{ctx['host']}`", f"Time: `{ctx['timestamp']}`"])
    if details:
        lines.extend(["", "\n".join(details)])
    return "\n".join(lines)


def _fire_webhook(message: str, title: str = "UC External Integration Installer",
                  category: str = "maintenance", kind: str | None = None,
                  instance_id: str | None = None, timestamp: str | None = None) -> bool:
    url = load_alert_settings()["webhook"]
    if not url:
        return False
    ctx = _notification_context(category, message, kind, instance_id, timestamp)
    low = url.lower()
    try:
        if "discord.com/api/webhooks" in low or "discordapp.com/api/webhooks" in low:
            color = {"error": 15548997, "health": 16753920, "install": 5763719,
                     "update": 16776960, "register": 5793266, "remove": 15548997}.get(category, 9807270)
            fields = [{"name": "Host", "value": ctx["host"], "inline": True},
                      {"name": "Event", "value": ctx["kind"], "inline": True}]
            if ctx.get("instance_name"):
                fields.insert(0, {"name": "Integration", "value": str(ctx["instance_name"]), "inline": True})
            if ctx.get("instance_id"):
                fields.append({"name": "Instance ID", "value": f"`{ctx['instance_id']}`", "inline": False})
            payload = {"username": title, "embeds": [{
                "title": f"{ctx['emoji']} {ctx['title']}",
                "description": ctx["message"][:3500], "color": color, "fields": fields,
                "timestamp": ctx["timestamp"],
                "footer": {"text": f"{ctx['service']} · {ctx['category']}"},
            }]}
            r = httpx.post(url, json=payload, timeout=10.0)
        elif "ntfy" in low:
            body = _notification_text(ctx).replace("**", "")
            headers = {"Title": f"{ctx['emoji']} {ctx['title']}", "Tags": ctx["tag"],
                       "Priority": "high" if category in ("error", "health") else "default",
                       "Markdown": "yes"}
            r = httpx.post(url, content=body.encode("utf-8"), headers=headers, timeout=10.0)
        else:
            text = _notification_text(ctx)
            payload = {**ctx, "text": text, "content": text, "notification": ctx}
            r = httpx.post(url, json=payload, timeout=10.0)
        return getattr(r, "status_code", 200) < 400
    except Exception:  # noqa: BLE001
        return False


def notify(category: str, message: str, *, kind: str | None = None,
           instance_id: str | None = None, timestamp: str | None = None) -> None:
    s = load_alert_settings()
    if not s["webhook"] or not s["events"].get(category, False):
        return
    threading.Thread(
        target=_fire_webhook,
        args=(message, "UC External Integration Installer", category, kind, instance_id, timestamp),
        daemon=True,
    ).start()


# ---------------------------------------------------------------------------
# General settings (UI-configurable; first-run flag)
# ---------------------------------------------------------------------------

SETTINGS_FILE = DATA_DIR / "settings.json"
_settings_lock = threading.Lock()
_settings_cache: dict[str, Any] | None = None

_STR_SETTINGS = ("github_token", "registry_api_key", "registry_url", "update_repo", "update_branch", "update_service", "token", "installed_update_ref", "installed_update_type")


def _env_health_probe_default() -> bool:
    return os.environ.get("UC_INSTALLER_HEALTH_PROBE", "1") != "0"


def _settings_defaults() -> dict[str, Any]:
    return {
        "setup_complete": False,
        "port_start": PORT_START,
        "registry_url": REGISTRY_URL,
        "github_token": os.environ.get("GITHUB_TOKEN", ""),
        "registry_api_key": os.environ.get("UC_REGISTRY_API_KEY", ""),
        "update_repo": UPDATE_REPO,
        "update_branch": UPDATE_BRANCH,
        "update_service": SERVICE_UNIT,
        "health_probe": _env_health_probe_default(),
        "dev_builds": False,
        "installed_update_ref": "",
        "installed_update_type": "",
        "token": TOKEN,
    }


def load_settings() -> dict[str, Any]:
    global _settings_cache
    if _settings_cache is not None:
        return _settings_cache
    data = _settings_defaults()
    try:
        if SETTINGS_FILE.exists():
            saved = json.loads(SETTINGS_FILE.read_text())
            for k in _STR_SETTINGS:
                if isinstance(saved.get(k), str) and saved.get(k) != "":
                    data[k] = saved[k]
            if saved.get("port_start") not in (None, ""):
                data["port_start"] = saved["port_start"]
            if "health_probe" in saved:
                data["health_probe"] = bool(saved["health_probe"])
            if "dev_builds" in saved:
                data["dev_builds"] = bool(saved["dev_builds"])
            if saved.get("registry_url") == "https://raw.githubusercontent.com/JackJPowell/uc-intg-list/refs/heads/main/registry.json":
                data["registry_url"] = REGISTRY_URL
            for secret in ("github_token", "registry_api_key"):
                if isinstance(saved.get(secret), str):
                    data[secret] = saved[secret]
            # token may legitimately be cleared back to empty
            if "token" in saved and isinstance(saved["token"], str):
                data["token"] = saved["token"]
            data["setup_complete"] = bool(saved.get("setup_complete", False))
    except Exception:  # noqa: BLE001
        pass
    try:
        data["port_start"] = int(data["port_start"])
    except (TypeError, ValueError):
        data["port_start"] = PORT_START
    _settings_cache = data
    return data


def save_settings(patch: dict[str, Any]) -> dict[str, Any]:
    global _settings_cache
    cur = dict(load_settings())
    for k in _STR_SETTINGS:
        if k in patch and patch[k] is not None:
            cur[k] = str(patch[k]).strip()
    if patch.get("port_start") is not None:
        cur["port_start"] = patch["port_start"]
    if "health_probe" in patch and patch["health_probe"] is not None:
        cur["health_probe"] = bool(patch["health_probe"])
    if "dev_builds" in patch and patch["dev_builds"] is not None:
        cur["dev_builds"] = bool(patch["dev_builds"])
    if "setup_complete" in patch and patch["setup_complete"] is not None:
        cur["setup_complete"] = bool(patch["setup_complete"])
    try:
        cur["port_start"] = int(cur["port_start"])
    except (TypeError, ValueError):
        cur["port_start"] = PORT_START
    cur["setup_complete"] = bool(cur.get("setup_complete", False))
    with _settings_lock:
        tmp = SETTINGS_FILE.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(cur, f, indent=2)
        tmp.chmod(0o600)
        tmp.replace(SETTINGS_FILE)
    _settings_cache = cur
    return cur


def get_port_start() -> int:
    return int(load_settings().get("port_start") or PORT_START)


def registry_url_val() -> str:
    return load_settings().get("registry_url") or REGISTRY_URL


def update_repo() -> str:
    return load_settings().get("update_repo") or UPDATE_REPO


def update_branch() -> str:
    return load_settings().get("update_branch") or UPDATE_BRANCH


def service_unit_val() -> str:
    return load_settings().get("update_service") or SERVICE_UNIT


def health_probe_on() -> bool:
    return bool(load_settings().get("health_probe", True))


def token_val() -> str:
    return (load_settings().get("token") or TOKEN or "").strip()


# ---------------------------------------------------------------------------
# Persistent state
# ---------------------------------------------------------------------------

_state_lock = threading.Lock()


def load_state() -> dict[str, Any]:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            pass
    return {"integrations": {}}


def save_state(state: dict[str, Any]) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(STATE_FILE)


def record_integration(record: dict[str, Any]) -> None:
    with _state_lock:
        state = load_state()
        state["integrations"][record["id"]] = record
        save_state(state)


def forget_integration(integration_id: str) -> None:
    with _state_lock:
        state = load_state()
        state["integrations"].pop(integration_id, None)
        save_state(state)


# ---------------------------------------------------------------------------
# Remotes: multi-remote registry with saved credentials
# ---------------------------------------------------------------------------
#
# Each remote talks the Unfolded Circle Core-API. Registering an external
# integration is POST /api/intg/drivers with the driver metadata and its
# ws:// url, authenticated as web-configurator:<PIN> (HTTP Basic) or with an
# API key (Bearer). Credentials are stored on disk — see the README security note.

REMOTES_FILE = DATA_DIR / "remotes.json"
_remotes_lock = threading.Lock()


def load_remotes() -> dict[str, Any]:
    if REMOTES_FILE.exists():
        try:
            return json.loads(REMOTES_FILE.read_text())
        except Exception:
            pass
    return {"remotes": {}, "active": None}


def save_remotes(data: dict[str, Any]) -> None:
    tmp = REMOTES_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(REMOTES_FILE)
    try:
        os.chmod(REMOTES_FILE, 0o600)  # credentials live here
    except OSError:
        pass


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
                       timeout: float = 10.0) -> list[dict[str, Any]]:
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
            break
        try:
            data = r.json()
        except Exception:  # noqa: BLE001
            break
        if not isinstance(data, list) or not data:
            break
        out.extend(data)
        try:
            total = int(r.headers.get("Pagination-Count", len(out)))
        except (TypeError, ValueError):
            total = len(out)
        if len(out) >= total:
            break
        page += 1
    return out


def build_driver_payload(entry: dict[str, Any], rec: dict[str, Any],
                         advertise_ip: str, port: int) -> dict[str, Any]:
    # instance-specific driver_id/name so multiple instances register distinctly
    driver_id = rec.get("driver_id") or entry.get("driver_id") or rec.get("id") or entry.get("id")
    name = rec.get("label") or entry.get("name") or rec.get("name") or driver_id
    profile = external_runtime_profile(entry)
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


# ---------------------------------------------------------------------------
# Registry client
# ---------------------------------------------------------------------------

_registry_cache: dict[str, Any] | None = None
_registry_lock = threading.Lock()
_registry_fetched = 0.0
_registry_source = ""
_registry_error = None
_REGISTRY_TTL = 300


def fetch_registry(force: bool = False) -> dict[str, Any]:
    global _registry_cache, _registry_fetched, _registry_source, _registry_error
    with _registry_lock:
        url = registry_url_val()
        now = time.monotonic()
        if _registry_cache is not None and _registry_source == url and not force and now - _registry_fetched < _REGISTRY_TTL:
            return _registry_cache
        headers = {"Accept": "application/json", "Cache-Control": "no-cache"}
        key = load_settings().get("registry_api_key")
        parsed = urllib.parse.urlparse(url)
        if key and parsed.scheme == "https" and parsed.hostname == "unfolded.tools":
            headers["X-API-Key"] = key
        try:
            resp = httpx.get(url, headers=headers, timeout=20.0, follow_redirects=False)
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, dict) or not isinstance(data.get("integrations"), list):
                raise ValueError("Invalid integration registry response")
            tmp = REGISTRY_CACHE.with_suffix(".tmp")
            tmp.write_text(json.dumps(data))
            tmp.replace(REGISTRY_CACHE)
            _registry_cache, _registry_source = data, url
            _registry_error = None
        except Exception as exc:
            _registry_error = type(exc).__name__
            if force:
                raise HTTPException(502, "Registry refresh failed; retained last known registry") from exc
            if _registry_cache is None and REGISTRY_CACHE.exists():
                _registry_cache = json.loads(REGISTRY_CACHE.read_text())
                _registry_source = url
            if _registry_cache is None or _registry_source != url:
                raise
            # Retry a failed refresh in one minute, not once per request.
            _registry_fetched = now - _REGISTRY_TTL + 60
            return _registry_cache
        _registry_fetched = now
        return _registry_cache

def find_integration(integration_id: str) -> dict[str, Any] | None:
    data = fetch_registry()
    for it in data.get("integrations", []):
        if it.get("id") == integration_id:
            return it
    return None


# The registry is served from a GitHub repo; show which commit of that repo we're
# looking at. Resolved from the raw URL and cached; refreshed in the background so
# it never adds latency to /api/health (which gets pinged during self-updates).
_reg_commit = {"sha": None, "ts": 0.0, "refreshing": False}
_reg_commit_lock = threading.Lock()


def _registry_repo_ref() -> tuple[str, str, str] | None:
    m = re.match(r"https?://raw\.githubusercontent\.com/([^/]+)/([^/]+)/(.+)", registry_url_val())
    if not m:
        return None
    owner, repo, rest = m.group(1), m.group(2), m.group(3)
    parts = rest.split("/")
    branch = parts[2] if parts[:2] == ["refs", "heads"] and len(parts) > 2 else parts[0]
    return owner, repo, branch


def _refresh_registry_commit() -> None:
    try:
        ref = _registry_repo_ref()
        if ref:
            owner, repo, branch = ref
            resp = httpx.get(
                f"https://api.github.com/repos/{owner}/{repo}/commits/{branch}",
                headers=github_headers(),
                timeout=10.0, follow_redirects=False,
            )
            resp.raise_for_status()
            _reg_commit["sha"] = resp.json()["sha"][:7]
    except Exception:
        pass  # keep last known value
    finally:
        _reg_commit["ts"] = time.time()
        _reg_commit["refreshing"] = False


def registry_commit() -> str | None:
    """Return the cached registry-repo commit; kick off an async refresh if stale."""
    with _reg_commit_lock:
        stale = time.time() - _reg_commit["ts"] > 900
        if stale and not _reg_commit["refreshing"]:
            _reg_commit["refreshing"] = True
            threading.Thread(target=_refresh_registry_commit, daemon=True).start()
    return _reg_commit["sha"]


PLACEHOLDER_REPO = "https://github.com/unfoldedcircle/"

# Official integrations use the same Integration API as community integrations,
# but their repositories are primarily packaged for the Remote firmware. These
# profiles describe the small adaptations required for a standalone Docker build.
# Registry entries may override/extend a profile with an ``external_runtime`` map.
OFFICIAL_INTEGRATION_PROFILES: dict[str, dict[str, Any]] = {
    "uc-intg-hass": {
        "driver_id": "hass_external",
        "skip_repo_dockerfile": True,
        "patch_driver_metadata": True,
        # The Rust integration exposes its Integration API only at /ws.
        # Registering the bare host causes the Remote to request GET / and
        # receive HTTP 404, which makes setup time out.
        "ws_path": "/ws",
    },
    "uc-intg-denonavr": {
        "driver_id": "denonavr_external",
        "python_image": "python:3.11-slim",
        "python_entrypoint": "intg-denonavr/driver.py",
        "patch_driver_metadata": True,
    },
    "uc-intg-androidtv": {
        "driver_id": "androidtv_external",
        "python_image": "python:3.11-slim",
        "python_entrypoint": "src/driver.py",
        "patch_driver_metadata": True,
        "environment": {"UC_DATA_HOME": "/data"},
        "persistent_mounts": [{"name": "data", "target": "/data"}],
    },
    "uc-intg-appletv": {
        "driver_id": "appletv_external",
        "python_image": "python:3.11-slim",
        "python_entrypoint": "intg-appletv/driver.py",
        "patch_driver_metadata": True,
    },
    "integration-globalcache": {
        "driver_id": "uc_gc_external_driver",
        "patch_driver_metadata": True,
    },
    "integration-roon": {
        "driver_id": "uc_roon_external_driver",
        "patch_driver_metadata": True,
    },
}

OFFICIAL_PROFILE_BY_REPOSITORY = {
    "unfoldedcircle/integration-home-assistant": "uc-intg-hass",
    "unfoldedcircle/integration-denonavr": "uc-intg-denonavr",
    "unfoldedcircle/integration-androidtv": "uc-intg-androidtv",
    "unfoldedcircle/integration-appletv": "uc-intg-appletv",
    "unfoldedcircle/integration-globalcache": "integration-globalcache",
    "unfoldedcircle/integration-roon": "integration-roon",
}

# Some repositories contain more than the UC integration itself. These profiles
# constrain source builds to the actual integration directory so unrelated
# daemons, tools, and their dependencies are never copied into the image.
REPOSITORY_RUNTIME_PROFILES: dict[str, dict[str, Any]] = {
    "jstnjx/ps5-control-uc": {
        "source_subdir": "integration/source",
        "skip_repo_dockerfile": True,
        "python_image": "python:3.12-slim",
        "python_entrypoint": "driver.py",
    },
}


def external_runtime_profile(entry: dict[str, Any] | None) -> dict[str, Any]:
    """Return the standalone-container runtime profile for a registry entry."""
    if not entry:
        return {}
    entry_id = str(entry.get("id") or "")
    repository = re.sub(r"^https?://github\.com/", "", str(entry.get("repository") or "").strip())
    repository = re.sub(r"\.git$", "", repository).rstrip("/").lower()
    profile_id = entry_id if entry_id in OFFICIAL_INTEGRATION_PROFILES else OFFICIAL_PROFILE_BY_REPOSITORY.get(repository, "")
    repository_profile = dict(REPOSITORY_RUNTIME_PROFILES.get(repository, {}))
    official_profile = dict(OFFICIAL_INTEGRATION_PROFILES.get(profile_id, {}))
    profile = repository_profile
    profile.update(official_profile)
    known_official = bool(official_profile)
    builtin_env = dict(profile.get("environment") or {})
    supplied = entry.get("external_runtime")
    if isinstance(supplied, dict):
        profile.update(supplied)
        supplied_env = supplied.get("environment")
        if isinstance(supplied_env, dict):
            builtin_env.update({str(k): str(v) for k, v in supplied_env.items()})
    if entry.get("official") or known_official:
        # External official drivers are registered explicitly. Publishing the
        # firmware driver id over mDNS would collide with the built-in driver.
        builtin_env.setdefault("UC_DISABLE_MDNS_PUBLISH", "true")
        raw_driver_id = str(entry.get("driver_id") or entry.get("id") or "official")
        profile.setdefault("driver_id", f"{raw_driver_id}_external")
        profile.setdefault("patch_driver_metadata", True)
    if builtin_env:
        profile["environment"] = builtin_env
    return profile


def entry_base_driver_id(entry: dict[str, Any]) -> str:
    profile = external_runtime_profile(entry)
    return str(profile.get("driver_id") or entry.get("driver_id") or entry.get("id") or "integration")


def entry_snapshot(entry: dict[str, Any]) -> dict[str, Any]:
    """Persist enough source metadata to rebuild non-registry integrations."""
    snapshot: dict[str, Any] = {
        "id": str(entry.get("id") or "integration"),
        "name": str(entry.get("name") or entry.get("id") or "Integration"),
        "repository": str(entry.get("repository") or ""),
        "driver_id": str(entry_base_driver_id(entry)),
        "official": bool(entry.get("official")),
        "custom": bool(entry.get("custom")),
    }
    for key in ("description", "author"):
        if entry.get(key):
            snapshot[key] = str(entry[key])
    runtime = entry.get("external_runtime")
    if isinstance(runtime, dict):
        snapshot["external_runtime"] = runtime
    if entry.get("custom"):
        snapshot["custom_name_explicit"] = bool(entry.get("custom_name_explicit"))
        snapshot["custom_driver_id_explicit"] = bool(entry.get("custom_driver_id_explicit"))
    return snapshot


def entry_from_record(rec: dict[str, Any]) -> dict[str, Any]:
    """Reconstruct an install entry when it is not present in the registry."""
    saved = rec.get("entry_snapshot")
    if isinstance(saved, dict):
        entry = dict(saved)
    else:
        integration_id = str(rec.get("integration_id") or rec.get("id") or "integration")
        entry = {
            "id": integration_id,
            "name": rec.get("name") or integration_id,
            "repository": rec.get("repository") or "",
            "driver_id": rec.get("base_driver_id") or rec.get("driver_id") or integration_id,
            "official": bool(rec.get("official")),
            "custom": bool(rec.get("custom")),
        }
        runtime = rec.get("external_runtime")
        if isinstance(runtime, dict):
            entry["external_runtime"] = runtime
    entry.setdefault("id", str(rec.get("integration_id") or rec.get("id") or "integration"))
    entry.setdefault("name", rec.get("name") or entry["id"])
    entry.setdefault("repository", rec.get("repository") or "")
    entry.setdefault("driver_id", rec.get("base_driver_id") or rec.get("driver_id") or entry["id"])
    return entry


def installed_entry(integration_id: str) -> dict[str, Any] | None:
    for rec in load_state().get("integrations", {}).values():
        if str(rec.get("integration_id") or rec.get("id")) == integration_id:
            return entry_from_record(rec)
    return None


def resolve_integration_entry(integration_id: str) -> dict[str, Any] | None:
    try:
        registry_entry = find_integration(integration_id)
    except Exception:  # registry availability must not break stored custom entries
        registry_entry = None
    return registry_entry or installed_entry(integration_id)


def runtime_entry_for_record(rec: dict[str, Any]) -> dict[str, Any]:
    saved = entry_from_record(rec)
    if external_runtime_profile(saved).get("isolated_identity"):
        return saved
    return resolve_integration_entry(rec.get("integration_id", rec.get("id"))) or saved


def is_installable(entry: dict[str, Any]) -> bool:
    repo = (entry.get("repository") or "").strip()
    if not repo or not repo.startswith(("http://", "https://")):
        return False
    # Placeholder official entries point only at the organization and have no
    # public source repository to build.
    if repo.rstrip("/") == PLACEHOLDER_REPO.rstrip("/"):
        return False
    parsed = urllib.parse.urlparse(repo)
    return bool(parsed.hostname and parsed.path.strip("/"))


def image_from_repo(repo: str, tag: str = "latest") -> str:
    """ghcr.io/<owner>/<name>:<tag> derived from a GitHub repo url."""
    r = repo.strip()
    r = re.sub(r"^https?://github\.com/", "", r)
    r = re.sub(r"\.git$", "", r)
    return f"ghcr.io/{r.lower()}:{tag or 'latest'}"


def owner_repo(repo: str) -> tuple[str, str]:
    value = repo.strip()
    parsed = urllib.parse.urlparse(value if "://" in value else f"https://github.com/{value}")
    if (parsed.hostname or "").lower() != "github.com":
        return "", ""
    parts = [part for part in parsed.path.strip("/").split("/") if part]
    if len(parts) < 2:
        return "", ""
    return parts[0], re.sub(r"\.git$", "", parts[1])


def normalize_ws_path(value: str | None) -> str:
    """Validate an optional WebSocket endpoint path used in Remote registration."""
    path = str(value or "").strip()
    if not path or path == "/":
        return ""
    # Reject complete URLs before adding a leading slash. Otherwise a value such
    # as ``https://host/ws`` would become ``/https://host/ws`` and look like a
    # syntactically valid path to urlsplit().
    original = urllib.parse.urlsplit(path)
    if original.scheme or original.netloc or path.startswith("//"):
        raise HTTPException(400, "WebSocket path must be a URL path, not a complete URL")
    if not path.startswith("/"):
        path = "/" + path
    parsed = urllib.parse.urlsplit(path)
    if parsed.query or parsed.fragment:
        raise HTTPException(400, "WebSocket path must not contain a query or fragment")
    if "\\" in path or ".." in Path(path).parts:
        raise HTTPException(400, "WebSocket path contains unsupported traversal segments")
    if len(path) > 256 or any(ord(ch) < 32 for ch in path):
        raise HTTPException(400, "WebSocket path is invalid")
    return path.rstrip("/") or ""


def normalize_repository_url(repository: str) -> str:
    """Validate and normalize a public HTTP(S) Git repository URL."""
    value = (repository or "").strip()
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:\.git)?", value):
        value = f"https://github.com/{value}"
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(400, "Enter a valid public HTTP(S) Git repository URL")
    if parsed.username or parsed.password:
        raise HTTPException(400, "Repository URLs containing credentials are not accepted")
    if parsed.query or parsed.fragment:
        raise HTTPException(400, "Repository URLs must not contain query parameters or fragments")
    path = re.sub(r"/+", "/", parsed.path or "").rstrip("/")
    if not path or path == "/":
        raise HTTPException(400, "The repository URL must include a repository path")
    host = (parsed.hostname or "").lower()
    try:
        parsed_port = parsed.port
    except ValueError as exc:
        raise HTTPException(400, "The repository URL contains an invalid port") from exc
    port = f":{parsed_port}" if parsed_port else ""
    normalized = urllib.parse.urlunparse((parsed.scheme.lower(), host + port, path, "", "", ""))
    return normalized


def clean_repo_relative_path(value: str | None, field_name: str) -> str:
    cleaned = str(value or "").strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or cleaned == ".":
        return ""
    relative = Path(cleaned)
    if relative.is_absolute() or ".." in relative.parts:
        raise HTTPException(400, f"{field_name} must be a relative path inside the repository")
    return relative.as_posix()


def validate_git_ref(value: str | None) -> str:
    ref = str(value or "latest").strip() or "latest"
    if len(ref) > 200 or ref.startswith("-") or any(ord(ch) < 32 for ch in ref):
        raise HTTPException(400, "The Git ref is invalid")
    return ref


def custom_integration_slug(repository: str) -> str:
    parsed = urllib.parse.urlparse(repository)
    parts = [p for p in parsed.path.strip("/").split("/") if p]
    tail = parts[-2:] if len(parts) >= 2 else parts
    raw = "-".join([parsed.hostname or "repo", *tail])
    raw = re.sub(r"\.git$", "", raw, flags=re.IGNORECASE)
    slug = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")
    return ("custom-" + slug)[:72].rstrip("-") or f"custom-{uuid.uuid4().hex[:10]}"


def image_candidate_for_entry(entry: dict[str, Any], tag: str = "latest") -> str | None:
    """Resolve a prebuilt image when one is safe to use.

    Official source builds patch driver metadata to a distinct external id, so a
    generic firmware image cannot be used unless the registry explicitly marks a
    prebuilt image as standalone-ready.
    """
    profile = external_runtime_profile(entry)
    if profile.get("force_source_build"):
        return None
    configured = profile.get("docker_image") or entry.get("docker_image")
    if configured:
        if profile.get("patch_driver_metadata") and not profile.get("prebuilt_standalone"):
            return None
        if profile.get("latest_only") and (tag or "latest") != "latest":
            return None
        arches = profile.get("image_arches")
        if arches:
            host = platform.machine().lower()
            normalized = "amd64" if host in ("x86_64", "amd64") else "arm64" if host in ("aarch64", "arm64") else host
            if normalized not in {str(a).lower() for a in arches}:
                return None
        image = str(configured).replace("{version}", tag or "latest")
        if tag != "latest" and "{version}" not in str(configured) and image.rsplit(":", 1)[-1] != tag:
            # Never report a selected release while actually pulling a moving/fixed unrelated tag.
            return None
        return image
    if entry.get("official") or profile.get("patch_driver_metadata"):
        return None
    owner, repo = owner_repo(str(entry.get("repository") or ""))
    if not owner or not repo:
        return None
    return image_from_repo(str(entry.get("repository") or ""), tag)


# ---- integration versions (GitHub releases / tags) -------------------------

_versions_cache: dict[str, dict[str, Any]] = {}
_versions_lock = threading.Lock()
_VERSIONS_TTL = 300  # 1 hour — GitHub's unauthenticated API is rate-limited


def github_headers() -> dict[str, str]:
    headers = {"User-Agent": "uc-external-integration-installer",
               "Accept": "application/vnd.github+json"}
    token = load_settings().get("github_token")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _gh(url: str) -> Any:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or parsed.hostname != "api.github.com":
        raise ValueError("GitHub API requests must use api.github.com over HTTPS")
    resp = httpx.get(url, headers=github_headers(), timeout=12.0, follow_redirects=False)
    resp.raise_for_status()
    return resp.json()

def _fetch_repo_versions(owner: str, repo: str) -> list[dict[str, Any]]:
    """Newest-first list of {tag, published_at, prerelease}. Releases, else tags."""
    try:
        releases = _gh(f"https://api.github.com/repos/{owner}/{repo}/releases?per_page=30")
        out = [
            {"tag": r["tag_name"], "published_at": r.get("published_at"),
             "prerelease": r.get("prerelease", False), "notes": r.get("body") or "", "url": r.get("html_url")}
            for r in releases if r.get("tag_name") and not r.get("draft")
        ]
        if out:
            return out
    except Exception:
        pass
    try:
        tags = _gh(f"https://api.github.com/repos/{owner}/{repo}/tags?per_page=30")
        return [{"tag": t["name"], "published_at": None, "prerelease": bool(re.search(r"(?:alpha|beta|rc|pre|dev)", t["name"], re.I))}
                for t in tags if t.get("name")]
    except Exception:
        raise


def registry_versions(entry: dict[str, Any]) -> list[dict[str, Any]]:
    versions = entry.get("versions")
    if not isinstance(versions, dict):
        return []
    out = []
    for channel, pre in (("release", False), ("pre_release", True)):
        for row in versions.get(channel) or []:
            if isinstance(row, dict):
                tag = row.get("tag_name") or row.get("tag") or row.get("version")
                if tag:
                    out.append({"tag": str(tag), "published_at": row.get("published_at"),
                                "prerelease": pre, "notes": row.get("body") or row.get("release_notes") or "", "url": row.get("html_url")})
    return sorted(out, key=lambda x: (_vkey(x["tag"]), x.get("published_at") or ""), reverse=True)


def repo_versions(repo: str) -> list[dict[str, Any]]:
    owner, name = owner_repo(repo)
    if not owner or not name:
        return []
    key = f"{owner}/{name}".lower()
    try:
        data = fetch_registry()
        for entry in data.get("integrations", []):
            eo, en = owner_repo(entry.get("repository") or "")
            if f"{eo}/{en}".lower() == key:
                rows = registry_versions(entry)
                if (rows or data.get("versions_complete") is True) and not _registry_error:
                    return rows
                if rows:
                    # Keep registry results as a fallback if GitHub is rate limited.
                    with _versions_lock:
                        if key not in _versions_cache:
                            _versions_cache[key] = {"ts": 0, "items": rows}
                break
    except Exception:
        pass
    now = time.monotonic()
    with _versions_lock:
        cached = _versions_cache.get(key)
        if cached and now - cached["ts"] < _VERSIONS_TTL:
            return cached["items"]
        try:
            items = _fetch_repo_versions(owner, name)
        except Exception:
            return cached["items"] if cached else []
        _versions_cache[key] = {"ts": now, "items": items}
        return items

def _vkey(tag: str) -> tuple:
    # Numeric release components, then pre-release stage and number.
    m = re.search(r"(\d+(?:\.\d+){0,3})(?:[-.]?(alpha|beta|rc|pre|dev)[.-]?(\d*)?)?", tag or "", re.I)
    if not m:
        return (0, 0, 0, 0, 0, 0)
    nums = [int(n) for n in m.group(1).split(".")]
    stage = {None: 5, "dev": 0, "alpha": 1, "beta": 2, "pre": 3, "rc": 4}
    return (*((nums + [0]*4)[:4]), stage[m.group(2).lower() if m.group(2) else None], int(m.group(3) or 0))


def version_gt(a: str, b: str) -> bool:
    return _vkey(a) > _vkey(b)


def update_policy(rec: dict[str, Any]) -> dict[str, Any]:
    if rec.get("inherit_update_policy"):
        return {"mode": _management_settings()["default_policy"], "delay_days": 0, "maintenance_window": ""}
    return rec.get("update_policy") or {"mode": "stable" if rec.get("auto_update") else "notify",
                                        "delay_days": 0, "maintenance_window": ""}


def compute_update(rec: dict[str, Any]) -> dict[str, Any]:
    installed = rec.get("version") or "latest"
    policy = update_policy(rec)
    versions = repo_versions(rec.get("repository") or "")
    ignored = set(rec.get("ignored_versions") or [])
    candidates = [v for v in versions if v["tag"] not in ignored and (policy.get("mode") == "prerelease" or not v.get("prerelease"))]
    latest = max(candidates, key=lambda v: _vkey(v["tag"]), default=None)
    tag = latest["tag"] if latest else None
    available = bool(tag and installed != "latest" and version_gt(tag, installed))
    if tag and installed == "latest":
        # Legacy floating installs: only update when release publication is newer
        # than the last successful deployment, never on every scheduler pass.
        try:
            available = datetime.fromisoformat(latest["published_at"].replace("Z", "+00:00")) > datetime.fromisoformat((rec.get("updated_at") or rec["installed_at"]).replace("Z", "+00:00"))
        except (KeyError, TypeError, ValueError, AttributeError):
            available = False
    return {"installed_version": installed, "latest_version": tag,
            "update_available": available, "published_at": latest.get("published_at") if latest else None,
            "policy": policy, "ignored_versions": rec.get("ignored_versions", []), "notes": latest.get("notes", "") if latest else ""}


def update_due(policy: dict[str, Any], update: dict[str, Any], now: datetime | None = None) -> bool:
    if policy.get("mode") not in {"stable", "prerelease", "scheduled"} or not update.get("update_available"):
        return False
    if policy["mode"] != "scheduled":
        return True
    now = now or datetime.now().astimezone()
    delay = int(policy.get("delay_days") or 0)
    if delay:
        try:
            published = datetime.fromisoformat(update["published_at"].replace("Z", "+00:00"))
            if (now - published).total_seconds() < delay * 86400:
                return False
        except (KeyError, TypeError, ValueError, AttributeError):
            return False
    window = policy.get("maintenance_window") or ""
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d-([01]\d|2[0-3]):[0-5]\d", window):
        return False
    start, end = window.split("-")
    if start == end:
        return False
    clock = now.strftime("%H:%M")
    return start <= clock < end if start < end else clock >= start or clock < end

# ---------------------------------------------------------------------------
# Docker layer (lazy — the service still starts without a running daemon)
# ---------------------------------------------------------------------------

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


def base_environment(port: int, entrypoint: str | None,
                     entry: dict[str, Any] | None = None) -> dict[str, str]:
    env = {
        "UC_CONFIG_HOME": "/config",
        "UC_INTEGRATION_INTERFACE": "0.0.0.0",
        "UC_INTEGRATION_HTTP_PORT": str(port),
        # Managed integrations are registered explicitly through the Remote Core API.
        # Disabling mDNS avoids duplicate-service races during rebuilds, which can
        # make ucapi-based drivers exit and restart several times before stabilizing.
        "UC_DISABLE_MDNS_PUBLISH": "true",
        "PYTHONUNBUFFERED": "1",
    }
    profile_env = external_runtime_profile(entry).get("environment") or {}
    env.update({str(k): str(v) for k, v in profile_env.items()})
    if entrypoint:
        # Only set for the generic source build; makes package-relative imports
        # resolve regardless of where the entrypoint file lives in the tree.
        env["UC_ENTRYPOINT"] = entrypoint
        env["PYTHONPATH"] = "/app"
    return env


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


def _port_free(port: int, exclude: str | None = None) -> bool:
    """Free = not claimed by another managed instance and not bound on the host."""
    for iid, rec in load_state()["integrations"].items():
        if iid != exclude and str(rec.get("port")) == str(port):
            return False
    with _jobs_lock:
        if any(j.status == "running" and getattr(j, "port", None) == port and j.integration_id != exclude for j in JOBS.values()):
            return False
    if exclude:
        current = load_state()["integrations"].get(exclude, {})
        if str(current.get("port")) == str(port) and _container_for(exclude) is not None:
            return True
    return not _host_port_bound(port)


def next_free_port(exclude: str | None = None) -> int:
    port = get_port_start()
    while port <= 65535 and not _port_free(port, exclude=exclude):
        port += 1
    if port > 65535:
        raise HTTPException(409, "No available integration port")
    return port


def resolve_port(requested: int | None, instance_id: str | None = None) -> int:
    """Validate a requested port or auto-assign a free one."""
    if requested:
        if not 1 <= int(requested) <= 65535:
            raise HTTPException(400, "Port must be between 1 and 65535")
        if not _port_free(int(requested), exclude=instance_id):
            raise HTTPException(409, f"Port {requested} is already in use — pick another or leave it blank to auto-assign.")
        return int(requested)
    current = load_state()["integrations"].get(instance_id or "", {})
    if current.get("port"):
        return resolve_port(int(current["port"]), instance_id)
    return next_free_port(exclude=instance_id)


# ---- instances -------------------------------------------------------------


def next_instance_id(integration_id: str) -> tuple[str, int]:
    """(instance_id, ordinal) for a NEW instance. First instance reuses the
    integration id (backward compatible); extras get an -iN suffix."""
    state = dict(load_state()["integrations"])
    with _jobs_lock:
        state.update({j.integration_id: {} for j in JOBS.values() if j.status == "running"})
    if integration_id not in state:
        return integration_id, 1
    n = 2
    while f"{integration_id}-i{n}" in state:
        n += 1
    return f"{integration_id}-i{n}", n


def instance_driver_id(base: str, ordinal: int) -> str:
    return base if ordinal <= 1 else f"{base}_{ordinal}"


def instance_label(name: str, ordinal: int) -> str:
    return name if ordinal <= 1 else f"{name} #{ordinal}"


def integration_instances(integration_id: str) -> list[str]:
    return [iid for iid, rec in load_state()["integrations"].items()
            if rec.get("integration_id", iid) == integration_id]


def reconcile_state() -> None:
    """On startup, adopt managed containers missing from state (e.g. after a
    manual docker action) so the UI reflects reality."""
    try:
        client = get_docker()
        containers = client.containers.list(all=True, filters={"label": f"{LABEL_MANAGED}=managed"})
    except Exception:  # noqa: BLE001
        return
    state = load_state()
    changed = False
    for c in containers:
        instance_id = c.name
        if re.search(r"-rollback-[a-f0-9]{12}$", instance_id):
            continue
        if instance_id in state["integrations"]:
            continue
        labels = c.attrs.get("Config", {}).get("Labels", {}) or {}
        integration_id = labels.get(LABEL_ID, instance_id)
        try:
            ordinal = int(labels.get(LABEL_ORDINAL, "1"))
        except ValueError:
            ordinal = 1
        try:
            port = int(labels.get(LABEL_PORT, "0"))
        except ValueError:
            port = 0
        name = labels.get(LABEL_NAME, integration_id)
        image = (c.image.tags or [""])[0] if c.image else ""
        state["integrations"][instance_id] = {
            "instance_id": instance_id, "id": instance_id, "integration_id": integration_id,
            "instance": ordinal, "name": name, "label": instance_label(name, ordinal),
            "driver_id": instance_driver_id(
                entry_base_driver_id(find_integration(integration_id) or {"id": integration_id}), ordinal),
            "repository": (find_integration(integration_id) or {}).get("repository", ""),
            "image": image, "source": labels.get(LABEL_SOURCE, "unknown"), "port": port,
            "env": {}, "entrypoint": "", "version": "latest", "stack": None,
            "installed_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "adopted": True,
        }
        changed = True
        record_event("state", instance_id, f"Adopted orphaned container '{instance_id}'")
    if changed:
        save_state(state)


# ---- source build helpers --------------------------------------------------

GENERIC_DOCKERFILE = """FROM __PYTHON_IMAGE__

ENV PYTHONUNBUFFERED=1
ENV PIP_NO_CACHE_DIR=1

RUN apt-get update && apt-get install -y --no-install-recommends \\
    git gcc libc6-dev libffi-dev libssl-dev \\
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY . /app

RUN if [ -f requirements.txt ]; then pip install -r requirements.txt; fi
RUN if [ -f pyproject.toml ] && grep -Eq '^\\[(build-system|project)\\]' pyproject.toml; then pip install .; fi

COPY docker-entry.external.sh /usr/local/bin/docker-entry.external.sh
RUN chmod +x /usr/local/bin/docker-entry.external.sh

CMD ["/usr/local/bin/docker-entry.external.sh"]
"""

GENERIC_ENTRY = """#!/usr/bin/env sh
set -eu
cd /app
export PYTHONPATH="/app:${PYTHONPATH:-}"

# Run a python file the right way: if it sits inside a package (its directory has
# an __init__.py), import it as a module so relative imports work; otherwise run
# the file directly.
run_py() {
  f="$1"
  dir="$(dirname "$f")"
  if [ "$dir" != "." ] && [ -f "$dir/__init__.py" ]; then
    mod="$(echo "${f%.py}" | sed 's#/#.#g')"
    echo "Launching module $mod"
    exec python -m "$mod"
  fi
  echo "Launching script $f"
  exec python "$f"
}

if [ -n "${UC_ENTRYPOINT:-}" ] && [ -f "$UC_ENTRYPOINT" ]; then run_py "$UC_ENTRYPOINT"; fi
if [ -f main.py ]; then run_py main.py; fi
if [ -f driver.py ]; then run_py driver.py; fi
FOUND="$(find . -maxdepth 4 -type f -name '*.py' \
  ! -path './tests/*' ! -path './test/*' ! -path './tools/*' ! -path './scripts/*' \
  | grep -E '/(driver|main|integration|intg)([-_][^/]*)?\\.py$' \
  | grep -Ev '/(custom|build|generate|generated|test|setup|release|migrate)[-_]' \
  | head -n1 || true)"
if [ -n "$FOUND" ]; then run_py "${FOUND#./}"; fi
echo "No Python entrypoint found. Set UC_ENTRYPOINT."
exit 1
"""


def detect_entrypoint(app_dir: Path, preferred: str | None = None) -> str:
    """Find the runnable Python driver, never a build/test metadata helper."""
    if preferred:
        candidate = app_dir / preferred
        if candidate.is_file():
            return preferred
        raise RuntimeError(f"Configured Python entrypoint does not exist: {preferred}")

    ignored_dirs = {
        ".git", ".github", ".venv", "venv", "tests", "test", "tools",
        "scripts", "build", "dist", "docs", "examples", "locales",
    }
    ignored_prefixes = (
        "custom_", "build_", "generate_", "generated_", "test_", "tests_",
        "setup_", "release_", "migrate_",
    )

    ranked: list[tuple[int, int, str]] = []
    for path in app_dir.glob("**/*.py"):
        rel = path.relative_to(app_dir)
        if len(rel.parts) > 4 or any(part.lower() in ignored_dirs for part in rel.parts[:-1]):
            continue
        name = rel.name.lower()
        stem = rel.stem.lower()
        if stem.startswith(ignored_prefixes) or stem.endswith(("_test", "_tests", "_helper")):
            continue
        if name == "driver.py":
            score = 100
        elif name == "main.py":
            score = 90
        elif name == "integration.py":
            score = 80
        elif re.fullmatch(r"(?:driver|main|integration|intg)[-_].+\.py", name):
            score = 70
        elif re.fullmatch(r".+[-_](?:driver|integration|intg)\.py", name):
            score = 60
        else:
            continue
        ranked.append((-score, len(rel.parts), str(rel)))

    if not ranked:
        return ""
    ranked.sort()
    return ranked[0][2]


# --- multi-language source builds -------------------------------------------
# Integrations aren't all Python — they're written in Node/TypeScript, C#,
# Rust, Go, etc. When the repo ships no Dockerfile, detect the stack from its
# files and generate an appropriate build+run recipe. Each image reads the same
# UC_* env vars at runtime (passed by the container), so no per-language env is
# needed — only the build toolchain and the start command differ.

NODE_DOCKERFILE = r"""FROM node:22-bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends git python3 make g++ && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY . /app
RUN if [ -f package-lock.json ]; then npm ci || npm install; else npm install; fi
RUN node -e "const s=require('./package.json').scripts||{};process.exit(s.build?0:1)" && npm run build || true
CMD ["sh","/app/uc-entry.node.sh"]
"""

NODE_ENTRY = r"""#!/bin/sh
set -e
cd /app
if node -e "const s=require('./package.json').scripts||{};process.exit(s.start?0:1)" 2>/dev/null; then
  echo "Starting via: npm start"; exec npm start
fi
MAIN=$(node -e "try{const p=require('./package.json');let m=p.main;if(p.bin&&typeof p.bin==='object'){m=Object.values(p.bin)[0]||m}else if(typeof p.bin==='string'){m=p.bin}console.log(m||'')}catch(e){}")
if [ -n "$MAIN" ] && [ -f "$MAIN" ]; then echo "Starting $MAIN"; exec node "$MAIN"; fi
for f in dist/index.js dist/driver.js dist/main.js build/index.js index.js driver.js src/index.js src/driver.js; do
  [ -f "$f" ] && { echo "Starting $f"; exec node "$f"; }
done
echo "No Node entrypoint found (no start script, package.json main, or dist/index.js)."; exit 1
"""

DOTNET_DOCKERFILE = r"""FROM mcr.microsoft.com/dotnet/sdk:__SDK_TAG__
WORKDIR /src
COPY . /src
RUN PROJ=$(ls *.sln 2>/dev/null | head -1); if [ -z "$PROJ" ]; then PROJ=$(find . -name '*.csproj' | head -1); fi; echo "Publishing $PROJ"; dotnet publish "$PROJ" -c Release --no-self-contained -p:PublishSingleFile=false -p:PublishAot=false -p:PublishReadyToRun=false -p:PublishTrimmed=false -o /out
CMD ["sh","/src/uc-entry.dotnet.sh"]
"""

DOTNET_ENTRY = r"""#!/bin/sh
set -e
cd /out
# framework-dependent publish: <name>.runtimeconfig.json + <name>.dll (arch-portable)
RC=$(ls *.runtimeconfig.json 2>/dev/null | head -1 || true)
if [ -n "$RC" ]; then
  NAME=$(basename "$RC" .runtimeconfig.json)
  if [ -f "$NAME.dll" ]; then echo "Starting: dotnet $NAME.dll"; exec dotnet "$NAME.dll"; fi
  if [ -x "./$NAME" ]; then echo "Starting: ./$NAME"; exec "./$NAME"; fi
fi
# self-contained / single-file / native: run the app's native executable
for f in *; do
  [ -f "$f" ] && [ -x "$f" ] || continue
  case "$f" in
    createdump|apphost|*.dll|*.json|*.pdb|*.so|*.a|*.sh|*.map|web.config) continue ;;
  esac
  echo "Starting: ./$f"; exec "./$f"
done
echo "No runnable .NET entry found in /out. Contents:"; ls -la
exit 1
"""

RUST_DOCKERFILE = r"""# Keep the builder and runtime on the same Debian release.
# The floating rust:slim tag currently tracks Debian Trixie; binaries built
# there can require a newer glibc than the Bookworm runtime provides.
FROM rust:slim-bookworm AS build
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates pkg-config libssl-dev clang cmake protobuf-compiler && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY . /app
RUN cargo build --release && mkdir -p /out && \
    BIN_NAME=$(sed -n 's/^default-run[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' Cargo.toml | head -1) && \
    if [ -n "$BIN_NAME" ] && [ -x "target/release/$BIN_NAME" ]; then BIN="target/release/$BIN_NAME"; else BIN=$(find target/release -maxdepth 1 -type f -executable ! -name '*.d' | head -1); fi && \
    test -n "$BIN" && cp "$BIN" /out/driver

FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates libgcc-s1 && rm -rf /var/lib/apt/lists/*
COPY --from=build /out/driver /usr/local/bin/driver
CMD ["/usr/local/bin/driver"]
"""

GO_DOCKERFILE = r"""FROM golang:alpine AS build
RUN apk add --no-cache git
WORKDIR /src
COPY . /src
RUN go build -o /out/driver . || go build -o /out/driver ./... || sh -c 'D=$(dirname $(grep -rl "func main" --include=*.go . | head -1)); go build -o /out/driver "./$D"'
FROM alpine
RUN apk add --no-cache ca-certificates
COPY --from=build /out/driver /usr/local/bin/driver
CMD ["/usr/local/bin/driver"]
"""


def _dotnet_sdk_tag(app_dir: Path) -> str:
    """Pick a .NET SDK image tag that can build this project.

    Reads the target framework(s) from every .csproj and any global.json SDK pin,
    then uses the highest version — an SDK can always build older frameworks, so
    matching the newest requirement is both necessary and sufficient. Defaults to
    a recent LTS when nothing is found.
    """
    versions: list[tuple[int, int]] = []

    gj = app_dir / "global.json"
    if gj.exists():
        try:
            v = (json.loads(gj.read_text()).get("sdk", {}) or {}).get("version", "") or ""
            m = re.match(r"(\d+)\.(\d+)", v)
            if m:
                versions.append((int(m.group(1)), int(m.group(2))))
        except Exception:  # noqa: BLE001
            pass

    for cs in app_dir.glob("**/*.csproj"):
        try:
            text = cs.read_text(errors="ignore")
        except Exception:  # noqa: BLE001
            continue
        # matches <TargetFramework>net10.0</TargetFramework> and TargetFrameworks lists
        for maj, minr in re.findall(r"net(\d+)\.(\d+)", text):
            versions.append((int(maj), int(minr)))

    if not versions:
        return "8.0"
    maj, minr = max(versions)
    return f"{maj}.{minr}"


def detect_stack(app_dir: Path) -> str:
    """Identify the integration's language/runtime from repo files."""
    def exists(*names: str) -> bool:
        return any((app_dir / n).exists() for n in names)

    def glob(pattern: str) -> bool:
        return next(iter(app_dir.glob(pattern)), None) is not None

    if glob("*.sln") or glob("*.csproj") or glob("**/*.csproj"):
        return "dotnet"
    if exists("Cargo.toml"):
        return "rust"
    if exists("go.mod"):
        return "go"
    if exists("package.json"):
        return "node"
    if exists("requirements.txt", "pyproject.toml", "setup.py") or glob("**/*.py"):
        return "python"
    return "unknown"


def clone_or_update(repo: str, app_dir: Path, log, ref: str | None = None) -> None:
    pinned = bool(ref and ref != "latest")
    if pinned:
        shutil.rmtree(app_dir, ignore_errors=True)
        log(f"Cloning {repo} at {ref} ...")
        app_dir.parent.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(
            ["git", "clone", "--recurse-submodules", "--depth", "1", "--branch", str(ref), repo, str(app_dir)]
        )
        if result.returncode != 0:
            # The ref may be a commit rather than a tag/branch.
            shutil.rmtree(app_dir, ignore_errors=True)
            subprocess.run(
                ["git", "clone", "--recurse-submodules", "--depth", "1", repo, str(app_dir)], check=True
            )
            subprocess.run(
                ["git", "-C", str(app_dir), "fetch", "--depth", "1", "origin", str(ref)], check=False
            )
            subprocess.run(["git", "-C", str(app_dir), "checkout", str(ref)], check=True)
    elif (app_dir / ".git").exists():
        current = subprocess.run(
            ["git", "-C", str(app_dir), "config", "--get", "remote.origin.url"],
            capture_output=True, text=True, check=False,
        ).stdout.strip()
        comparable = lambda value: re.sub(r"\.git$", "", str(value).rstrip("/"))
        if current and comparable(current) != comparable(repo):
            log(f"Stored source points to {current}; recloning {repo} ...")
            shutil.rmtree(app_dir, ignore_errors=True)
            app_dir.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                ["git", "clone", "--recurse-submodules", "--depth", "1", repo, str(app_dir)], check=True
            )
        else:
            log(f"Updating source in {app_dir.name} ...")
            subprocess.run(["git", "-C", str(app_dir), "pull", "--ff-only"], check=True)
    else:
        log(f"Cloning {repo} ...")
        app_dir.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "clone", "--recurse-submodules", "--depth", "1", repo, str(app_dir)], check=True
        )

    # Several first-party integrations depend on git submodules or git-pinned
    # packages. Keep them initialized after both clone and update operations.
    subprocess.run(
        ["git", "-C", str(app_dir), "submodule", "update", "--init", "--recursive"], check=False
    )


# ---------------------------------------------------------------------------
# Background jobs
# ---------------------------------------------------------------------------


class Job:
    def __init__(self, kind: str, integration_id: str):
        self.id = uuid.uuid4().hex[:12]
        self.kind = kind
        self.integration_id = integration_id
        self.status = "running"  # running | success | error
        self.lines: list[str] = []
        self.progress = 0
        self.phase = "Queued"
        self.port = None
        self.created = time.time()
        self.updated = time.time()
        self._lock = threading.Lock()

    def stage(self, percent: int, phase: str) -> None:
        with self._lock:
            self.progress = max(self.progress, percent)
            self.phase = phase
            self.updated = time.time()

    def log(self, line: str) -> None:
        with self._lock:
            self.lines.append(line.rstrip("\n"))
            self.lines = self.lines[-500:]
            self.updated = time.time()

    def finish(self, status: str, line: str | None = None) -> None:
        if line:
            self.log(line)
        with self._lock:
            self.status = status
            self.phase = "Completed" if status == "success" else "Failed"
            if status == "success":
                self.progress = 100
            self.updated = time.time()

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "id": self.id,
                "kind": self.kind,
                "integration_id": self.integration_id,
                "status": self.status,
                "lines": list(self.lines),
                "progress": self.progress,
                "phase": self.phase,
                "created": self.created,
                "updated": self.updated,
            }


JOBS: dict[str, Job] = {}
_jobs_lock = threading.Lock()


_allocation_lock = threading.RLock()


def serialize_allocation(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        with _allocation_lock:
            return fn(*args, **kwargs)
    return wrapped


def new_job(kind: str, integration_id: str, port: int | None = None) -> Job:
    job = Job(kind, integration_id)
    job.port = port
    with _jobs_lock:
        if kind != "migration" and _migration_lock.locked():
            raise HTTPException(409, "Remote migration in progress")
        if any(j.integration_id == integration_id and j.status == "running" for j in JOBS.values()):
            raise HTTPException(409, "An operation is already running for this instance")
        JOBS[job.id] = job
        # keep the map from growing unbounded
        if len(JOBS) > 100:
            oldest = sorted((j for j in JOBS.values() if j.status != "running"), key=lambda j: j.created)[:len(JOBS)-100]
            for j in oldest:
                JOBS.pop(j.id, None)
    return job


# ---- install / recreate work (runs in a worker thread) ---------------------


def _pull_image(image: str, job: Job) -> bool:
    import docker

    client = get_docker()
    job.log(f"Looking for image {image} ...")
    try:
        last = ""
        for chunk in client.api.pull(*image.rsplit(":", 1), stream=True, decode=True):
            status = chunk.get("status")
            if chunk.get("error"):
                raise RuntimeError(chunk["error"])
            if status and status != last:
                job.log(status)
                last = status
        job.log(f"Pulled {image}")
        return True
    except (docker.errors.APIError, docker.errors.NotFound, RuntimeError) as exc:
        job.log(f"No prebuilt image ({exc}). Will build from source.")
        return False


def _source_build_dir(repo_dir: Path, entry: dict[str, Any], job: Job) -> Path:
    """Resolve and validate the repository subdirectory used as build context."""
    profile = external_runtime_profile(entry)
    configured = str(profile.get("source_subdir") or "").strip().replace("\\", "/")
    if not configured or configured == ".":
        return repo_dir

    relative = Path(configured)
    if relative.is_absolute() or ".." in relative.parts:
        raise RuntimeError(f"Invalid integration source_subdir: {configured}")

    repo_root = repo_dir.resolve()
    source_dir = (repo_dir / relative).resolve()
    try:
        source_dir.relative_to(repo_root)
    except ValueError as exc:
        raise RuntimeError(f"Integration source_subdir escapes the repository: {configured}") from exc

    if not source_dir.is_dir():
        raise RuntimeError(f"Configured integration source directory does not exist: {configured}")

    job.log(f"Using integration source directory: {configured}")
    return source_dir


def _find_repo_dockerfile(app_dir: Path, entry: dict[str, Any] | None = None) -> str | None:
    """Return a usable repo-relative Dockerfile path, if the project ships one."""
    profile = external_runtime_profile(entry)
    if profile.get("skip_repo_dockerfile"):
        return None
    explicit = profile.get("dockerfile")
    if explicit:
        candidate = str(explicit).strip().replace("\\", "/")
        relative = Path(candidate)
        if relative.is_absolute() or ".." in relative.parts:
            raise RuntimeError(f"Invalid Dockerfile path: {candidate}")
        if not (app_dir / relative).is_file():
            raise RuntimeError(f"Configured Dockerfile does not exist: {candidate}")
        return relative.as_posix()
    for candidate in ("Dockerfile", "docker/Dockerfile", "Dockerfile.prod"):
        if (app_dir / candidate).exists():
            return candidate
    return None


def _docker_build(client, app_dir: Path, dockerfile: str, tag: str, job: Job) -> None:
    for chunk in client.api.build(
        path=str(app_dir), dockerfile=dockerfile, tag=tag, rm=True, pull=True, decode=True,
        network_mode="host",
    ):
        if "stream" in chunk:
            text = chunk["stream"].strip()
            if text:
                job.log(text)
        elif "error" in chunk:
            raise RuntimeError(chunk["error"])


def _nixpacks_available() -> bool:
    return shutil.which("nixpacks") is not None


def _build_with_nixpacks(app_dir: Path, tag: str, job: Job) -> None:
    """Universal source build. Nixpacks auto-detects the language (Node, Python,
    Go, Rust, .NET, Java, PHP, Ruby, Deno, ...) and produces a runnable image."""
    proc = subprocess.Popen(
        ["nixpacks", "build", str(app_dir), "--name", tag],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    assert proc.stdout is not None
    for line in proc.stdout:
        line = line.rstrip()
        if line:
            job.log(line)
    if proc.wait() != 0:
        raise RuntimeError(f"nixpacks exited with code {proc.returncode}")


def _prepare_stack_build(app_dir: Path, stack: str, job: Job,
                         entry: dict[str, Any] | None = None) -> tuple[str | None, str | None]:
    """Write a tuned Dockerfile for a known stack."""
    profile = external_runtime_profile(entry)
    if stack == "python":
        python_image = str(profile.get("python_image") or "python:3.12-slim")
        (app_dir / "Dockerfile.external").write_text(
            GENERIC_DOCKERFILE.replace("__PYTHON_IMAGE__", python_image)
        )
        (app_dir / "docker-entry.external.sh").write_text(GENERIC_ENTRY)
        preferred_entrypoint = profile.get("python_entrypoint")
        entrypoint = detect_entrypoint(
            app_dir, str(preferred_entrypoint) if preferred_entrypoint else None
        )
        if preferred_entrypoint:
            job.log(f"Using configured Python entrypoint: {entrypoint}")
        else:
            job.log(f"Detected Python entrypoint: {entrypoint or '(auto at runtime)'}")
        job.log(f"Using Python runtime image {python_image}")
        return "Dockerfile.external", entrypoint
    if stack == "node":
        (app_dir / "Dockerfile.external").write_text(NODE_DOCKERFILE)
        (app_dir / "uc-entry.node.sh").write_text(NODE_ENTRY)
        return "Dockerfile.external", None
    if stack == "dotnet":
        sdk = _dotnet_sdk_tag(app_dir)
        job.log(f"Using .NET SDK image mcr.microsoft.com/dotnet/sdk:{sdk}")
        (app_dir / "Dockerfile.external").write_text(DOTNET_DOCKERFILE.replace("__SDK_TAG__", sdk))
        (app_dir / "uc-entry.dotnet.sh").write_text(DOTNET_ENTRY)
        return "Dockerfile.external", None
    if stack == "rust":
        (app_dir / "Dockerfile.external").write_text(RUST_DOCKERFILE)
        return "Dockerfile.external", None
    if stack == "go":
        (app_dir / "Dockerfile.external").write_text(GO_DOCKERFILE)
        return "Dockerfile.external", None
    return None, None


def _patch_driver_metadata(app_dir: Path, driver_id: str, name: str,
                           job: Job) -> list[tuple[Path, bytes]]:
    """Patch embedded/runtime driver metadata for an external official build."""
    candidates: list[Path] = []
    for path in (app_dir / "driver.json", app_dir / "resources" / "driver.json"):
        if path.exists():
            candidates.append(path)
    for path in app_dir.glob("**/driver.json"):
        if ".git" not in path.parts and path not in candidates:
            candidates.append(path)

    backups: list[tuple[Path, bytes]] = []
    for path in candidates:
        try:
            original = path.read_bytes()
            data = json.loads(original.decode("utf-8"))
            if not isinstance(data, dict) or "driver_id" not in data:
                continue
            data["driver_id"] = driver_id
            current_name = data.get("name")
            if isinstance(current_name, dict):
                current_name["en"] = name
            elif isinstance(current_name, str):
                data["name"] = name
            backups.append((path, original))
            path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
            job.log(f"Prepared {path.relative_to(app_dir)} with external driver id '{driver_id}'")
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            job.log(f"Could not patch {path.relative_to(app_dir)}: {exc}")
    if not backups:
        raise RuntimeError(
            "No patchable driver.json metadata file was found. The official integration "
            "cannot be assigned a safe external driver id."
        )
    return backups


def _restore_driver_metadata(backups: list[tuple[Path, bytes]]) -> None:
    for path, original in backups:
        try:
            path.write_bytes(original)
        except OSError:
            pass


def _driver_metadata(source_dir: Path) -> tuple[dict[str, Any], Path] | None:
    candidates = [source_dir / "driver.json", source_dir / "resources" / "driver.json"]
    candidates.extend(sorted(
        (p for p in source_dir.glob("**/driver.json") if ".git" not in p.parts),
        key=lambda p: (len(p.relative_to(source_dir).parts), str(p)),
    ))
    seen: set[Path] = set()
    for path in candidates:
        if path in seen or not path.is_file():
            continue
        seen.add(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        if isinstance(data, dict) and data.get("driver_id"):
            return data, path
    return None


def _enrich_custom_entry(entry: dict[str, Any], source_dir: Path, job: Job) -> None:
    if not entry.get("custom"):
        return
    found = _driver_metadata(source_dir)
    if not found:
        job.log("No driver.json metadata found; using the repository-derived name and driver ID")
        return
    metadata, path = found
    rel = path.relative_to(source_dir)
    if not entry.get("custom_driver_id_explicit") and metadata.get("driver_id"):
        entry["driver_id"] = str(metadata["driver_id"])
        job.log(f"Detected driver ID '{entry['driver_id']}' from {rel}")
    if not entry.get("custom_name_explicit"):
        name = metadata.get("name")
        if isinstance(name, dict):
            name = name.get("en") or next((v for v in name.values() if v), None)
        if isinstance(name, str) and name.strip():
            entry["name"] = name.strip()
            job.log(f"Detected integration name '{entry['name']}' from {rel}")
    if not entry.get("description"):
        description = metadata.get("description")
        if isinstance(description, dict):
            description = description.get("en") or next((v for v in description.values() if v), None)
        if isinstance(description, str) and description.strip():
            entry["description"] = description.strip()


def _build_image(entry: dict[str, Any], job: Job, version: str = "latest",
                 image_scope: str | None = None, external_driver_id: str | None = None,
                 external_name: str | None = None) -> tuple[str, str | None, str]:
    """Clone and build an integration from source."""
    integration_id = entry["id"]
    repo = entry["repository"]
    app_dir = APPS_DIR / integration_id
    clone_or_update(repo, app_dir, job.log, ref=version)

    safe = re.sub(r"[^a-z0-9_.-]", "-", (version or "latest").lower())
    image_name = re.sub(r"[^a-z0-9_.-]", "-", (image_scope or integration_id).lower())
    tag = f"uc-local/{image_name}:{safe}"
    client = get_docker()
    source_dir = _source_build_dir(app_dir, entry, job)
    _enrich_custom_entry(entry, source_dir, job)
    backups: list[tuple[Path, bytes]] = []
    if external_driver_id:
        backups = _patch_driver_metadata(
            source_dir, external_driver_id, external_name or entry.get("name", integration_id), job
        )

    try:
        repo_dockerfile = _find_repo_dockerfile(source_dir, entry)
        if repo_dockerfile:
            job.log(f"Using the project's own {repo_dockerfile}. Building {tag} ...")
            _docker_build(client, source_dir, repo_dockerfile, tag, job)
            job.log(f"Built {tag}")
            return tag, None, "dockerfile"

        stack = detect_stack(source_dir)
        dockerfile, entrypoint = _prepare_stack_build(source_dir, stack, job, entry)
        if dockerfile is not None:
            job.log(f"Detected a {stack} project. Building {tag} ...")
            try:
                _docker_build(client, source_dir, dockerfile, tag, job)
                job.log(f"Built {tag}")
                return tag, entrypoint, stack
            except Exception as exc:  # noqa: BLE001
                job.log(f"{stack} build failed: {exc}")
                if not _nixpacks_available():
                    raise
                job.log("Retrying with Nixpacks ...")

        if _nixpacks_available():
            job.log("Building automatically with Nixpacks ...")
            _build_with_nixpacks(source_dir, tag, job)
            job.log(f"Built {tag} with Nixpacks")
            return tag, None, "nixpacks"

        raise RuntimeError(
            "Couldn't build this integration from source. No usable Dockerfile was found and "
            f"the language ({stack}) has no built-in recipe. Install Nixpacks on the host "
            "for automatic builds of additional languages, or add a standalone Dockerfile."
        )
    finally:
        _restore_driver_metadata(backups)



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


def _prepare_writable_directory(image: str, cfg: Path, job: Job, label: str = "config") -> None:
    """Make a bind-mounted config directory writable by the runtime process.

    Images that declare a non-root Docker USER can be prepared using that exact
    UID/GID. Some images declare no user (or explicitly use root) and then drop
    privileges from their entrypoint. Docker metadata cannot reveal the final
    UID in that case, so the config tree must be writable by the entrypoint-
    managed user.
    """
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
                if entrypoint_managed_user:
                    os.chmod(path, 0o777, follow_symlinks=False)
                else:
                    os.chown(path, uid, gid, follow_symlinks=False)
                    os.chmod(path, 0o750, follow_symlinks=False)

            for name in files:
                path = root_path / name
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


def _prepare_config_directory(image: str, cfg: Path, job: Job) -> None:
    _prepare_writable_directory(image, cfg, job, "config")


def _runtime_volumes(entry: dict[str, Any], instance_id: str, image: str,
                     job: Job) -> dict[str, dict[str, str]]:
    volumes: dict[str, dict[str, str]] = {}
    mounts = external_runtime_profile(entry).get("persistent_mounts") or []
    if not isinstance(mounts, list):
        return volumes
    for mount in mounts:
        if not isinstance(mount, dict):
            continue
        name = re.sub(r"[^a-zA-Z0-9_.-]", "-", str(mount.get("name") or "data"))
        target = str(mount.get("target") or "").strip()
        if not target.startswith("/"):
            continue
        host_path = RUNTIME_DATA_DIR / instance_id / name
        _prepare_writable_directory(image, host_path, job, name)
        volumes[str(host_path)] = {"bind": target, "mode": str(mount.get("mode") or "rw")}
    return volumes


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
    container, job: Job, port: int, timeout: float = 18.0, stable_for: float = 3.0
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
            if now - stable_since >= stable_for and _tcp_port_accepting(port):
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
    if oom_killed:
        details.append("oom_killed=true")
    if state_error:
        details.append(f"docker_error={state_error}")
    if last_status == "running":
        reason = "container did not become ready"
    else:
        reason = "container did not remain running"
    raise RuntimeError(f"{reason} ({', '.join(details)})")


def _run_container(
    entry: dict[str, Any], instance_id: str, ordinal: int, image: str, source: str,
    port: int, extra_env: dict[str, str], entrypoint: str | None, job: Job,
    version: str = "latest", stack: str | None = None, platform: str | None = None,
    snapshot_previous: bool = True,
):
    integration_id = entry["id"]
    cfg = CONFIG_DIR / instance_id
    job.stage(65, "Preparing runtime")
    previous_record = load_state()["integrations"].get(instance_id, {})

    env = base_environment(port, entrypoint, entry)
    env.update({str(k): str(v) for k, v in (extra_env or {}).items()})

    base_driver = entry_base_driver_id(entry)
    driver_id = instance_driver_id(base_driver, ordinal)
    name = entry.get("name", integration_id)
    label = previous_record.get("label") or instance_label(name, ordinal)

    volumes = {str(cfg): {"bind": "/config", "mode": "rw"}}

    run_kwargs: dict[str, Any] = {}
    if platform:
        run_kwargs["platform"] = platform
    if previous_record.get("cpu_limit"):
        run_kwargs["nano_cpus"] = int(previous_record["cpu_limit"] * 1_000_000_000)
    if previous_record.get("memory_limit_mb"):
        run_kwargs["mem_limit"] = int(previous_record["memory_limit_mb"]) * 1024 * 1024
    command = external_runtime_profile(entry).get("command")
    if command:
        run_kwargs["command"] = command

    existing = _container_for(instance_id)
    was_running = False
    renamed = False
    container = None
    previous_snapshot = None
    try:
        if existing is not None:
            existing.reload()
            was_running = existing.status in ("running", "restarting", "paused")
            job.log("Stopping previous container before replacement ...")
            if existing.status == "paused":
                existing.unpause()
            if was_running:
                existing.stop(timeout=15)
            existing.reload()
            if existing.status in ("running", "restarting", "paused"):
                raise RuntimeError("Previous container did not stop; refusing replacement")
            if snapshot_previous and previous_record:
                job.stage(70, "Saving rollback snapshot")
                previous_snapshot = _snapshot_create(instance_id, existing, job)
            existing.rename(f"{instance_id}-rollback-{job.id}")
            renamed = True
        _prepare_config_directory(image, cfg, job)
        volumes.update(_runtime_volumes(entry, instance_id, image, job))
        job.stage(75, "Waiting for port release")
        _wait_for_port_release(port, job)
        job.stage(80, "Starting container")
        job.log(f"Starting container '{instance_id}' on port {port} ...")
        container = get_docker().containers.run(
            image,
            name=instance_id,
            detach=True,
            network_mode="host",
            restart_policy={"Name": "on-failure", "MaximumRetryCount": 5},
            environment=env,
            volumes=volumes,
            labels={
                LABEL_MANAGED: "managed",
                LABEL_ID: integration_id,
                LABEL_INSTANCE: instance_id,
                LABEL_ORDINAL: str(ordinal),
                LABEL_NAME: name,
                LABEL_SOURCE: source,
                LABEL_PORT: str(port),
            },
            **run_kwargs,
        )
        job.stage(90, "Verifying startup")
        _verify_container_started(container, job, port)
    
    except Exception:
        if existing is not None:
            if renamed:
                try:
                    failed = container or _container_for(instance_id)
                    if failed is not None:
                        failed.remove(force=True)
                    existing.rename(instance_id)
                except Exception as rollback_exc:
                    job.log(f"ERROR: could not restore previous container name: {rollback_exc}")
                    raise
            if previous_snapshot is not None:
                try:
                    _snapshot_restore_data(instance_id, previous_snapshot)
                except Exception as rollback_exc:
                    job.log(f"ERROR: could not restore previous configuration: {rollback_exc}")
                    raise
            if was_running:
                try:
                    existing.start()
                    job.log("Previous container restarted after failed replacement")
                except Exception as rollback_exc:
                    job.log(f"ERROR: could not restart previous container: {rollback_exc}")
        raise
    if existing is not None:
        try:
            existing.remove()
        except Exception as exc:
            job.log(f"WARNING: failed to remove stopped rollback container: {exc}")

    prev = load_state()["integrations"].get(instance_id, {})
    record_integration({
        **{k: prev[k] for k in ("group", "tags", "web_ui_port", "web_ui_https", "cpu_limit", "memory_limit_mb", "ignored_versions", "inherit_update_policy") if k in prev},
        "instance_id": instance_id,
        "id": instance_id,
        "integration_id": integration_id,
        "instance": ordinal,
        "name": name,
        "label": label,
        "driver_id": driver_id,
        "base_driver_id": base_driver,
        "repository": entry.get("repository", ""),
        "custom": bool(entry.get("custom")),
        "external_runtime": entry.get("external_runtime") if isinstance(entry.get("external_runtime"), dict) else {},
        "entry_snapshot": entry_snapshot(entry),
        "image": image,
        "source": source,
        "port": port,
        "env": extra_env or {},
        "entrypoint": entrypoint or "",
        "version": version or "latest",
        "stack": stack if stack is not None else prev.get("stack"),
        "official": bool(entry.get("official") or external_runtime_profile(entry).get("patch_driver_metadata")),
        "auto_update": prev.get("auto_update", False),
        "update_policy": prev.get("update_policy"),
        "installed_at": prev.get("installed_at") or datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    })
    record_event("install", instance_id, f"{label} started on port {port} ({source})")
    if prev:
        job.stage(95, "Refreshing Remote registrations")
        refresh_remote_registrations(prev, load_state()["integrations"][instance_id], entry, job)
    if previous_snapshot is not None:
        _snapshot_prune(instance_id)
    job.log("Done.")


def do_install(entry: dict[str, Any], instance_id: str, ordinal: int, port: int,
               extra_env: dict[str, str], job: Job, version: str = "latest",
               reuse: bool = False):
    try:
        if _install_lock.locked():
            job.log("Another install is in progress — queued, waiting ...")
        with _install_lock:
            job.stage(10, "Resolving version")
            version = version or "latest"
            if version == "latest":
                releases = [v for v in repo_versions(entry.get("repository") or "") if not v.get("prerelease")]
                if releases:
                    version = max(releases, key=lambda v: _vkey(v["tag"]))["tag"]
            profile = external_runtime_profile(entry)
            patch_metadata = bool(profile.get("patch_driver_metadata"))
            base_driver = entry_base_driver_id(entry)
            driver_id = instance_driver_id(base_driver, ordinal)
            label = instance_label(entry.get("name", entry["id"]), ordinal)

            # Metadata-patched official images are instance-specific because each
            # external driver id must remain unique on the Remote.
            if reuse and not patch_metadata:
                sib = next((r for iid, r in load_state()["integrations"].items()
                            if iid != instance_id
                            and r.get("integration_id") == entry["id"]
                            and r.get("version", "latest") == version
                            and r.get("image")), None)
                if sib:
                    job.log(f"Reusing image {sib['image']} from {sib.get('label', sib['id'])} "
                            f"({sib.get('source')})")
                    _run_container(entry, instance_id, ordinal, sib["image"], sib.get("source", "image"),
                                   port, extra_env, sib.get("entrypoint") or None, job, version,
                                   sib.get("stack"))
                    job.finish("success")
                    return

            job.stage(25, "Pulling image or building source")
            image = image_candidate_for_entry(entry, version)
            source = "image"
            entrypoint = None
            stack = None
            if not image or not _pull_image(image, job):
                if not image:
                    job.log("No standalone prebuilt image is configured; building from source")
                image, entrypoint, stack = _build_image(
                    entry, job, version,
                    image_scope=instance_id if patch_metadata else None,
                    external_driver_id=driver_id if patch_metadata else None,
                    external_name=label if patch_metadata else None,
                )
                source = "official-build" if patch_metadata else "build"
            # Custom source builds can discover name/driver_id from driver.json.
            # Resolve these values again after cloning/build preparation.
            base_driver = entry_base_driver_id(entry)
            driver_id = instance_driver_id(base_driver, ordinal)
            label = instance_label(entry.get("name", entry["id"]), ordinal)
            _run_container(entry, instance_id, ordinal, image, source, port,
                           extra_env, entrypoint, job, version, stack)
        job.finish("success")
    except Exception as exc:  # noqa: BLE001
        record_event("error", instance_id, f"install failed: {exc}")
        job.finish("error", f"ERROR: {exc}")


def do_reconfigure(rec: dict[str, Any], port: int, extra_env: dict[str, str], job: Job):
    """Re-run an existing instance with new port/env, reusing its resolved image."""
    try:
        job.stage(20, "Reconfiguring runtime")
        integration_id = rec.get("integration_id", rec["id"])
        entry = runtime_entry_for_record(rec)
        image = rec.get("image") or image_from_repo(rec.get("repository", ""))
        source = rec.get("source", "ghcr")
        entrypoint = rec.get("entrypoint") or None
        version = rec.get("version", "latest")
        _run_container(entry, rec["instance_id"], rec.get("instance", 1), image, source,
                       port, extra_env, entrypoint, job, version, rec.get("stack"))
        job.finish("success")
    except Exception as exc:  # noqa: BLE001
        job.finish("error", f"ERROR: {exc}")


def do_rebuild(rec: dict[str, Any], job: Job, version: str | None = None):
    """Force a fresh pull/build of an existing instance."""
    integration_id = rec.get("integration_id", rec["id"])
    entry = runtime_entry_for_record(rec)
    if not entry.get("repository"):
        job.finish("error", "ERROR: no source repository is stored for this integration")
        return
    do_install(entry, rec["instance_id"], rec.get("instance", 1), int(rec["port"]),
               rec.get("env", {}), job, version or rec.get("version", "latest"))


# ---- install from an Unfolded Circle release archive (.tar.gz) --------------

ARCHIVE_DOCKERFILE = """FROM debian:stable-slim
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates libicu-dev libssl3 && rm -rf /var/lib/apt/lists/* || true
WORKDIR /app
COPY . /app
RUN chmod +x /app/bin/driver 2>/dev/null || true
CMD ["/app/bin/driver"]
"""

_ELF_MACHINES = {0x3E: "x86_64", 0xB7: "aarch64", 0x28: "arm", 0x08: "mips"}
_ARCH_PLATFORM = {"x86_64": "linux/amd64", "aarch64": "linux/arm64", "arm": "linux/arm/v7"}


def _elf_arch(path: Path) -> str | None:
    try:
        with open(path, "rb") as f:
            head = f.read(20)
        if head[:4] != b"\x7fELF":
            return None
        return _ELF_MACHINES.get(int.from_bytes(head[18:20], "little"))
    except Exception:  # noqa: BLE001
        return None


def _host_platform() -> str:
    return _ARCH_PLATFORM.get(platform.machine().lower().replace("arm64", "aarch64"), "linux/amd64")


def _safe_extract(tar: tarfile.TarFile, dest: Path, only: str | None = None) -> None:
    dest = dest.resolve()
    for m in tar.getmembers():
        if only and m.name != only and not m.name.startswith(only.rstrip("/") + "/"):
            continue
        target = (dest / m.name).resolve()
        if not str(target).startswith(str(dest)):
            continue  # skip path traversal
        tar.extract(m, dest)


def do_install_archive(data: bytes, filename: str, job: Job):
    try:
        with _install_lock:
            job.stage(10, "Reading archive")
            job.log(f"Reading {filename} ({len(data)//1024} KB) ...")
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tar:
                dj_member = next((m for m in tar.getmembers() if m.name.rstrip("/").endswith("driver.json")), None)
                if dj_member is None:
                    raise RuntimeError("no driver.json in archive — not a UC integration release")
                dj = json.loads(tar.extractfile(dj_member).read().decode("utf-8"))

            driver_id = dj.get("driver_id") or "archive-driver"
            name = dj.get("name")
            if isinstance(name, dict):
                name = name.get("en") or next(iter(name.values()), driver_id)
            name = name or driver_id
            ver = dj.get("version", "latest")
            slug = re.sub(r"[^a-z0-9_.-]", "-", driver_id.lower())
            instance_id = f"archive-{slug}"
            app_dir = APPS_DIR / instance_id
            shutil.rmtree(app_dir, ignore_errors=True)
            app_dir.mkdir(parents=True)
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tar:
                _safe_extract(tar, app_dir)

            binpath = app_dir / "bin" / "driver"
            if not binpath.exists():
                binpath = next((p for p in app_dir.glob("**/driver") if p.is_file()), None)
            arch = _elf_arch(binpath) if binpath else None
            build_platform = _ARCH_PLATFORM.get(arch or "")
            host_pf = _host_platform()
            job.log(f"driver_id={driver_id} name={name} version={ver} binary_arch={arch} host={host_pf}")
            if build_platform and build_platform != host_pf:
                raise RuntimeError(
                    f"This release is built for {arch}, but this host is {host_pf}. "
                    "Release archives must run on a matching (native) architecture — under "
                    "QEMU emulation the integration's mDNS sockets fail (OSError 92, "
                    "'Protocol not available') and it crash-loops. Install this on an "
                    "ARM64 host, or use a source/GHCR install instead."
                )
            plat = None

            (app_dir / "Dockerfile.external").write_text(ARCHIVE_DOCKERFILE)
            tag = f"uc-local/{instance_id}:{re.sub(r'[^a-z0-9_.-]','-',str(ver).lower())}"
            job.stage(25, "Building archive image")
            job.log(f"Building {tag} ...")
            client = get_docker()
            build_kwargs = {"platform": plat} if plat else {}
            for chunk in client.api.build(path=str(app_dir), dockerfile="Dockerfile.external",
                                          tag=tag, rm=True, pull=True, decode=True,
                                          network_mode="host", **build_kwargs):
                if "stream" in chunk:
                    t = chunk["stream"].strip()
                    if t:
                        job.log(t)
                elif "error" in chunk:
                    raise RuntimeError(chunk["error"])

            entry = {"id": instance_id, "name": name, "repository": "", "driver_id": driver_id}
            with _allocation_lock:
                with _jobs_lock:
                    if any(j is not job and j.status == "running" and j.integration_id == instance_id for j in JOBS.values()):
                        raise HTTPException(409, "An operation is already running for this instance")
                port = resolve_port(None, instance_id)
                with _jobs_lock:
                    job.port = port
                    job.integration_id = instance_id
            job.stage(60, "Archive image built")
            _run_container(entry, instance_id, 1, tag, "archive", port, {}, None, job,
                           str(ver), "archive", platform=plat)
        job.finish("success")
    except Exception as exc:  # noqa: BLE001
        record_event("error", None, f"archive install failed: {exc}")
        job.finish("error", f"ERROR: {exc}")


# ---------------------------------------------------------------------------
# Self-update (pull this installer's own code from GitHub)
# ---------------------------------------------------------------------------


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(APP_DIR), *args], capture_output=True, text=True
    )


def _is_git_repo() -> bool:
    return (APP_DIR / ".git").exists()


def _owner_repo_from_url(url: str) -> str:
    r = re.sub(r"^https?://github\.com/", "", url.strip())
    return re.sub(r"\.git$", "", r)


def current_commit() -> dict[str, Any]:
    if not _is_git_repo():
        return {"sha": None, "short": None, "date": None, "subject": None, "ref": None, "ref_type": None}
    sha = _git("rev-parse", "HEAD")
    if sha.returncode != 0:
        return {"sha": None, "short": None, "date": None, "subject": None, "ref": None, "ref_type": None}
    full = sha.stdout.strip()
    meta = _git("log", "-1", "--format=%cI%n%s")
    date, subject = (meta.stdout.strip().split("\n", 1) + ["", ""])[:2]
    ref = None
    ref_type = None
    exact_tag = _git("describe", "--tags", "--exact-match", "HEAD")
    if exact_tag.returncode == 0 and exact_tag.stdout.strip():
        ref = exact_tag.stdout.strip()
        ref_type = "tag"
    else:
        settings = load_settings()
        saved_ref = (settings.get("installed_update_ref") or "").strip()
        saved_type = (settings.get("installed_update_type") or "").strip()
        if saved_ref:
            ref, ref_type = saved_ref, saved_type or "branch"
        else:
            branch = _git("symbolic-ref", "--short", "-q", "HEAD")
            if branch.returncode == 0 and branch.stdout.strip():
                ref, ref_type = branch.stdout.strip(), "branch"
    return {"sha": full, "short": full[:7], "date": date, "subject": subject, "ref": ref, "ref_type": ref_type}


def git_remote_refs(repo: str, *patterns: str) -> list[tuple[str, str]]:
    """Read refs via Git transport, independent of GitHub REST quotas."""
    proc = subprocess.run(["git", "ls-remote", "--refs", repo, *patterns],
                          capture_output=True, text=True, timeout=30,
                          env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    if proc.returncode:
        raise RuntimeError("Could not read repository refs using Git")
    refs = []
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and re.fullmatch(r"[a-f0-9]{40,64}", parts[0]):
            refs.append((parts[0], parts[1]))
    return refs


def latest_commit() -> dict[str, Any]:
    ref = "refs/heads/" + update_branch()
    rows = git_remote_refs(update_repo(), ref, "refs/tags/" + update_branch())
    sha = next((sha for sha, name in rows if name == ref), None)
    if sha is None:
        sha = next((sha for sha, name in rows if name == "refs/tags/" + update_branch()), None)
    if sha is None:
        raise RuntimeError("Configured update branch or tag does not exist")
    return {"sha": sha, "short": sha[:7], "date": None, "subject": "", "ref": update_branch()}

_self_update_cache: dict[tuple, tuple[float, Any, Exception | None]] = {}
_self_update_cache_lock = threading.Lock()


def self_update_cached(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        key = (fn.__name__, update_repo(), update_branch(), bool(load_settings().get("dev_builds")), bool(load_settings().get("github_token")), args)
        with _self_update_cache_lock:
            cached = _self_update_cache.get(key)
            if cached and time.monotonic() - cached[0] < 120:
                if cached[2]:
                    raise cached[2]
                return cached[1]
        try:
            result = fn(*args, **kwargs)
        except Exception as exc:
            with _self_update_cache_lock:
                _self_update_cache[key] = (time.monotonic(), None, exc)
            raise
        with _self_update_cache_lock:
            _self_update_cache[key] = (time.monotonic(), result, None)
        return result
    return wrapped


@self_update_cached
def latest_release() -> dict[str, Any] | None:
    owner_repo = _owner_repo_from_url(update_repo())
    resp = httpx.get(
        f"https://api.github.com/repos/{owner_repo}/releases/latest",
        headers=github_headers(),
        timeout=15.0, follow_redirects=False,
    )
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    j = resp.json()
    tag = j.get("tag_name")
    if not tag:
        return None
    return {"tag": tag, "name": j.get("name") or tag, "published_at": j.get("published_at"), "prerelease": bool(j.get("prerelease"))}


def _target_type(target: str) -> tuple[str, str]:
    if target.startswith("commit:"):
        _, branch, sha = target.split(":", 2)
        return "commit", f"{branch}@{sha[:7]}"
    if re.match(r"^v?\d+\.\d+\.\d+", target):
        return "tag", target
    return "branch", target


def _can_restart_service() -> bool:
    # systemd sets INVOCATION_ID for units it starts; systemd-run lets us restart
    # ourselves from a separate cgroup that survives the restart.
    return bool(os.environ.get("INVOCATION_ID")) and shutil.which("systemd-run") is not None


def _run_git_logged(job: Job, *args: str) -> None:
    job.log("$ git " + " ".join(args))
    r = _git(*args)
    for line in ((r.stdout or "") + (r.stderr or "")).splitlines():
        if line.strip():
            job.log(line)
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed ({r.returncode})")


def do_update(job: Job, ref: str | None = None) -> None:
    requested = (ref or update_branch()).strip() or update_branch()
    fetch_target = requested
    branch_for_commit = None
    if requested.startswith("commit:"):
        _, branch_for_commit, fetch_target = requested.split(":", 2)
    try:
        job.log(f"Repository: {update_repo()}  (build: {requested})")
        job.log(f"Install directory: {APP_DIR}")

        if not _is_git_repo():
            job.log("Not a git checkout yet — attaching the repository in place ...")
            _run_git_logged(job, "init", "-q")
            if _git("remote", "add", "origin", update_repo()).returncode != 0:
                _run_git_logged(job, "remote", "set-url", "origin", update_repo())

        _run_git_logged(job, "fetch", "--depth", "1", update_repo(), fetch_target)
        _run_git_logged(job, "reset", "--hard", "FETCH_HEAD")

        ref_type, stored_ref = _target_type(requested)
        if ref_type == "commit" and branch_for_commit:
            stored_ref = f"{branch_for_commit}@{fetch_target[:7]}"
        save_settings({"installed_update_ref": stored_ref, "installed_update_type": ref_type})
        with _self_update_cache_lock:
            _self_update_cache.clear()

        cur = current_commit()
        job.log(f"Now at {cur['short']} — {cur['subject']}")

        req = APP_DIR / "requirements.txt"
        if req.exists():
            job.log("Refreshing Python dependencies ...")
            p = subprocess.run(
                [sys.executable, "-m", "pip", "install", "-r", str(req)],
                capture_output=True, text=True,
            )
            for line in (p.stdout + p.stderr).splitlines():
                if line.strip():
                    job.log(line)
            if p.returncode != 0:
                raise RuntimeError("pip install failed")

        if _can_restart_service():
            job.finish("success", f"Update complete — restarting {service_unit_val()} now.")
            time.sleep(2)  # let the UI fetch the final log before we go down
            subprocess.Popen(
                ["systemd-run", "--no-block", "--collect",
                 "systemctl", "restart", service_unit_val()],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        else:
            job.finish(
                "success",
                f"Update complete. Restart to apply: systemctl restart {service_unit_val()} "
                "(or restart the process).",
            )
    except Exception as exc:  # noqa: BLE001
        job.finish("error", f"ERROR: {exc}")


class InstallBody(BaseModel):
    port: int | None = None
    env: dict[str, str] = {}
    version: str | None = None


class CustomRepositoryInstallBody(BaseModel):
    repository: str
    ref: str | None = "latest"
    name: str | None = None
    integration_id: str | None = None
    driver_id: str | None = None
    source_subdir: str | None = None
    dockerfile: str | None = None
    python_entrypoint: str | None = None
    ws_path: str | None = None
    port: int | None = None
    env: dict[str, str] = {}


class ConfigBody(BaseModel):
    port: int | None = None
    env: dict[str, str] = {}


class RebuildBody(BaseModel):
    version: str | None = None


class RemoteBody(BaseModel):
    name: str
    address: str                      # host, host:port, or full http(s):// url
    username: str | None = "web-configurator"
    pin: str | None = None
    api_key: str | None = None
    verify_tls: bool = False
    advertise_ip: str | None = None


class RegisterBody(BaseModel):
    integration_id: str
    advertise_ip: str | None = None


class ActiveRemoteBody(BaseModel):
    id: str | None = None


class UpdatePolicyBody(BaseModel):
    mode: str = "off"  # off | notify | stable | prerelease | scheduled
    delay_days: int = 0
    maintenance_window: str = ""


class SettingsImportBody(BaseModel):
    payload: dict[str, Any]



# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


def require_token(authorization: str | None = Header(default=None),
                  token: str | None = Query(default=None)) -> None:
    tok = token_val()
    if not tok:
        return
    supplied = None
    if authorization and authorization.lower().startswith("bearer "):
        supplied = authorization[7:].strip()
    supplied = supplied or token
    if supplied != tok:
        raise HTTPException(status_code=401, detail="Invalid or missing token")


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------

app = FastAPI(title="UC External Integration Installer", version=APP_VERSION)


@app.get("/api/health")
def health() -> dict[str, Any]:
    reg_ok, version, count = True, None, 0
    try:
        data = fetch_registry()
        version = data.get("version")
        count = len(data.get("integrations", []))
    except Exception:
        reg_ok = False
    return {
        "docker": docker_available(),
        "registry_ok": reg_ok,
        "registry_version": version,
        "integration_count": count,
        "token_required": bool(token_val()),
        "port_start": get_port_start(),
        "data_dir": str(DATA_DIR),
        "build": current_commit().get("short"),
        "registry_commit": registry_commit(),
        "nixpacks": _nixpacks_available(),
        "host_arch": platform.machine(),
        "bind_host": os.environ.get("UC_INSTALLER_HOST", "0.0.0.0"),
        "bind_port": int(os.environ.get("UC_INSTALLER_PORT", "8900")),
        "data_dir": str(DATA_DIR),
        "setup_complete": load_settings()["setup_complete"],
        "archive_supported": platform.machine().lower() in ("aarch64", "arm64"),
    }


@app.get("/api/update/status", dependencies=[Depends(require_token)])
def api_update_status() -> dict[str, Any]:
    cur = current_commit()
    settings = load_settings()
    dev = bool(settings.get("dev_builds", False))
    info: dict[str, Any] = {
        "repo": update_repo(), "branch": update_branch(), "service": service_unit_val(),
        "is_git": _is_git_repo(), "service_restartable": _can_restart_service(),
        "current": cur, "dev_builds": dev, "latest": None, "latest_release": None,
        "update_available": False, "error": None, "warning": None,
    }
    # Development checks do not depend on the releases endpoint at all.
    if not dev:
        try:
            release = latest_release()
            info["latest_release"] = release
            if release:
                info["update_available"] = cur.get("ref_type") != "tag" or cur.get("ref") != release.get("tag")
                return info
        except Exception:
            info["warning"] = "GitHub release metadata unavailable. Git refs are still available; verify the selected tag before installing."
            # Do not advertise a development branch as a stable release.
            return info
    try:
        info["latest"] = latest_commit()
        info["update_available"] = cur.get("sha") != info["latest"]["sha"]
    except Exception as exc:
        info["error"] = str(exc)
    return info

@app.get("/api/update/builds", dependencies=[Depends(require_token)])
@self_update_cached
def api_update_builds() -> dict[str, Any]:
    """List Git refs even when release metadata cannot be retrieved."""
    dev = bool(load_settings().get("dev_builds", False))
    refs: list[dict[str, Any]] = []
    warnings = []
    try:
        rows = git_remote_refs(update_repo(), "refs/heads/*", "refs/tags/*")
        tags = [(sha, name.removeprefix("refs/tags/")) for sha, name in rows if name.startswith("refs/tags/")]
        branches = [(sha, name.removeprefix("refs/heads/")) for sha, name in rows if name.startswith("refs/heads/")]
        metadata = {}
        # Git provides the selectable refs; REST only enriches tags.
        if not dev:
            try:
                owner = _owner_repo_from_url(update_repo())
                metadata = {r["tag_name"]: r for r in _gh(f"https://api.github.com/repos/{owner}/releases?per_page=100")
                            if r.get("tag_name") and not r.get("draft")}
            except Exception:
                warnings.append("GitHub release metadata unavailable; showing version tags from Git.")
        for sha, tag in sorted(tags, key=lambda x: _vkey(x[1]), reverse=True):
            if not dev and not re.fullmatch(r"v?\d+\.\d+\.\d+(?:[-.][A-Za-z0-9.-]+)?", tag):
                continue
            rel = metadata.get(tag, {})
            if metadata and not dev and tag not in metadata:
                continue
            refs.append({"type": "tag", "name": tag, "value": tag, "sha": sha,
                         "label": rel.get("name") or tag, "date": rel.get("published_at"),
                         "prerelease": bool(rel.get("prerelease") or re.search(r"(?:alpha|beta|rc|pre|dev)", tag, re.I)),
                         "verified_release": bool(rel)})
        if dev:
            for sha, name in sorted(branches, key=lambda x: x[1]):
                refs.append({"type": "branch", "name": name, "value": name, "sha": sha, "label": f"{name} · latest"})
                # Recent commits already fetched into the local checkout are available without REST.
                local_ref = "refs/remotes/origin/" + name
                result = _git("log", "-30", "--format=%H%x09%cI%x09%s", local_ref)
                if result.returncode == 0:
                    for line in result.stdout.splitlines():
                        parts = line.split("\t", 2)
                        if len(parts) == 3:
                            commit, date, message = parts
                            refs.append({"type": "commit", "name": commit[:7], "value": f"commit:{name}:{commit}",
                                         "branch": name, "sha": commit, "label": message,
                                         "date": date, "branch_head": commit == sha})
    except Exception as exc:
        warnings.append(str(exc))
    return {"repo": update_repo(), "configured_branch": update_branch(), "current": current_commit(),
            "dev_builds": dev, "refs": refs, "error": "; ".join(warnings) or None}

class UpdateBody(BaseModel):
    ref: str | None = None


@app.post("/api/update/apply", dependencies=[Depends(require_token)])
def api_update_apply(body: UpdateBody | None = None) -> dict[str, str]:
    if not shutil.which("git"):
        raise HTTPException(500, "git is not installed on the host")
    ref = (body.ref if body else None)
    job = new_job("update", "self")
    threading.Thread(target=do_update, args=(job, ref), daemon=True).start()
    return {"job_id": job.id}


def _installed_ids() -> set[str]:
    return set(load_state()["integrations"].keys())


@app.get("/api/registry", dependencies=[Depends(require_token)])
def api_registry(refresh: bool = False) -> dict[str, Any]:
    data = fetch_registry(force=refresh)
    if refresh:
        with _versions_lock:
            _versions_cache.clear()
    installed = _installed_ids()
    cats = {c["id"]: c for c in data.get("categories", [])}
    devs = {d["name"]: d for d in data.get("developers", [])}
    items = []
    for it in data.get("integrations", []):
        items.append({
            "id": it.get("id"),
            "name": it.get("name"),
            "author": it.get("author"),
            "description": it.get("description", ""),
            "repository": it.get("repository", ""),
            "latest_version": it.get("latest_version"),
            "metadata": {k:it[k] for k in ("icon", "documentation", "architectures", "platforms", "min_firmware", "min_api", "verified", "external_runtime") if k in it},
            "categories": it.get("categories", []),
            "features": it.get("features", []),
            "official": it.get("official", False),
            "custom": it.get("custom", False),
            "installable": is_installable(it),
            "installed": it.get("id") in installed,
            "image_candidate": image_candidate_for_entry(it) if is_installable(it) else None,
        })
    return {
        "version": data.get("version"),
        "last_updated": data.get("last_updated"),
        "versions_complete": data.get("versions_complete"),
        "stale": bool(_registry_error),
        "categories": list(cats.values()),
        "developers": devs,
        "integrations": items,
    }


@app.get("/api/installed", dependencies=[Depends(require_token)])
def api_installed() -> list[dict[str, Any]]:
    state = load_state()
    result = []
    for integration_id, rec in state["integrations"].items():
        status, health_status = "unknown", None
        restart_count, last_error, exit_code = 0, "", None
        c = _container_for(integration_id)
        if c is not None:
            status = c.status
            state = c.attrs.get("State", {}) or {}
            health_status = (state.get("Health", {}) or {}).get("Status")
            restart_count = c.attrs.get("RestartCount", 0)
            last_error = state.get("Error", "") or ""
            exit_code = state.get("ExitCode")
        else:
            status = "missing"
        result.append({
            **rec,
            "status": status,
            "health": health_status,
            "restart_count": restart_count,
            "exit_code": exit_code,
            "last_error": last_error,
        })
    result.sort(key=lambda r: r.get("name", "").lower())
    return result


@app.post("/api/custom-integrations/install", dependencies=[Depends(require_token)])
@serialize_allocation
def api_custom_repository_install(body: CustomRepositoryInstallBody) -> dict[str, str]:
    """Install a public Git repository without requiring a registry entry."""
    if not docker_available():
        raise HTTPException(503, "Docker is not available")

    repository = normalize_repository_url(body.repository)
    version = validate_git_ref(body.ref)
    source_subdir = clean_repo_relative_path(body.source_subdir, "Source subdirectory")
    dockerfile = clean_repo_relative_path(body.dockerfile, "Dockerfile path")
    python_entrypoint = clean_repo_relative_path(body.python_entrypoint, "Python entrypoint")
    ws_path = normalize_ws_path(body.ws_path)

    requested_id = str(body.integration_id or "").strip().lower()
    if requested_id:
        if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{1,71}", requested_id):
            raise HTTPException(400, "Integration ID must contain 2-72 lowercase letters, numbers, dots, dashes, or underscores")
        integration_id = requested_id
    else:
        integration_id = custom_integration_slug(repository)
        if source_subdir:
            suffix = re.sub(r"[^a-z0-9]+", "-", source_subdir.lower()).strip("-")[-24:]
            if suffix:
                integration_id = f"{integration_id[:max(1, 71-len(suffix))]}-{suffix}".rstrip("-")

    existing_repositories = {
        str(rec.get("repository") or "").rstrip("/")
        for rec in load_state().get("integrations", {}).values()
        if str(rec.get("integration_id") or rec.get("id")) == integration_id
    }
    if existing_repositories and repository.rstrip("/") not in existing_repositories:
        raise HTTPException(409, "That integration ID is already used by a different repository")

    name = str(body.name or "").strip()
    repo_name = re.sub(r"\.git$", "", urllib.parse.urlparse(repository).path.rstrip("/").split("/")[-1])
    if not name:
        name = re.sub(r"[-_]+", " ", repo_name).strip().title() or integration_id
    if len(name) > 120:
        raise HTTPException(400, "Integration name is too long")

    driver_id = str(body.driver_id or "").strip()
    if driver_id and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", driver_id):
        raise HTTPException(400, "Driver ID contains unsupported characters")

    runtime: dict[str, Any] = {"force_source_build": True}
    if source_subdir:
        runtime["source_subdir"] = source_subdir
    if dockerfile:
        runtime["dockerfile"] = dockerfile
    if python_entrypoint:
        runtime["python_entrypoint"] = python_entrypoint
    if ws_path:
        runtime["ws_path"] = ws_path

    previous_entry = installed_entry(integration_id)
    if previous_entry:
        previous_runtime = previous_entry.get("external_runtime")
        if not isinstance(previous_runtime, dict):
            previous_runtime = {"force_source_build": True}
        if any((source_subdir, dockerfile, python_entrypoint, ws_path)) and runtime != previous_runtime:
            raise HTTPException(409, "This integration ID already uses different repository build options; choose another integration ID")
        if body.name and name != str(previous_entry.get("name") or ""):
            raise HTTPException(409, "This integration ID already uses a different integration name")
        if driver_id and driver_id != str(previous_entry.get("driver_id") or ""):
            raise HTTPException(409, "This integration ID already uses a different driver ID")
        entry = dict(previous_entry)
        entry["repository"] = repository
        entry["custom"] = True
    else:
        entry = {
            "id": integration_id,
            "name": name,
            "repository": repository,
            "driver_id": driver_id or integration_id,
            "custom": True,
            "custom_name_explicit": bool(body.name and body.name.strip()),
            "custom_driver_id_explicit": bool(driver_id),
            "external_runtime": runtime,
        }

    instance_id, ordinal = next_instance_id(integration_id)
    port = resolve_port(body.port, instance_id=instance_id)
    job = new_job("custom-install", instance_id, port)
    threading.Thread(
        target=do_install,
        args=(entry, instance_id, ordinal, port, body.env, job, version, ordinal > 1),
        daemon=True,
    ).start()
    return {"job_id": job.id, "instance_id": instance_id, "integration_id": integration_id}


@app.post("/api/integrations/{integration_id}/migration-target", dependencies=[Depends(require_token)])
@serialize_allocation
def api_isolated_migration_target(integration_id: str, body: InstallBody):
    original = resolve_integration_entry(integration_id)
    if not original or not is_installable(original):
        raise HTTPException(400, "A buildable integration repository is required")
    if not docker_available():
        raise HTTPException(503, "Docker is not available")
    entry = dict(original)
    base = re.sub(r"[^A-Za-z0-9_.-]", "-", entry_base_driver_id(original))[:80]
    driver_id = base + "_external_" + uuid.uuid4().hex[:8]
    profile = dict(external_runtime_profile(original))
    profile.update({"driver_id": driver_id, "patch_driver_metadata": True,
                    "force_source_build": True, "isolated_identity": True})
    profile["environment"] = {**(profile.get("environment") or {}), "UC_DISABLE_MDNS_PUBLISH": "true"}
    entry.update({"driver_id": driver_id, "external_runtime": profile, "custom_driver_id_explicit": True})
    iid, ordinal = integration_id + "-migration-" + uuid.uuid4().hex[:8], 1
    port = resolve_port(body.port, instance_id=iid)
    job = new_job("migration-target", iid, port)
    threading.Thread(target=do_install, args=(entry, iid, ordinal, port, body.env, job, body.version or "latest", False), daemon=True).start()
    return {"job_id": job.id, "instance_id": iid, "driver_id": instance_driver_id(driver_id, ordinal)}


@app.post("/api/integrations/{integration_id}/install", dependencies=[Depends(require_token)])
@serialize_allocation
def api_install(integration_id: str, body: InstallBody) -> dict[str, str]:
    """Install (or replace) the default instance of an integration."""
    entry = find_integration(integration_id)
    if entry is None:
        raise HTTPException(404, "Unknown integration")
    if not is_installable(entry):
        raise HTTPException(400, "This integration has no installable repository")
    if not docker_available():
        raise HTTPException(503, "Docker is not available")
    port = resolve_port(body.port, instance_id=integration_id)
    job = new_job("install", integration_id, port)
    threading.Thread(
        target=do_install,
        args=(entry, integration_id, 1, port, body.env, job, body.version or "latest"),
        daemon=True,
    ).start()
    return {"job_id": job.id}


@app.post("/api/integrations/{integration_id}/add-instance", dependencies=[Depends(require_token)])
@serialize_allocation
def api_add_instance(integration_id: str, body: InstallBody) -> dict[str, str]:
    """Spin up an additional, independent instance of an integration."""
    entry = resolve_integration_entry(integration_id)
    if entry is None:
        raise HTTPException(404, "Unknown integration")
    if not is_installable(entry):
        raise HTTPException(400, "This integration has no installable repository")
    if not docker_available():
        raise HTTPException(503, "Docker is not available")
    instance_id, ordinal = next_instance_id(integration_id)
    port = resolve_port(body.port, instance_id=instance_id)
    job = new_job("install", instance_id, port)
    threading.Thread(
        target=do_install,
        args=(entry, instance_id, ordinal, port, body.env, job, body.version or "latest", True),
        daemon=True,
    ).start()
    return {"job_id": job.id, "instance_id": instance_id}


@app.post("/api/instances/{instance_id}/config", dependencies=[Depends(require_token)])
@serialize_allocation
def api_config(instance_id: str, body: ConfigBody) -> dict[str, str]:
    rec = load_state()["integrations"].get(instance_id)
    if rec is None:
        raise HTTPException(404, "Instance is not installed")
    if not docker_available():
        raise HTTPException(503, "Docker is not available")
    port = resolve_port(body.port or int(rec.get("port") or 0), instance_id=instance_id)
    job = new_job("reconfigure", instance_id, port)
    threading.Thread(target=do_reconfigure, args=(rec, port, body.env, job), daemon=True).start()
    return {"job_id": job.id}


@app.post("/api/instances/{instance_id}/rebuild", dependencies=[Depends(require_token)])
@serialize_allocation
def api_rebuild(instance_id: str, body: RebuildBody) -> dict[str, str]:
    rec = load_state()["integrations"].get(instance_id)
    if rec is None:
        raise HTTPException(404, "Instance is not installed")
    if not docker_available():
        raise HTTPException(503, "Docker is not available")
    job = new_job("rebuild", instance_id, int(rec["port"]))
    threading.Thread(target=do_rebuild, args=(rec, job, body.version), daemon=True).start()
    return {"job_id": job.id}


class AutoUpdateBody(BaseModel):
    enabled: bool


@app.post("/api/instances/{instance_id}/auto-update", dependencies=[Depends(require_token)])
def api_auto_update(instance_id: str, body: AutoUpdateBody) -> dict[str, Any]:
    state = load_state()
    rec = state["integrations"].get(instance_id)
    if rec is None:
        raise HTTPException(404, "Instance is not installed")
    with _state_lock:
        state = load_state()
        rec = state["integrations"].get(instance_id)
        if rec is None:
            raise HTTPException(404, "Instance is not installed")
        rec["inherit_update_policy"] = False
        rec["auto_update"] = bool(body.enabled)
        rec["update_policy"] = {"mode": "stable" if body.enabled else "off", "delay_days": 0, "maintenance_window": ""}
        save_state(state)
    record_event("lifecycle", instance_id,
                 f"auto-update {'enabled' if body.enabled else 'disabled'}")
    return {"auto_update": rec["auto_update"]}


@app.get("/api/jobs", dependencies=[Depends(require_token)])
def api_jobs() -> list[dict[str, Any]]:
    with _jobs_lock:
        jobs = sorted(JOBS.values(), key=lambda j: j.created)
    return [j.to_dict() for j in jobs]


@app.get("/api/jobs/{job_id}", dependencies=[Depends(require_token)])
def api_job(job_id: str) -> dict[str, Any]:
    job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(404, "Unknown job")
    return job.to_dict()


@serialize_allocation
def _lifecycle(instance_id: str, action: str) -> dict[str, str]:
    if _migration_lock.locked():
        raise HTTPException(409, "Remote migration in progress")
    if not docker_available():
        raise HTTPException(503, "Docker is not available")
    c = _container_for(instance_id)
    if c is None:
        raise HTTPException(404, "Container not found")
    with _jobs_lock:
        if any(j.integration_id == instance_id and j.status == "running" for j in JOBS.values()):
            raise HTTPException(409, "Instance operation in progress")
    getattr(c, action)()
    record_event("lifecycle", instance_id, f"{action} requested")
    return {"status": "ok", "action": action}


@app.post("/api/instances/{instance_id}/start", dependencies=[Depends(require_token)])
def api_start(instance_id: str):
    return _lifecycle(instance_id, "start")


@app.post("/api/instances/{instance_id}/stop", dependencies=[Depends(require_token)])
def api_stop(instance_id: str):
    return _lifecycle(instance_id, "stop")


@app.post("/api/instances/{instance_id}/restart", dependencies=[Depends(require_token)])
def api_restart(instance_id: str):
    return _lifecycle(instance_id, "restart")


@app.delete("/api/instances/{instance_id}", dependencies=[Depends(require_token)])
@serialize_allocation
def api_remove(instance_id: str, purge: bool = False):
    with _jobs_lock:
        if any(j.integration_id == instance_id and j.status == "running" for j in JOBS.values()):
            raise HTTPException(409, "Instance operation in progress")
    rec = load_state()["integrations"].get(instance_id, {})
    integration_id = rec.get("integration_id", instance_id)
    if docker_available():
        c = _container_for(instance_id)
        if c is not None:
            c.remove(force=True)
    forget_integration(instance_id)
    if purge:
        shutil.rmtree(CONFIG_DIR / instance_id, ignore_errors=True)
        shutil.rmtree(RUNTIME_DATA_DIR / instance_id, ignore_errors=True)
        # only drop the shared source clone when no sibling instances remain
        if not integration_instances(integration_id):
            shutil.rmtree(APPS_DIR / integration_id, ignore_errors=True)
    record_event("remove", instance_id, f"removed{' (purged config)' if purge else ''}")
    return {"status": "removed", "purged": purge}


@app.get("/api/instances/{instance_id}/logs", dependencies=[Depends(require_token)])
def api_logs(instance_id: str, tail: int = 300):
    if not docker_available():
        raise HTTPException(503, "Docker is not available")
    c = _container_for(instance_id)
    if c is None:
        raise HTTPException(404, "Container not found")
    logs = c.logs(tail=tail, timestamps=True).decode("utf-8", "replace")
    return {"logs": logs}


@app.get("/api/instances/{instance_id}/logs/stream", dependencies=[Depends(require_token)])
def api_logs_stream(instance_id: str, tail: int = 200):
    if not docker_available():
        raise HTTPException(503, "Docker is not available")
    c = _container_for(instance_id)
    if c is None:
        raise HTTPException(404, "Container not found")

    def gen():
        try:
            for line in c.logs(stream=True, follow=True, tail=tail, timestamps=True):
                text = line.decode("utf-8", "replace").rstrip("\n")
                yield f"data: {text}\n\n"
        except Exception:  # noqa: BLE001
            return

    return StreamingResponse(gen(), media_type="text/event-stream")


# ---- versions & update detection -------------------------------------------


@app.get("/api/integrations/{integration_id}/versions", dependencies=[Depends(require_token)])
def api_versions(integration_id: str) -> dict[str, Any]:
    entry = resolve_integration_entry(integration_id)
    if entry is None:
        raise HTTPException(404, "Unknown integration")
    versions = repo_versions(entry.get("repository", ""))
    rec = next((r for r in load_state()["integrations"].values()
                if str(r.get("integration_id") or r.get("id")) == integration_id), None)
    return {
        "current": (rec or {}).get("version"),
        "installed": rec is not None,
        # "latest" always offered (moving tag); then the discovered releases/tags
        "versions": [{"tag": "latest", "published_at": None, "prerelease": False}] + versions,
    }


@app.get("/api/updates", dependencies=[Depends(require_token)])
def api_updates() -> dict[str, Any]:
    out: dict[str, Any] = {}
    for integration_id, rec in load_state()["integrations"].items():
        try:
            out[integration_id] = compute_update(rec)
        except Exception:  # noqa: BLE001
            out[integration_id] = {"update_available": False, "latest_version": None,
                                   "installed_version": rec.get("version")}
    return out


# ---- live health / usage stats ---------------------------------------------

_stats_cache: dict[str, Any] = {"ts": 0.0, "data": {}, "refreshing": False}
_stats_lock = threading.Lock()


def _cpu_percent(st: dict[str, Any]) -> float:
    cpu = st.get("cpu_stats", {}) or {}
    pre = st.get("precpu_stats", {}) or {}
    cu = (cpu.get("cpu_usage") or {}).get("total_usage", 0)
    pu = (pre.get("cpu_usage") or {}).get("total_usage", 0)
    su = cpu.get("system_cpu_usage", 0) or 0
    ps = pre.get("system_cpu_usage", 0) or 0
    online = cpu.get("online_cpus") or len((cpu.get("cpu_usage") or {}).get("percpu_usage") or []) or 1
    cd, sd = cu - pu, su - ps
    if cd > 0 and sd > 0:
        return round(cd / sd * online * 100.0, 1)
    return 0.0


def _mem_usage(st: dict[str, Any]) -> tuple[int, int]:
    m = st.get("memory_stats", {}) or {}
    usage = m.get("usage", 0) or 0
    sub = m.get("stats", {}) or {}
    cache = sub.get("inactive_file", sub.get("cache", 0)) or 0
    return max(usage - cache, 0), (m.get("limit", 0) or 0)


def _compute_stats(container) -> dict[str, Any]:
    """Two streamed samples give an accurate CPU delta; the 2nd frame already
    carries precpu_stats from the 1st."""
    try:
        gen = container.stats(stream=True, decode=True)
        next(gen)          # seed frame
        st = next(gen)     # has precpu populated
        try:
            gen.close()
        except Exception:  # noqa: BLE001
            pass
    except Exception:  # noqa: BLE001
        return {}
    used, limit = _mem_usage(st)
    return {
        "cpu_pct": _cpu_percent(st),
        "mem_used": used,
        "mem_limit": limit,
        "mem_pct": round(used / limit * 100.0, 1) if limit else None,
        "pids": (st.get("pids_stats") or {}).get("current"),
    }


HEALTH_PROBE_ENABLED = os.environ.get("UC_INSTALLER_HEALTH_PROBE", "1") != "0"
_HEALTH_TTL = 30.0
_health_cache: dict[str, tuple[float, str | None]] = {}
_health_lock = threading.Lock()


def _container_listening_ports(container) -> set[int] | None:
    """Return TCP LISTEN ports from inside a container without opening a socket.

    An earlier probe performed a real WebSocket handshake. Some integrations kept
    that short-lived probe registered as a client and later logged recurring
    ``write EPIPE`` warnings. Reading procfs is passive: it verifies that the
    integration process has bound its port without creating an application-level
    connection or producing integration log noise.

    ``None`` means the image does not provide the minimal ``cat``/procfs support
    required for the passive probe. Callers should then fall back to Docker's
    running state instead of marking the integration unhealthy.
    """
    try:
        result = container.exec_run(
            ["sh", "-c", "cat /proc/net/tcp /proc/net/tcp6 2>/dev/null || true"],
            stdout=True,
            stderr=False,
        )
    except Exception:  # noqa: BLE001
        return None

    fallback_output = (
        result[1] if isinstance(result, tuple) and len(result) > 1 else b""
    )
    output = getattr(result, "output", fallback_output)
    if isinstance(output, bytes):
        text = output.decode("ascii", errors="ignore")
    else:
        text = str(output or "")
    if not text.strip():
        return None

    listening: set[int] = set()
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 4 or fields[3].upper() != "0A":
            continue
        try:
            listening.add(int(fields[1].rsplit(":", 1)[1], 16))
        except (IndexError, ValueError):
            continue
    return listening


def _container_internal_port(container, host_port: int) -> int:
    """Resolve a published host port to its container-side TCP port."""
    try:
        mappings = ((container.attrs or {}).get("NetworkSettings") or {}).get("Ports") or {}
        for container_port, bindings in mappings.items():
            if not str(container_port).endswith("/tcp"):
                continue
            for binding in bindings or []:
                try:
                    if int(binding.get("HostPort")) == host_port:
                        return int(str(container_port).split("/", 1)[0])
                except (TypeError, ValueError):
                    continue
    except Exception:  # noqa: BLE001
        pass

    # Installer-created containers normally use the same internal and external
    # port through UC_INTEGRATION_HTTP_PORT, so this is also the correct fallback
    # for host networking and incomplete Docker inspect data.
    return host_port


def _probe_port(container, port: Any) -> bool | None:
    """Passively verify that the integration listens on its configured TCP port."""
    try:
        host_port = int(port)
    except (TypeError, ValueError):
        return None
    try:
        container.reload()
        if container.status != "running":
            return False
    except Exception:  # noqa: BLE001
        return None

    listening = _container_listening_ports(container)
    if listening is None:
        return None
    return _container_internal_port(container, host_port) in listening


def _probe_health(container, port: Any) -> str | None:
    if not health_probe_on():
        return None
    container_key = getattr(container, "id", None) or getattr(container, "name", "container")
    keyp = f"{container_key}:{port}"
    now = time.time()
    with _health_lock:
        hit = _health_cache.get(keyp)
        if hit and now - hit[0] < _HEALTH_TTL:
            return hit[1]
    ok = _probe_port(container, port)
    val = None if ok is None else ("responding" if ok else "unreachable")
    with _health_lock:
        _health_cache[keyp] = (now, val)
    return val


def _refresh_stats() -> None:
    try:
        data: dict[str, Any] = {}
        running = []
        for iid, rec in load_state()["integrations"].items():
            c = _container_for(iid)
            if c is None:
                data[iid] = {"status": "missing"}
                continue
            state = c.attrs.get("State", {}) or {}
            docker_health = (state.get("Health") or {}).get("Status")
            data[iid] = {
                "status": c.status,
                "health": docker_health,
                "started_at": state.get("StartedAt"),
                "restart_count": c.attrs.get("RestartCount", 0),
            }
            if c.status == "running":
                running.append((iid, c, rec.get("port"), docker_health))
        if running:
            import concurrent.futures as cf

            def _work(item):
                iid, c, port, docker_health = item
                s = _compute_stats(c)
                # No Docker HEALTHCHECK on these images — derive health from an
                # application-level probe of the integration's WebSocket port.
                if not docker_health:
                    h = _probe_health(c, port)
                    if h:
                        s["health"] = h
                return iid, s

            with cf.ThreadPoolExecutor(max_workers=min(8, len(running))) as ex:
                futs = [ex.submit(_work, it) for it in running]
                for fut in cf.as_completed(futs, timeout=12):
                    try:
                        iid, s = fut.result()
                        data[iid].update(s)
                    except Exception:  # noqa: BLE001
                        pass
        with _stats_lock:
            _stats_cache["data"] = data
            _stats_cache["ts"] = time.time()
    finally:
        with _stats_lock:
            _stats_cache["refreshing"] = False


@app.get("/api/stats", dependencies=[Depends(require_token)])
def api_stats() -> dict[str, Any]:
    """Cached per-integration health/usage. Refreshed in the background so the
    request never blocks on Docker stats sampling."""
    if not docker_available():
        return {}
    with _stats_lock:
        stale = time.time() - _stats_cache["ts"] > 4
        if stale and not _stats_cache["refreshing"]:
            _stats_cache["refreshing"] = True
            threading.Thread(target=_refresh_stats, daemon=True).start()
    return _stats_cache["data"]


# ---- remotes ---------------------------------------------------------------

# Short cache of each remote's registered driver list, so building the
# registration map doesn't hammer the remotes on every page load.
_remote_drivers_cache: dict[str, dict[str, Any]] = {}
_remote_drivers_lock = threading.Lock()
_REMOTE_DRIVERS_TTL = 30


def _remote_drivers(remote: dict[str, Any]) -> list[dict[str, Any]]:
    rid = remote["id"]
    now = time.time()
    with _remote_drivers_lock:
        cached = _remote_drivers_cache.get(rid)
        if cached and now - cached["ts"] < _REMOTE_DRIVERS_TTL:
            return cached["items"]
    items: list[dict[str, Any]] = []
    try:
        items = remote_all_drivers(remote, timeout=8.0)
    except Exception:  # noqa: BLE001
        items = []
    with _remote_drivers_lock:
        _remote_drivers_cache[rid] = {"ts": now, "items": items}
    return items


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
    if str(d.get("driver_type") or "").upper() not in ("", "EXTERNAL"):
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


def refresh_remote_registrations(previous, current, entry, job, only_remote=None):
    """Reconnect matching external registrations without deleting configured entities."""
    for rid, remote in load_remotes().get("remotes", {}).items():
        if only_remote and rid != only_remote:
            continue
        try:
            advertise = remote.get("advertise_ip") or detect_host_ip(remote["host"])
            if not advertise:
                continue
            old_url = build_driver_payload(entry, previous, advertise, int(previous["port"]))["driver_url"]
            payload = build_driver_payload(entry, current, advertise, int(current["port"]))
            driver = next((d for d in remote_all_drivers(remote)
                           if _driver_is_ours(d, previous, old_url)), None)
            if not driver:
                continue
            path = "/intg/drivers/" + urllib.parse.quote(payload["driver_id"], safe="")
            detail = remote_request(remote, "GET", path, timeout=10.0)
            detail.raise_for_status()
            actual = detail.json().get("version")
            expected = str(payload["version"]).lstrip("v")
            if str(actual or "").lstrip("v") != expected or old_url != payload["driver_url"]:
                response = remote_request(remote, "PATCH", path,
                                          json_body={"driver_url": payload["driver_url"]}, timeout=20.0)
                response.raise_for_status()
                for _ in range(5):
                    detail = remote_request(remote, "GET", path, timeout=10.0)
                    detail.raise_for_status()
                    actual = detail.json().get("version")
                    if str(actual or "").lstrip("v") == expected:
                        break
                    time.sleep(1)
            if expected != "latest" and str(actual or "").lstrip("v") != expected:
                raise RuntimeError(f"Remote still reports {actual or 'unknown'}; expected {payload['version']}")
            if job:
                job.log(f"Remote {remote.get('name', rid)}: version verified")
        except Exception as exc:
            message = f"Remote registration refresh on {remote.get('name', rid)}: {exc}"
            if job:
                job.log("WARNING: " + message)
            record_event("error", current["id"], message)
        finally:
            with _remote_drivers_lock:
                _remote_drivers_cache.pop(rid, None)


@app.get("/api/registrations", dependencies=[Depends(require_token)])
def api_registrations() -> dict[str, list[dict[str, Any]]]:
    """Map of installed instance id -> the remotes it's registered on."""
    remotes = load_remotes()["remotes"]
    state = load_state()["integrations"]
    result: dict[str, list[dict[str, Any]]] = {iid: [] for iid in state}
    for rid, remote in remotes.items():
        drivers = [d for d in _remote_drivers(remote) if isinstance(d, dict)]
        advertise = remote.get("advertise_ip") or detect_host_ip(remote["host"])
        for iid, rec in state.items():
            expected_url = None
            if advertise:
                entry = runtime_entry_for_record(rec)
                expected_url = build_driver_payload(
                    entry, rec, advertise, int(rec.get("port") or 0)
                )["driver_url"]
            if any(_driver_is_ours(d, rec, expected_url) for d in drivers):
                driver = next(d for d in drivers if _driver_is_ours(d, rec, expected_url))
                reported = driver.get("version")
                result[iid].append({"remote_id": rid, "remote_name": remote.get("name", rid),
                                    "version": str(reported or ""),
                                    "version_mismatch": bool(reported and rec.get("version") not in (None, "latest", "") and str(reported).lstrip("v") != str(rec.get("version")).lstrip("v"))})
    return result


def _get_remote_or_404(rid: str) -> dict[str, Any]:
    remote = load_remotes()["remotes"].get(rid)
    if remote is None:
        raise HTTPException(404, "Unknown remote")
    return remote


@app.get("/api/remotes", dependencies=[Depends(require_token)])
def api_remotes_list() -> dict[str, Any]:
    data = load_remotes()
    return {
        "remotes": [_mask(r) for r in data["remotes"].values()],
        "active": data.get("active"),
    }


@app.post("/api/remotes", dependencies=[Depends(require_token)])
def api_remotes_create(body: RemoteBody) -> dict[str, Any]:
    scheme, host, port = parse_address(body.address)
    if not host:
        raise HTTPException(400, "Could not parse the remote address")
    rid = uuid.uuid4().hex[:8]
    remote = {
        "id": rid, "name": body.name, "scheme": scheme, "host": host, "port": port,
        "username": body.username or "web-configurator",
        "pin": body.pin or "", "api_key": body.api_key or "",
        "verify_tls": body.verify_tls, "advertise_ip": body.advertise_ip or "",
    }
    with _remotes_lock:
        data = load_remotes()
        data["remotes"][rid] = remote
        if not data.get("active"):
            data["active"] = rid
        save_remotes(data)
    return _mask(remote)


@app.put("/api/remotes/{rid}", dependencies=[Depends(require_token)])
def api_remotes_update(rid: str, body: RemoteBody) -> dict[str, Any]:
    with _remotes_lock:
        data = load_remotes()
        remote = data["remotes"].get(rid)
        if remote is None:
            raise HTTPException(404, "Unknown remote")
        scheme, host, port = parse_address(body.address)
        remote.update({
            "name": body.name, "scheme": scheme, "host": host, "port": port,
            "username": body.username or "web-configurator",
            "verify_tls": body.verify_tls, "advertise_ip": body.advertise_ip or "",
        })
        # only overwrite secrets when a new value is supplied
        if body.pin:
            remote["pin"] = body.pin
        if body.api_key is not None:
            remote["api_key"] = body.api_key
        save_remotes(data)
        return _mask(remote)


@app.delete("/api/remotes/{rid}", dependencies=[Depends(require_token)])
def api_remotes_delete(rid: str) -> dict[str, str]:
    with _remotes_lock:
        data = load_remotes()
        data["remotes"].pop(rid, None)
        if data.get("active") == rid:
            data["active"] = next(iter(data["remotes"]), None)
        save_remotes(data)
    return {"status": "removed"}


@app.post("/api/remotes/active", dependencies=[Depends(require_token)])
def api_remotes_active(body: ActiveRemoteBody) -> dict[str, Any]:
    with _remotes_lock:
        data = load_remotes()
        if body.id and body.id not in data["remotes"]:
            raise HTTPException(404, "Unknown remote")
        data["active"] = body.id
        save_remotes(data)
    return {"active": body.id}


@app.post("/api/remotes/{rid}/test", dependencies=[Depends(require_token)])
def api_remotes_test(rid: str) -> dict[str, Any]:
    remote = _get_remote_or_404(rid)
    try:
        r = remote_request(remote, "GET", "/intg/drivers?limit=1", timeout=10.0)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Could not reach remote: {exc}")
    if r.status_code == 401:
        raise HTTPException(401, "Authentication failed — check the PIN or API key")
    if r.status_code >= 400:
        raise HTTPException(502, f"Remote returned {r.status_code}")
    try:
        total = int(r.headers.get("Pagination-Count"))
    except (TypeError, ValueError):
        total = None
    return {"ok": True, "driver_count": total}


@app.get("/api/remotes/{rid}/drivers", dependencies=[Depends(require_token)])
def api_remotes_drivers(rid: str) -> Any:
    remote = _get_remote_or_404(rid)
    try:
        return remote_all_drivers(remote)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Remote error: {exc}")


@app.post("/api/remotes/{rid}/register", dependencies=[Depends(require_token)])
def api_remotes_register(rid: str, body: RegisterBody) -> dict[str, Any]:
    if _migration_lock.locked():
        raise HTTPException(409, "Remote migration in progress")
    remote = _get_remote_or_404(rid)
    rec = load_state()["integrations"].get(body.integration_id)
    if rec is None:
        raise HTTPException(404, "Instance is not installed")
    entry = runtime_entry_for_record(rec)
    port = int(rec.get("port"))
    advertise = body.advertise_ip or remote.get("advertise_ip") or detect_host_ip(remote["host"])
    if not advertise:
        raise HTTPException(
            400, "Could not determine this host's IP — set an advertise IP on the remote"
        )
    payload = build_driver_payload(entry, rec, advertise, port)

    # Registration must never delete a driver: deletion destroys configured entities.
    try:
        existing_driver = next((d for d in remote_all_drivers(remote, timeout=10.0)
                                if isinstance(d, dict) and d.get("driver_id") == payload["driver_id"]), None)
    except Exception as exc:
        raise HTTPException(502, "Cannot verify existing Remote registrations") from exc
    replaced_stale = False
    if existing_driver is not None:
        existing_type = str(existing_driver.get("driver_type") or "").upper()
        existing_url = str(existing_driver.get("driver_url") or "")
        if existing_type != "EXTERNAL":
            raise HTTPException(409, "Driver ID belongs to an on-Remote or unidentified driver. Install an isolated migration target.")
        if existing_url != payload["driver_url"]:
            raise HTTPException(409, "External driver URL differs. Review and repair the registration in the Remote matrix; no entities were deleted.")
        if existing_driver.get("version") != payload["version"]:
            refresh_remote_registrations(rec, rec, entry, None, only_remote=rid)
        return {"ok": True, "driver_id": payload["driver_id"], "driver_url": payload["driver_url"],
                "confirmed": True, "driver_state": existing_driver.get("driver_state"),
                "remote_status": 409, "already_registered": True, "replaced_stale": False}

    post_status: int | None = None
    post_text = ""
    post_error: str | None = None
    try:
        r = remote_request(remote, "POST", "/intg/drivers", json_body=payload, timeout=20.0)
        post_status = r.status_code
        post_text = (r.text or "")[:300]
    except Exception as exc:  # noqa: BLE001
        post_error = str(exc)

    with _remote_drivers_lock:
        _remote_drivers_cache.pop(rid, None)

    # The remote's POST status is unreliable — it can return 500 yet still register
    # the driver. Verify the full endpoint by polling, not only the driver ID.
    confirmed, state = False, None
    try:
        for _ in range(6):
            time.sleep(1.0)
            for d in remote_all_drivers(remote):
                if not isinstance(d, dict) or d.get("driver_id") != payload["driver_id"]:
                    continue
                state = d.get("driver_state") or d.get("state")
                if str(d.get("driver_url") or "") == payload["driver_url"]:
                    confirmed = True
                break
            if confirmed and state in ("CONNECTED", "IDLE", None):
                break
    except Exception:  # noqa: BLE001
        pass

    # A 409 is only successful when polling confirms the exact expected URL.
    succeeded = confirmed or post_status in (200, 201, 202, 204)
    if not succeeded:
        if post_error:
            raise HTTPException(502, f"Could not reach remote: {post_error}")
        if post_status == 401:
            raise HTTPException(401, "Authentication failed — check the PIN or API key")
        raise HTTPException(502, f"Remote returned {post_status}: {post_text}")

    record_event(
        "register",
        body.integration_id,
        f"registered {payload['driver_id']} on {remote.get('name', rid)}"
        + (" after replacing a stale URL" if replaced_stale else "")
        + (f" ({state})" if state else ""),
    )
    return {
        "ok": True,
        "driver_id": payload["driver_id"],
        "driver_url": payload["driver_url"],
        "confirmed": confirmed,
        "driver_state": state,
        "remote_status": post_status,
        "already_registered": False,
        "replaced_stale": replaced_stale,
    }


class RegistrationRepairBody(BaseModel):
    confirmed: bool = False
    observed_url: str


@app.post("/api/remotes/{rid}/repair-registration/{iid}", dependencies=[Depends(require_token)])
def api_repair_registration(rid: str, iid: str, body: RegistrationRepairBody):
    if _migration_lock.locked():
        raise HTTPException(409, "Remote migration in progress")
    if not body.confirmed:
        raise HTTPException(400, "Explicit confirmation required")
    remote = _get_remote_or_404(rid)
    rec = load_state()["integrations"].get(iid)
    if not rec:
        raise HTTPException(404, "Instance not installed")
    advertise = remote.get("advertise_ip") or detect_host_ip(remote["host"])
    if not advertise:
        raise HTTPException(400, "Advertised address unavailable")
    payload = build_driver_payload(runtime_entry_for_record(rec), rec, advertise, int(rec["port"]))
    path = "/intg/drivers/" + urllib.parse.quote(payload["driver_id"], safe="")
    detail = remote_request(remote, "GET", path, timeout=10)
    detail.raise_for_status()
    current = detail.json()
    if str(current.get("driver_type") or "").upper() != "EXTERNAL":
        raise HTTPException(409, "Only external registrations can be repaired")
    if str(current.get("driver_url") or "") != body.observed_url:
        raise HTTPException(409, "Registration changed; refresh the matrix")
    response = remote_request(remote, "PATCH", path, json_body={"driver_url":payload["driver_url"]}, timeout=15)
    response.raise_for_status()
    verified = remote_request(remote, "GET", path, timeout=10)
    verified.raise_for_status()
    if verified.json().get("driver_url") != payload["driver_url"]:
        raise HTTPException(502, "Remote did not confirm the requested URL")
    with _remote_drivers_lock:
        _remote_drivers_cache.pop(rid, None)
    record_event("register", iid, "Repaired external driver URL without deleting entities")
    return {"ok":True,"driver_url":payload["driver_url"]}


@app.delete("/api/remotes/{rid}/drivers/{driver_id}", dependencies=[Depends(require_token)])
def api_remotes_unregister(rid: str, driver_id: str) -> dict[str, str]:
    if _migration_lock.locked():
        raise HTTPException(409, "Remote migration in progress")
    remote = _get_remote_or_404(rid)
    try:
        r = remote_request(remote, "DELETE", f"/intg/drivers/{driver_id}", timeout=15.0)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Could not reach remote: {exc}")
    if r.status_code in (200, 204):
        with _remote_drivers_lock:
            _remote_drivers_cache.pop(rid, None)
        record_event("register", None, f"unregistered {driver_id} from {remote.get('name', rid)}")
        return {"status": "unregistered", "driver_id": driver_id}
    raise HTTPException(502, f"Remote returned {r.status_code}")


# ---- comprehensive health overview ------------------------------------------


def _read_proc_stat_cpu() -> tuple[int, int] | None:
    try:
        fields = Path("/proc/stat").read_text().splitlines()[0].split()[1:]
        values = [int(v) for v in fields]
        idle = values[3] + (values[4] if len(values) > 4 else 0)
        return sum(values), idle
    except Exception:
        return None


def _host_cpu_percent() -> float | None:
    global _host_cpu_sample
    current = _read_proc_stat_cpu()
    if current is None:
        return None
    with _host_cpu_lock:
        previous = _host_cpu_sample
        _host_cpu_sample = current
    if previous is None:
        return None
    total_delta = current[0] - previous[0]
    idle_delta = current[1] - previous[1]
    if total_delta <= 0:
        return None
    return round(max(0.0, min(100.0, (1.0 - idle_delta / total_delta) * 100.0)), 1)


def _host_memory() -> dict[str, Any]:
    out: dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, value = line.split(":", 1)
            out[key] = int(value.strip().split()[0]) * 1024
    except Exception:
        pass
    total = out.get("MemTotal", 0)
    available = out.get("MemAvailable", out.get("MemFree", 0))
    used = max(0, total - available)
    swap_total = out.get("SwapTotal", 0)
    swap_free = out.get("SwapFree", 0)
    return {
        "total": total, "used": used, "available": available,
        "percent": round(used / total * 100.0, 1) if total else None,
        "swap_total": swap_total, "swap_used": max(0, swap_total - swap_free),
    }


def _host_uptime() -> float | None:
    try:
        return float(Path("/proc/uptime").read_text().split()[0])
    except Exception:
        return None


def _process_memory() -> int | None:
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    except Exception:
        pass
    return None


def _managed_docker_health() -> dict[str, Any]:
    records = load_state().get("integrations", {})
    cached = api_stats() if docker_available() else {}
    containers: list[dict[str, Any]] = []
    totals = {"cpu_pct": 0.0, "mem_used": 0, "mem_limit": 0, "pids": 0, "restarts": 0}
    states: dict[str, int] = {}
    healthy = unhealthy = unknown = 0
    for iid, rec in records.items():
        stat = cached.get(iid, {})
        status = stat.get("status") or rec.get("status") or "unknown"
        health_state = stat.get("health") or ("unknown" if status == "running" else "not-running")
        states[status] = states.get(status, 0) + 1
        if health_state in ("healthy", "responding"):
            healthy += 1
        elif health_state in ("unhealthy", "unreachable"):
            unhealthy += 1
        else:
            unknown += 1
        cpu = float(stat.get("cpu_pct") or 0)
        mem = int(stat.get("mem_used") or 0)
        limit = int(stat.get("mem_limit") or 0)
        pids = int(stat.get("pids") or 0)
        restarts = int(stat.get("restart_count") or rec.get("restart_count") or 0)
        totals["cpu_pct"] += cpu; totals["mem_used"] += mem; totals["mem_limit"] += limit
        totals["pids"] += pids; totals["restarts"] += restarts
        containers.append({
            "id": iid, "name": rec.get("label") or rec.get("name") or iid,
            "status": status, "health": health_state, "cpu_pct": cpu,
            "mem_used": mem, "mem_limit": limit, "pids": pids,
            "restarts": restarts, "port": rec.get("port"),
            "started_at": stat.get("started_at"),
        })
    totals["cpu_pct"] = round(totals["cpu_pct"], 1)
    return {
        "available": docker_available(), "managed_count": len(records),
        "states": states, "healthy": healthy, "unhealthy": unhealthy, "unknown": unknown,
        "totals": totals, "containers": containers,
    }


def _remote_health_overview() -> list[dict[str, Any]]:
    remote_data = load_remotes()
    items = list(remote_data.get("remotes", {}).items())
    active = remote_data.get("active")
    if not items:
        return []

    def check(item: tuple[str, dict[str, Any]]) -> dict[str, Any]:
        rid, remote = item
        started = time.perf_counter()
        reachable = False; status_code = None; drivers = 0; error = None
        try:
            response = remote_request(remote, "GET", "/intg/drivers?limit=100&page=1", timeout=3.0)
            status_code = response.status_code
            reachable = response.status_code < 400
            if reachable:
                try:
                    drivers = int(response.headers.get("Pagination-Count", len(response.json() or [])))
                except Exception:
                    drivers = 0
        except Exception as exc:
            error = str(exc)
        latency = round((time.perf_counter() - started) * 1000)
        return {
            "id": rid, "name": remote.get("name") or rid,
            "address": f"{remote.get('scheme', 'http')}://{remote.get('host')}:{remote.get('port')}",
            "reachable": reachable, "latency_ms": latency, "status_code": status_code,
            "drivers": drivers, "active": rid == active,
            "auth": "API key" if remote.get("api_key") else "PIN",
            "error": error,
        }

    import concurrent.futures as cf
    with cf.ThreadPoolExecutor(max_workers=min(8, len(items))) as executor:
        return list(executor.map(check, items))


@app.get("/api/health/overview", dependencies=[Depends(require_token)])
def api_health_overview() -> dict[str, Any]:
    disk = shutil.disk_usage(DATA_DIR)
    try:
        load1, load5, load15 = os.getloadavg()
    except (AttributeError, OSError):
        load1 = load5 = load15 = None
    registry_ok = True
    registry_version = None
    try:
        registry = fetch_registry()
        registry_version = registry.get("version")
    except Exception:
        registry_ok = False
    docker = _managed_docker_health()
    remotes = _remote_health_overview()
    uptime = max(0.0, time.time() - PROCESS_STARTED_AT)
    installer_mem = _process_memory()
    running_jobs = sum(1 for j in JOBS.values() if j.status == "running")
    failed_jobs = sum(1 for j in JOBS.values() if j.status == "failed")
    recent_errors = len([e for e in load_events(100) if e.get("kind") == "error"])
    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "host": {
            "hostname": socket.gethostname(), "platform": platform.platform(),
            "architecture": platform.machine(), "cpu_count": os.cpu_count(),
            "cpu_pct": _host_cpu_percent(), "load": [load1, load5, load15],
            "memory": _host_memory(), "uptime_seconds": _host_uptime(),
            "disk": {"path": str(DATA_DIR), "total": disk.total, "used": disk.used, "free": disk.free,
                     "percent": round(disk.used / disk.total * 100.0, 1) if disk.total else None},
        },
        "docker": docker,
        "remotes": remotes,
        "installer": {
            "status": "healthy" if docker.get("available") and registry_ok else "degraded",
            "version": app.version, "build": current_commit().get("short"),
            "uptime_seconds": uptime, "memory_rss": installer_mem,
            "threads": threading.active_count(), "active_jobs": running_jobs,
            "failed_jobs": failed_jobs, "recent_errors": recent_errors,
            "registry_ok": registry_ok, "registry_version": registry_version,
            "registry_commit": registry_commit(), "health_probe": health_probe_on(),
            "token_required": bool(token_val()), "service_unit": service_unit_val(),
            "bind": f"{os.environ.get('UC_INSTALLER_HOST', '0.0.0.0')}:{os.environ.get('UC_INSTALLER_PORT', '8900')}",
            "data_dir": str(DATA_DIR),
        },
    }


# ---- diagnostics, settings portability, registration preflight --------------


def _tcp_reachable(host: str, port: int, timeout: float = 1.5) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except Exception:
        return False


@app.get("/api/remotes/{rid}/registration-preflight/{instance_id}", dependencies=[Depends(require_token)])
def api_registration_preflight(rid: str, instance_id: str) -> dict[str, Any]:
    remote = _get_remote_or_404(rid)
    rec = load_state()["integrations"].get(instance_id)
    if not rec:
        raise HTTPException(404, "Instance is not installed")
    entry = runtime_entry_for_record(rec)
    advertise = remote.get("advertise_ip") or detect_host_ip(remote["host"])
    payload = build_driver_payload(entry, rec, advertise or "0.0.0.0", int(rec.get("port") or 0))
    issues: list[dict[str, Any]] = []
    reachable = True
    drivers: list[dict[str, Any]] = []
    try:
        drivers = remote_all_drivers(remote)
    except Exception as exc:
        reachable = False
        issues.append({"code": "remote_unreachable", "severity": "error", "message": f"Remote unreachable: {exc}"})
    if rec.get("status") not in (None, "running"):
        issues.append({"code": "integration_stopped", "severity": "error", "message": "Integration is not running"})
    if not advertise:
        issues.append({"code": "advertise_ip_missing", "severity": "error", "message": "Advertise IP could not be determined"})
    if advertise and not _tcp_reachable(advertise, int(rec.get("port") or 0)):
        issues.append({"code": "port_unreachable", "severity": "warning", "message": f"Integration port {rec.get('port')} is not reachable on {advertise}"})
    same_id = next((d for d in drivers if d.get("driver_id") == payload["driver_id"]), None)
    same_url = next((d for d in drivers if d.get("driver_url") == payload["driver_url"]), None)
    if same_id:
        same_id_url = str(same_id.get("driver_url") or "")
        if str(same_id.get("driver_type") or "").upper() != "EXTERNAL" or same_id_url != payload["driver_url"]:
            issues.append({
                "code": "driver_url_stale",
                "severity": "error",
                "message": "Driver ID conflicts with an existing registration. Use an isolated target or explicitly repair an external URL; no automatic deletion.",
                "driver": same_id,
            })
        else:
            issues.append({"code": "driver_id_exists", "severity": "warning", "message": "Driver ID is already registered", "driver": same_id})
    if same_url and not same_id:
        issues.append({"code": "driver_url_exists", "severity": "warning", "message": "The same driver URL is already registered", "driver": same_url})
    return {"ok": reachable and not any(i["severity"] == "error" for i in issues), "reachable": reachable,
            "driver_id": payload["driver_id"], "driver_url": payload["driver_url"], "issues": issues}


@app.get("/api/diagnostics", dependencies=[Depends(require_token)])
def api_diagnostics() -> dict[str, Any]:
    docker_version = None
    disk = shutil.disk_usage(DATA_DIR)
    try:
        docker_version = get_docker().version().get("Version")
    except Exception:
        pass
    remotes = load_remotes()
    remote_summary = []
    for rid, r in remotes.get("remotes", {}).items():
        ok = False
        try:
            ok = remote_request(r, "GET", "/intg/drivers?limit=1", timeout=2.0).status_code < 400
        except Exception:
            pass
        remote_summary.append({"id": rid, "name": r.get("name"), "reachable": ok})
    recent_errors = [e for e in load_events(200) if e.get("kind") == "error"][:20]
    return {
        "installer_version": app.version,
        "python_version": platform.python_version(),
        "docker_version": docker_version,
        "data_dir": str(DATA_DIR),
        "service_unit": service_unit_val(),
        "registry_url": registry_url_val(),
        "registry_commit": registry_commit(),
        "active_jobs": sum(1 for j in JOBS.values() if j.status == "running"),
        "installed_integrations": len(load_state().get("integrations", {})),
        "remotes": remote_summary,
        "disk": {"total": disk.total, "used": disk.used, "free": disk.free},
        "recent_errors": recent_errors,
    }


@app.get("/api/settings/export", dependencies=[Depends(require_token)])
def api_settings_export() -> dict[str, Any]:
    remotes = load_remotes()
    safe_remotes = []
    for r in remotes.get("remotes", {}).values():
        m = _mask(r)
        m.pop("has_pin", None); m.pop("has_api_key", None)
        safe_remotes.append(m)
    return {"version": 1, "settings": {k:v for k,v in load_settings().items() if k not in {"token", "github_token", "registry_api_key"}},
            "alerts": {"events": load_alert_settings().get("events", {})},
            "remotes": safe_remotes}


@app.post("/api/settings/import", dependencies=[Depends(require_token)])
def api_settings_import(body: SettingsImportBody) -> dict[str, Any]:
    payload = body.payload or {}
    settings = payload.get("settings") or {}
    allowed = {k:v for k,v in settings.items() if k in {"port_start","registry_url","update_repo","update_branch","update_service","health_probe"}}
    save_settings(allowed)
    alerts = payload.get("alerts") or {}
    if isinstance(alerts.get("events"), dict):
        cur = load_alert_settings(); save_alert_settings(cur.get("webhook", ""), alerts["events"])
    record_event("state", None, "settings imported")
    return {"ok": True, "imported": list(allowed)}


@app.post("/api/service/restart", dependencies=[Depends(require_token)])
def api_service_restart() -> dict[str, Any]:
    if not _can_restart_service():
        raise HTTPException(409, f"Service restart is not available; restart {service_unit_val()} manually")
    record_event("state", None, f"installer service restart requested: {service_unit_val()}")
    subprocess.Popen(["systemd-run", "--no-block", "--collect", "systemctl", "restart", service_unit_val()],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return {"ok": True, "service": service_unit_val()}


@app.put("/api/instances/{instance_id}/update-policy", dependencies=[Depends(require_token)])
def api_update_policy(instance_id: str, body: UpdatePolicyBody) -> dict[str, Any]:
    if body.mode not in {"off", "notify", "stable", "prerelease", "scheduled"}:
        raise HTTPException(400, "Invalid update policy")
    if body.mode == "scheduled" and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d-([01]\d|2[0-3]):[0-5]\d", body.maintenance_window.strip()):
        raise HTTPException(400, "Maintenance window must be HH:MM-HH:MM")
    with _state_lock:
        state = load_state(); rec = state.get("integrations", {}).get(instance_id)
        if not rec: raise HTTPException(404, "Instance is not installed")
        rec["inherit_update_policy"] = False
        rec["update_policy"] = {"mode": body.mode, "delay_days": max(0, int(body.delay_days)),
                                "maintenance_window": body.maintenance_window.strip()}
        rec["auto_update"] = body.mode in {"stable", "prerelease", "scheduled"}
        save_state(state)
    record_event("state", instance_id, f"update policy changed to {body.mode}")
    return rec["update_policy"]


# ---- events, backup, maintenance -------------------------------------------


@app.get("/api/events", dependencies=[Depends(require_token)])
def api_events(limit: int = 100) -> dict[str, Any]:
    return {"events": load_events(limit)}


@app.get("/api/backup", dependencies=[Depends(require_token)])
def api_backup():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        if STATE_FILE.exists():
            tar.add(str(STATE_FILE), arcname="state.json")
        if CONFIG_DIR.exists():
            tar.add(str(CONFIG_DIR), arcname="config")
        if RUNTIME_DATA_DIR.exists():
            tar.add(str(RUNTIME_DATA_DIR), arcname="integration-data")
    buf.seek(0)
    fn = "uc-installer-backup-" + datetime.now().strftime("%Y%m%d-%H%M%S") + ".tar.gz"
    return StreamingResponse(
        buf, media_type="application/gzip",
        headers={"Content-Disposition": f'attachment; filename="{fn}"'},
    )


@app.post("/api/restore", dependencies=[Depends(require_token)])
async def api_restore(file: UploadFile = File(...)) -> dict[str, Any]:
    data = await file.read()
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tar:
            _safe_extract(tar, DATA_DIR, only="state.json")
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tar:
            _safe_extract(tar, DATA_DIR, only="config")
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tar:
            _safe_extract(tar, DATA_DIR, only="integration-data")
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"Invalid backup archive: {exc}")
    record_event("state", None, "restored config, integration data, and state from backup")
    return {"status": "restored", "note": "Rebuild instances to recreate their containers."}


@app.get("/api/instances/{instance_id}/backup", dependencies=[Depends(require_token)])
def api_instance_backup(instance_id: str):
    rec = load_state()["integrations"].get(instance_id)
    if rec is None:
        raise HTTPException(404, "Instance is not installed")
    cfg = CONFIG_DIR / instance_id
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        meta = json.dumps(rec, indent=2).encode()
        ti = tarfile.TarInfo(f"{instance_id}/instance.json"); ti.size = len(meta)
        tar.addfile(ti, io.BytesIO(meta))
        if cfg.exists():
            tar.add(str(cfg), arcname=f"{instance_id}/config")
        runtime_data = RUNTIME_DATA_DIR / instance_id
        if runtime_data.exists():
            tar.add(str(runtime_data), arcname=f"{instance_id}/integration-data")
    buf.seek(0)
    fn = f"{instance_id}-backup-" + datetime.now().strftime("%Y%m%d-%H%M%S") + ".tar.gz"
    return StreamingResponse(
        buf, media_type="application/gzip",
        headers={"Content-Disposition": f'attachment; filename="{fn}"'},
    )


@app.post("/api/instances/{instance_id}/restore", dependencies=[Depends(require_token)])
async def api_instance_restore(instance_id: str, file: UploadFile = File(...)) -> dict[str, Any]:
    if instance_id not in load_state()["integrations"]:
        raise HTTPException(404, "Instance is not installed")
    data = await file.read()
    destinations = {
        "config": CONFIG_DIR / instance_id,
        "integration-data": RUNTIME_DATA_DIR / instance_id,
    }
    for dest in destinations.values():
        dest.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tar:
            for section, dest in destinations.items():
                base = dest.resolve()
                marker = section + "/"
                for member in tar.getmembers():
                    if marker not in member.name:
                        continue
                    rel = member.name.split(marker, 1)[1]
                    if not rel:
                        continue
                    target = (dest / rel).resolve()
                    if not str(target).startswith(str(base)):
                        continue
                    original_name = member.name
                    try:
                        member.name = rel
                        tar.extract(member, dest)
                    finally:
                        member.name = original_name
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"Invalid backup archive: {exc}")
    record_event("state", instance_id, "restored instance config and integration data from backup")
    return {"status": "restored", "note": "Restart or rebuild the instance to apply."}



class ReconcileOptions(BaseModel):
    adopt: bool = True
    remove_stale: bool = False
    restart_stopped: bool = False


class PruneOptions(BaseModel):
    unused_local: bool = True
    dangling: bool = True
    build_cache: bool = False

@app.post("/api/maintenance/prune", dependencies=[Depends(require_token)])
def api_prune(options: PruneOptions | None = None) -> dict[str, Any]:
    options = options or PruneOptions()
    if not docker_available():
        raise HTTPException(503, "Docker is not available")
    client = get_docker()
    in_use = {rec.get("image") for rec in load_state()["integrations"].values()}
    removed: list[str] = []
    reclaimed = 0
    if options.unused_local:
        try:
            for img in client.images.list():
                tags = img.tags or []
                local = [t for t in tags if t.startswith("uc-local/")]
                if local and not any(t in in_use or t.startswith("uc-rollback/") for t in tags):
                    try:
                        client.images.remove(img.id, force=True)
                        removed.extend(local)
                    except Exception:  # noqa: BLE001
                        pass
        except Exception:  # noqa: BLE001
            pass
    if options.dangling:
        try:
            reclaimed += int((client.images.prune(filters={"dangling": True}) or {}).get("SpaceReclaimed", 0))
        except Exception:  # noqa: BLE001
            pass
    if options.build_cache:
        try:
            reclaimed += int((client.api.prune_builds() or {}).get("SpaceReclaimed", 0))
        except Exception:  # noqa: BLE001
            pass
    record_event("state", None, f"pruned {len(removed)} build image(s), reclaimed {reclaimed} bytes")
    return {"removed": removed, "space_reclaimed": reclaimed}


@app.post("/api/maintenance/reconcile", dependencies=[Depends(require_token)])
def api_reconcile(options: ReconcileOptions | None = None) -> dict[str, Any]:
    options = options or ReconcileOptions()
    before = set(load_state()["integrations"])
    if options.adopt:
        reconcile_state()
    state = load_state()
    adopted = len(set(state["integrations"]) - before)
    stale_removed = 0
    started = 0
    try:
        client = get_docker()
        existing = {c.name: c for c in client.containers.list(all=True, filters={"label": f"{LABEL_MANAGED}=managed"})}
        if options.remove_stale:
            for iid in list(state["integrations"]):
                if iid not in existing:
                    state["integrations"].pop(iid, None)
                    stale_removed += 1
            if stale_removed:
                save_state(state)
        if options.restart_stopped:
            for iid, container in existing.items():
                if iid in state["integrations"] and container.status != "running":
                    try:
                        container.start()
                        started += 1
                    except Exception:  # noqa: BLE001
                        pass
    except Exception:  # noqa: BLE001
        pass
    record_event("state", None, f"reconciled containers: {adopted} adopted, {stale_removed} stale removed, {started} started")
    return {"status": "ok", "adopted": adopted, "stale_removed": stale_removed, "started": started}


@app.get("/api/installer/logs", dependencies=[Depends(require_token)])
def api_installer_logs(lines: int = 500) -> dict[str, str]:
    """The installer's own service logs (journalctl)."""
    unit = service_unit_val()
    if not shutil.which("journalctl"):
        return {"logs": "journalctl is not available on this host — the installer's "
                        "logs live wherever its process output is captured "
                        f"(e.g. `docker logs`, or the console if run manually).",
                "source": "none"}
    try:
        p = subprocess.run(
            ["journalctl", "-u", unit, "--no-pager", "-n", str(max(1, min(lines, 5000)))],
            capture_output=True, text=True, timeout=15,
        )
        out = (p.stdout or "") + (p.stderr or "")
        if not out.strip():
            out = f"(no journal entries for unit '{unit}')"
        return {"logs": out, "source": "journalctl", "unit": unit}
    except Exception as exc:  # noqa: BLE001
        return {"logs": f"Could not read the journal: {exc}", "source": "error"}


@app.get("/api/installer/logs/stream", dependencies=[Depends(require_token)])
def api_installer_logs_stream(lines: int = 200):
    unit = service_unit_val()
    if not shutil.which("journalctl"):
        def unavailable():
            yield "data: journalctl is not available on this host\n\n"
        return StreamingResponse(unavailable(), media_type="text/event-stream")

    def gen():
        proc = subprocess.Popen(
            ["journalctl", "-u", unit, "--no-pager", "-n", str(max(1, min(lines, 2000))), "-f"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        try:
            for line in proc.stdout:  # type: ignore[union-attr]
                yield f"data: {line.rstrip()}\n\n"
        except Exception:  # noqa: BLE001
            return
        finally:
            proc.terminate()

    return StreamingResponse(gen(), media_type="text/event-stream")


@app.post("/api/install-archive", dependencies=[Depends(require_token)])
async def api_install_archive(file: UploadFile = File(...)) -> dict[str, str]:
    if not docker_available():
        raise HTTPException(503, "Docker is not available")
    data = await file.read()
    job = new_job("archive-install", file.filename or "archive")
    threading.Thread(target=do_install_archive, args=(data, file.filename or "archive.tar.gz", job),
                     daemon=True).start()
    return {"job_id": job.id}


# ---- notification settings + monitor ---------------------------------------

_alert_state: dict[str, str] = {}
_notified_updates: set[tuple[str, str]] = set()
_autoupdate_inflight: set[str] = set()
_autoupdate_retry_after: dict[str, float] = {}


def _auto_update_instance(iid: str, target: str) -> None:
    job = None
    if _migration_lock.locked():
        _autoupdate_inflight.discard(iid)
        return
    try:
        with _allocation_lock:
            rec = load_state()["integrations"].get(iid)
            if not rec:
                return
            upd = compute_update(rec)
            if not update_due(update_policy(rec), upd) or upd.get("latest_version") != target:
                return
            container = _container_for(iid)
            if container is None or container.status != "running":
                return
            if _management_settings()["staged_rollouts"]:
                siblings = [x for x in load_state()["integrations"].values() if x.get("integration_id") == rec.get("integration_id") and x["id"] != iid]
                with _jobs_lock:
                    if any(j.status == "running" and any(x["id"] == j.integration_id for x in siblings) for j in JOBS.values()):
                        return
                if any(time.monotonic() < _autoupdate_retry_after.get(x["id"], 0) for x in siblings):
                    return
            if not _activity_update_allowed(rec):
                return
            job = new_job("auto-update", iid, int(rec["port"]))
        record_event("update", iid, f"auto-updating {rec.get('label', iid)} to {target}")
        do_rebuild(rec, job, version=target)
    except Exception as exc:
        if job is not None:
            job.finish("error", f"ERROR: {exc}")
        record_event("error", iid, f"auto-update failed: {exc}")
    finally:
        if job is not None and job.status == "error":
            _autoupdate_retry_after[iid] = time.monotonic() + 1800
        else:
            _autoupdate_retry_after.pop(iid, None)
        _autoupdate_inflight.discard(iid)

class AlertSettingsBody(BaseModel):
    webhook: str = ""
    events: dict[str, bool] = {}


class SetupBody(BaseModel):
    port_start: int | None = None
    registry_url: str | None = None
    github_token: str | None = None
    registry_api_key: str | None = None
    update_repo: str | None = None
    update_branch: str | None = None
    update_service: str | None = None
    health_probe: bool | None = None
    dev_builds: bool | None = None
    token: str | None = None
    webhook: str | None = None
    events: dict[str, bool] | None = None
    complete: bool = True


@app.get("/api/setup", dependencies=[Depends(require_token)])
def api_get_setup() -> dict[str, Any]:
    s = load_settings()
    a = load_alert_settings()
    return {
        "setup_complete": s["setup_complete"],
        "port_start": s["port_start"],
        "registry_url": s["registry_url"],
        "github_token_configured": bool(s.get("github_token")),
        "registry_api_key_configured": bool(s.get("registry_api_key")),
        "update_repo": s["update_repo"],
        "update_branch": s["update_branch"],
        "update_service": s["update_service"],
        "health_probe": s["health_probe"],
        "dev_builds": bool(s.get("dev_builds", False)),
        "token": s.get("token", ""),
        "webhook": a["webhook"],
        "events": a["events"],
        "categories": NOTIFY_CATEGORIES,
        # read-only, set at install time (env / systemd unit)
        "bind_host": os.environ.get("UC_INSTALLER_HOST", "0.0.0.0"),
        "bind_port": int(os.environ.get("UC_INSTALLER_PORT", "8900")),
        "data_dir": str(DATA_DIR),
    }


@app.post("/api/setup", dependencies=[Depends(require_token)])
def api_post_setup(body: SetupBody) -> dict[str, Any]:
    patch: dict[str, Any] = {"setup_complete": bool(body.complete)}
    if body.port_start:
        patch["port_start"] = int(body.port_start)
    for field in ("registry_url", "update_repo", "update_branch", "update_service", "token", "github_token", "registry_api_key"):
        val = getattr(body, field)
        if val is not None:
            patch[field] = val.strip()
    if body.health_probe is not None:
        patch["health_probe"] = bool(body.health_probe)
    if body.dev_builds is not None:
        patch["dev_builds"] = bool(body.dev_builds)
    s = save_settings(patch)
    if any(k in patch for k in ("update_repo", "update_branch", "dev_builds", "github_token")):
        with _self_update_cache_lock:
            _self_update_cache.clear()
    if any(k in patch for k in ("registry_url", "registry_api_key", "github_token")):
        global _registry_fetched
        _registry_fetched = 0
        with _versions_lock:
            _versions_cache.clear()
    if body.webhook is not None or body.events is not None:
        cur = load_alert_settings()
        save_alert_settings(
            body.webhook if body.webhook is not None else cur["webhook"],
            body.events if body.events is not None else cur["events"],
        )
    record_event("state", None, "installer settings changed")
    return {"setup_complete": s["setup_complete"], "port_start": s["port_start"]}


@app.get("/api/settings/alerts", dependencies=[Depends(require_token)])
def api_get_alerts() -> dict[str, Any]:
    s = load_alert_settings()
    return {"webhook": s["webhook"], "events": s["events"], "categories": NOTIFY_CATEGORIES}


@app.put("/api/settings/alerts", dependencies=[Depends(require_token)])
def api_put_alerts(body: AlertSettingsBody) -> dict[str, Any]:
    result = save_alert_settings(body.webhook, body.events)
    record_event("state", None, "notification settings changed")
    return result


@app.post("/api/settings/alerts/test", dependencies=[Depends(require_token)])
def api_test_alert() -> dict[str, str]:
    if not load_alert_settings()["webhook"]:
        raise HTTPException(400, "Set and save a webhook URL first")
    if not _fire_webhook("Test notification from UC External Integration Installer."):
        raise HTTPException(502, "Failed to send — check the webhook URL")
    return {"status": "sent"}


def _alert_monitor() -> None:
    tick = 0
    while True:
        try:
            state = load_state()["integrations"]
            # health transitions every 60s
            for iid, rec in state.items():
                c = _container_for(iid)
                if c is None:
                    continue
                cur = (_probe_health(c, rec.get("port")) or "running") if c.status == "running" else c.status
                prev = _alert_state.get(iid)
                bad = cur in ("unreachable", "exited", "dead")
                was_bad = prev in ("unreachable", "exited", "dead")
                if bad and not was_bad and prev is not None:
                    record_event("alert", iid, f"{rec.get('label', iid)} is {cur}")
                _alert_state[iid] = cur
            # Check every five minutes; registry TTL also five minutes.
            if tick % 5 == 0:
                try:
                    _record_metrics()
                    _scheduled_backup()
                except Exception:
                    pass
                for iid, rec in state.items():
                    try:
                        upd = compute_update(rec)
                    except Exception:  # noqa: BLE001
                        continue
                    if upd.get("update_available"):
                        target = upd.get("latest_version")
                        policy = update_policy(rec)
                        if update_due(policy, upd) and target and iid not in _autoupdate_inflight and time.monotonic() >= _autoupdate_retry_after.get(iid, 0):
                            container = _container_for(iid)
                            if container is None or container.status != "running":
                                continue
                            _autoupdate_inflight.add(iid)
                            threading.Thread(target=_auto_update_instance,
                                             args=(iid, target), daemon=True).start()
                        elif policy.get("mode") == "notify" and (iid, target) not in _notified_updates:
                            _notified_updates.add((iid, target))
                            record_event("update", iid,
                                         f"update available for {rec.get('label', iid)}: "
                                         f"{target} (installed {upd.get('installed_version')})")
                    else:
                        _notified_updates.difference_update({x for x in _notified_updates if x[0] == iid})
        except Exception:  # noqa: BLE001
            pass
        tick += 1
        time.sleep(60)


# ---- static frontend -------------------------------------------------------

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")



# ---- Native-to-external entity migration -----------------------------------
# Never delete the source driver. Apply only documented Core API configuration
# patches, preserving a private backup and write-ahead recovery journal.
import hashlib
from urllib.parse import quote as _migration_quote

_migration_lock = threading.Lock()
MIGRATION_DIR = DATA_DIR / "migrations"


def _migration_path(value):
    return _migration_quote(str(value), safe="")


def _migration_get(remote, path):
    response = remote_request(remote, "GET", path, timeout=30)
    response.raise_for_status()
    return response.json()


def _migration_list(remote, path, paginated=True):
    if not paginated:
        data = _migration_get(remote, path)
        if not isinstance(data, list):
            raise RuntimeError(f"Expected list from {path}")
        return data
    result = []
    for page in range(1, 101):
        response = remote_request(remote, "GET", f"{path}{'&' if '?' in path else '?'}limit=100&page={page}", timeout=30)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, list):
            raise RuntimeError(f"Expected list from {path}")
        result.extend(data)
        total = response.headers.get("Pagination-Count")
        if total is not None and len(result) >= int(total):
            return result
        if not data or (total is None and len(data) < 100):
            if total is not None and len(result) != int(total):
                raise RuntimeError(f"Incomplete pagination at {path}")
            return result
    raise RuntimeError(f"Pagination safety limit exceeded at {path}")


def _migration_entities(remote):
    return _migration_list(remote, "/entities")


def _migration_inventory(remote):
    drivers = {d["driver_id"]: d for d in _migration_list(remote, "/intg/drivers")}
    instances = _migration_list(remote, "/intg/instances")
    entities = _migration_entities(remote)
    out = []
    for instance in instances:
        iid = instance["integration_id"]
        driver = drivers.get(instance["driver_id"], {})
        out.append({"integration_id": iid, "driver_id": instance["driver_id"],
                    "driver_type": driver.get("driver_type", "UNKNOWN"),
                    "name": instance.get("name", iid),
                    "entities": [{"entity_id": e["entity_id"], "entity_type": e.get("entity_type"),
                                  "name": e.get("name"), "features": e.get("features", []),
                                  "device_class": e.get("device_class")}
                                 for e in entities if e.get("integration_id") == iid]})
    return out


def _migration_replace(value, mapping):
    """Replace exact identifiers, never substrings or command IDs."""
    if isinstance(value, str):
        return mapping.get(value, value)
    if isinstance(value, list):
        return [_migration_replace(x, mapping) for x in value]
    if isinstance(value, dict):
        result = {}
        for key, child in value.items():
            dest = mapping.get(key, key)
            if dest in result:
                raise ValueError(f"Reference key collision: {dest}")
            result[dest] = _migration_replace(child, mapping)
        return result
    return value


def _migration_hits(value, ids):
    """Locate exact references and potential embedded references conservatively."""
    if isinstance(value, str):
        return {x for x in ids if x == value or (x in value and
                re.search(r"(?<![a-zA-Z0-9_.-])" + re.escape(x) + r"(?![a-zA-Z0-9_.-])", value))}
    if isinstance(value, list):
        return set().union(*(_migration_hits(x, ids) for x in value)) if value else set()
    if isinstance(value, dict):
        return _migration_hits(list(value.keys()) + list(value.values()), ids)
    return set()


def _migration_compatible(old, new):
    return (old.get("entity_type") == new.get("entity_type") and
            set(old.get("features") or []).issubset(new.get("features") or []))


def _migration_suggest(source, target):
    def names(e):
        name = e.get("name") or {}
        return {str(v).strip().casefold() for v in (name.values() if isinstance(name, dict) else [name])}
    def suffix(e, instance):
        eid = e["entity_id"]
        prefix = instance["integration_id"] + "."
        return eid[len(prefix):] if eid.startswith(prefix) else eid
    result = {}
    for old in source["entities"]:
        candidates = [e for e in target["entities"] if _migration_compatible(old, e)]
        exact = [e for e in candidates if suffix(e, target) == suffix(old, source)]
        matches = exact or [e for e in candidates if names(old) & names(e)]
        if len(matches) == 1:
            result[old["entity_id"]] = matches[0]["entity_id"]
    # No automatic many-to-one mapping.
    return {k: v for k, v in result.items() if list(result.values()).count(v) == 1}


def _migration_option_payload(data, kind):
    options = data.get("options") or {}
    fields = ("sequences", "touch_slider", "voice_assistant") if kind == "activity" else ("sequence",)
    result = {k: options[k] for k in fields if k in options}
    if "included_entities" in options:
        result["entity_ids"] = [x["entity_id"] if isinstance(x, dict) else x
                                for x in options["included_entities"]]
    elif "entity_ids" in options:
        result["entity_ids"] = options["entity_ids"]
    return {"options": result}


def _migration_read_payload(remote, operation):
    value = _migration_get(remote, operation["path"])
    kind = operation["kind"]
    if kind in ("activity", "macro"):
        payload = _migration_option_payload(value, kind)
        return {"options": {k: payload["options"].get(k) for k in operation["before"]["options"]}}
    if kind == "buttons":
        return value
    if kind == "activity_group":
        return {"activity_ids": [a["entity_id"] for a in value["activities"]]}
    return {k: value.get(k) for k in operation["before"]}


def _migration_plan(remote, source_id, target_id, mapping=None, scan_only=False):
    inventory = {x["integration_id"]: x for x in _migration_inventory(remote)}
    source, target = inventory.get(source_id), inventory.get(target_id)
    if not source or (not scan_only and (not target or source_id == target_id)):
        raise ValueError("Select a source and, for migration, a distinct target integration instance")
    if not scan_only and (source["driver_type"].upper() not in ("LOCAL", "CUSTOM") or target["driver_type"].upper() != "EXTERNAL"):
        raise ValueError("Source must be on the Remote and target must be an external driver")
    originals = {e["entity_id"]: e for e in source["entities"]}
    replacements = {e["entity_id"]: e for e in target["entities"]} if target else {}
    if not originals:
        raise ValueError("Source has no configured entities")
    mapping = {} if scan_only else (_migration_suggest(source, target) if mapping is None else mapping)
    mapping = {k: v for k, v in mapping.items() if v}
    if (set(mapping) - set(originals) or set(mapping.values()) - set(replacements)
            or len(set(mapping.values())) != len(mapping)):
        raise ValueError("Mapping must be one-to-one between the selected integrations")
    for old, new in mapping.items():
        if not _migration_compatible(originals[old], replacements[new]):
            raise ValueError(f"Incompatible entity type or missing features: {old} -> {new}")
    ids = set(originals)
    blockers = [] if scan_only else [f"Unmapped entity: {eid}" for eid in sorted(ids - set(mapping))]
    operations = []
    usage = []

    def add(path, label, before, kind="fields", method="PATCH", editable=True):
        hits = _migration_hits(before, ids)
        if not hits:
            return
        usage.append({"path": path, "label": label, "entities": sorted(hits)})
        if scan_only:
            return
        if not editable:
            blockers.append(f"Read-only references at {path}")
            return
        after = _migration_replace(before, mapping)
        if _migration_hits(after, ids):
            blockers.append(f"Unresolved or embedded references at {path}")
        if before != after:
            operations.append({"path": path, "label": label, "before": before,
                               "after": after, "kind": kind, "method": method})

    for profile in _migration_list(remote, "/profiles", False):
        base = "/profiles/" + _migration_path(profile["profile_id"])
        for page in _migration_list(remote, base + "/pages", False):
            add(base + "/pages/" + _migration_path(page["page_id"]), "Profile page",
                {"items": page.get("items", [])})
        for group in _migration_list(remote, base + "/groups", False):
            add(base + "/groups/" + _migration_path(group["group_id"]), "Profile group",
                {"entities": group.get("entities", [])})

    for plural, kind in (("activities", "activity"), ("macros", "macro"), ("remotes", "remote")):
        for summary in _migration_list(remote, "/" + plural):
            eid = summary["entity_id"]
            if eid in ids:
                continue
            path = "/" + plural + "/" + _migration_path(eid)
            detail = _migration_get(remote, path)
            opt = detail.get("options") or {}
            editable = opt.get("editable", True) is not False
            if kind in ("activity", "macro"):
                before = _migration_option_payload(detail, kind)
                add(path, kind.title() + " sequences and options", before, kind, editable=editable)
                unknown = {k: v for k, v in opt.items() if k not in (
                    "included_entities", "entity_ids", "sequence", "sequences", "touch_slider",
                    "voice_assistant", "button_mapping", "user_interface")}
                if _migration_hits(unknown, ids):
                    blockers.append(f"Unsupported option reference at {path}")
            elif _migration_hits({k:v for k,v in opt.items() if k not in ("button_mapping", "user_interface")}, ids):
                blockers.append(f"Unsupported remote entity option reference at {path}")
            if kind in ("activity", "remote"):
                add(path + "/buttons", kind.title() + " physical buttons",
                    _migration_get(remote, path + "/buttons"), "buttons", "POST", editable)
                ui = _migration_get(remote, path + "/ui")
                if not isinstance(ui, dict) or not isinstance(ui.get("pages", []), list):
                    raise RuntimeError(f"Unexpected UI response at {path}")
                for page in ui.get("pages", []):
                    add(path + "/ui/pages/" + _migration_path(page["page_id"]), kind.title() + " UI widgets",
                        {"items": page.get("items", [])}, editable=editable)
                if _migration_hits({k:v for k,v in ui.items() if k != "pages"}, ids):
                    blockers.append(f"Unsupported UI reference at {path}")

    # Other entity-defined options may be private driver configuration. Never
    # guess how to rewrite them; surface these as blockers instead.
    for entity in _migration_entities(remote):
        if entity["entity_id"] in ids or entity.get("entity_type") in ("activity", "macro", "remote"):
            continue
        if _migration_hits(entity.get("options", {}), ids):
            blockers.append(f"Reference in unsupported entity options: {entity['entity_id']}")
    for path in ("/cfg/voice_control", "/cfg/webview"):
        response = remote_request(remote, "GET", path, timeout=20)
        if response.status_code in (404, 405, 501):
            continue  # older firmware lacks the setting
        response.raise_for_status()
        if _migration_hits(response.json(), ids):
            blockers.append(f"Reference in global configuration: {path}")
    for group in _migration_list(remote, "/activity_groups"):
        path = "/activity_groups/" + _migration_path(group["group_id"])
        add(path, "Activity group membership", {"activity_ids":[a["entity_id"] for a in group.get("activities", [])]}, "activity_group")
        if _migration_hits({k:v for k,v in group.items() if k != "activities"}, ids):
            blockers.append(f"Unsupported reference in activity group {group.get('group_id')}")

    # Activity/macro included entity membership must contain both old and new
    # IDs while dependent button and UI references are being switched.
    staged, middle, final = [], [], []
    for op in operations:
        if op["kind"] not in ("activity", "macro"):
            middle.append(op)
            continue
        before, after = op["before"], op["after"]
        old_ids = before["options"].get("entity_ids")
        if old_ids is None:
            blockers.append(f"Missing included entity membership at {op['path']}")
            continue
        union = list(dict.fromkeys(old_ids + after["options"]["entity_ids"]))
        interim = {"options": {**before["options"], "entity_ids": union}}
        next_state = {"options": {**after["options"], "entity_ids": union}}
        if before != interim:
            staged.append({**op, "after": interim})
        if interim != next_state:
            middle.append({**op, "before": interim, "after": next_state})
        if next_state != after:
            final.append({**op, "before": next_state})
    operations = staged + middle + final
    plan = {"source": source_id, "target": target_id, "mapping": mapping,
            "usage": usage, "blockers": sorted(set(blockers)), "operations": operations}
    plan["digest"] = hashlib.sha256(json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return plan


def _migration_write_private(path, content):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path.with_suffix(path.suffix + ".tmp"), os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    path.with_suffix(path.suffix + ".tmp").replace(path)


def _migration_journal(path, data):
    _migration_write_private(path, json.dumps(data, indent=2).encode())


def _migration_backup(remote, destination):
    response = remote_request(remote, "POST", "/system/backup/export",
                              {"custom_integrations": True}, timeout=30)
    if response.status_code in (404, 405, 501):
        # Do not silently downgrade to a backup excluding custom integrations.
        raise RuntimeError("Firmware must support full backup export jobs including custom integrations")
    response.raise_for_status()
    backup_job = response.json()["job_id"]
    path = "/system/backup/jobs/" + _migration_path(backup_job)
    deadline = time.monotonic() + 900
    while time.monotonic() < deadline:
        status = _migration_get(remote, path)
        if status["state"] == "COMPLETED":
            archive = remote_request(remote, "GET", path + "/archive", timeout=180)
            archive.raise_for_status()
            if not archive.content:
                raise RuntimeError("Remote returned an empty backup")
            _migration_write_private(destination, archive.content)
            return
        if status["state"] != "RUNNING":
            raise RuntimeError("Remote backup failed")
        time.sleep(2)
    raise RuntimeError("Remote backup timed out")


def _migration_patch(remote, op, data):
    response = remote_request(remote, op["method"], op["path"], data, timeout=30)
    response.raise_for_status()


def _migration_run(remote, plan, job):
    folder = MIGRATION_DIR / job.id
    journal = folder / "journal.json"
    data = {"remote_id": remote["id"], "plan": plan, "status": "backing_up", "attempted": []}
    try:
        job.stage(5, "Backing up Remote")
        _migration_journal(journal, data)
        _migration_backup(remote, folder / "remote-backup.tar.gz")
        job.stage(20, "Validating configuration")
        latest = _migration_plan(remote, plan["source"], plan["target"], plan["mapping"])
        if latest["digest"] != plan["digest"] or latest["blockers"]:
            raise RuntimeError("Remote configuration changed since preview; generate a new plan")
        data["status"] = "applying"
        _migration_journal(journal, data)
        for i, op in enumerate(plan["operations"]):
            if _migration_read_payload(remote, op) != op["before"]:
                raise RuntimeError(f"Configuration changed at {op['path']}")
            data["attempted"].append(i)
            _migration_journal(journal, data)
            job.stage(25 + int(60 * i / max(1, len(plan["operations"]))), op["label"])
            _migration_patch(remote, op, op["after"])
            if _migration_read_payload(remote, op) != op["after"]:
                raise RuntimeError(f"Read-back verification failed at {op['path']}")
        job.stage(90, "Scanning remaining references")
        remaining = _migration_plan(remote, plan["source"], plan["target"], plan["mapping"])
        if remaining["usage"] or remaining["blockers"]:
            raise RuntimeError("Remaining references detected; migration not complete")
        data["status"] = "completed"
        _migration_journal(journal, data)
        job.finish("success", "Migration verified. Original integration retained; test the Remote before removing it.")
    except Exception as exc:
        failed = []
        for i in reversed(data["attempted"]):
            op = plan["operations"][i]
            try:
                current = _migration_read_payload(remote, op)
                if current == op["before"]:
                    continue
                if current != op["after"]:
                    raise RuntimeError("Configuration no longer matches journal")
                _migration_patch(remote, op, op["before"])
                if _migration_read_payload(remote, op) != op["before"]:
                    raise RuntimeError("Rollback verification failed")
            except Exception:
                failed.append(op["path"])
        data["status"] = "recovery_required" if failed else "rolled_back"
        data["rollback_failures"] = failed
        _migration_journal(journal, data)
        job.finish("error", f"Migration failed: {exc}. " +
                   ("Manual recovery required; use saved Remote backup." if failed else "Changes rolled back."))
    finally:
        _migration_lock.release()


class MigrationBody(BaseModel):
    source: str
    target: str
    mapping: dict[str, str] | None = None
    digest: str | None = None
    confirmed: bool = False


@app.get("/api/remotes/{rid}/migration/inventory", dependencies=[Depends(require_token)])
def api_migration_inventory(rid: str):
    try:
        return _migration_inventory(_get_remote_or_404(rid))
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(502, f"Could not read Remote inventory: {exc}")


@app.get("/api/remotes/{rid}/dependencies/{iid}", dependencies=[Depends(require_token)])
def api_remote_dependencies(rid: str, iid: str):
    try:
        plan = _migration_plan(_get_remote_or_404(rid), iid, None, scan_only=True)
        return {"usage":plan["usage"],"warnings":plan["blockers"]}
    except Exception as exc:
        raise HTTPException(502, f"Dependency scan incomplete: {exc}")


class ConfigureEntitiesBody(BaseModel):
    entity_ids: list[str]


@app.get("/api/remotes/{rid}/available-entities/{iid}", dependencies=[Depends(require_token)])
def api_remote_available_entities(rid: str, iid: str):
    remote = _get_remote_or_404(rid)
    try:
        return _migration_list(remote, "/intg/instances/" + _migration_path(iid) + "/entities?filter=NEW")
    except Exception as exc:
        raise HTTPException(502, f"Cannot list available entities: {exc}")


@app.post("/api/remotes/{rid}/available-entities/{iid}", dependencies=[Depends(require_token)])
def api_remote_configure_entities(rid: str, iid: str, body: ConfigureEntitiesBody):
    if _migration_lock.locked():
        raise HTTPException(409, "Remote migration in progress")
    if not body.entity_ids or len(body.entity_ids)>500 or len(set(body.entity_ids)) != len(body.entity_ids):
        raise HTTPException(400, "Select a nonempty list of distinct entity identifiers")
    remote = _get_remote_or_404(rid)
    path = "/intg/instances/" + _migration_path(iid) + "/entities"
    try:
        available = {e["entity_id"] for e in _migration_list(remote, path+"?filter=NEW")}
        if not set(body.entity_ids).issubset(available):
            raise HTTPException(409, "Available entities changed; reload the selection")
        result = remote_request(remote, "POST", path, json_body=body.entity_ids, timeout=30)
        result.raise_for_status()
        return {"configured":result.json()}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(502, f"Entity configuration failed: {exc}")


@app.post("/api/remotes/{rid}/migration/preview", dependencies=[Depends(require_token)])
def api_migration_preview(rid: str, body: MigrationBody):
    try:
        plan = _migration_plan(_get_remote_or_404(rid), body.source, body.target, body.mapping)
        return {k:v for k,v in plan.items() if k != "operations"} | {"changes": len(plan["operations"])}
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:
        raise HTTPException(502, f"Could not scan Remote: {exc}")


@app.post("/api/remotes/{rid}/migration/apply", dependencies=[Depends(require_token)])
def api_migration_apply(rid: str, body: MigrationBody):
    if not body.confirmed or not body.digest:
        raise HTTPException(400, "A reviewed migration preview and explicit confirmation are required")
    if not _migration_lock.acquire(blocking=False):
        raise HTTPException(409, "Another migration is running")
    try:
        with _jobs_lock:
            if any(j.status == "running" for j in JOBS.values()):
                raise HTTPException(409, "Wait for existing operations to finish before migration")
        remote = _get_remote_or_404(rid)
        plan = _migration_plan(remote, body.source, body.target, body.mapping)
        if plan["digest"] != body.digest or plan["blockers"]:
            raise HTTPException(409, "Migration preview is stale or has unresolved references")
        job = new_job("migration", "remote-" + rid)
        threading.Thread(target=_migration_run, args=(remote, plan, job), daemon=True).start()
        return {"job_id": job.id}
    except Exception:
        _migration_lock.release()
        raise


@app.get("/api/migrations", dependencies=[Depends(require_token)])
def api_migrations():
    result = []
    for path in sorted(MIGRATION_DIR.glob("*/journal.json"), reverse=True):
        try:
            data = json.loads(path.read_text())
            result.append({"id": path.parent.name, "remote_id": data["remote_id"],
                           "source": data["plan"]["source"], "target": data["plan"]["target"],
                           "status": data["status"], "backup": (path.parent / "remote-backup.tar.gz").exists(),
                           "rollback_failures": data.get("rollback_failures", [])})
        except (ValueError, KeyError, OSError):
            continue
    return result


@app.get("/api/migrations/{mid}/backup", dependencies=[Depends(require_token)])
def api_migration_backup(mid: str):
    if not re.fullmatch(r"[a-f0-9]{12}", mid):
        raise HTTPException(404, "Unknown migration")
    path = MIGRATION_DIR / mid / "remote-backup.tar.gz"
    if not path.is_file():
        raise HTTPException(404, "Backup unavailable")
    return FileResponse(path, filename=f"remote-migration-{mid}.tar.gz")



# ---- Extended instance management ----------------------------------------
MANAGEMENT_FILE = DATA_DIR / "management.json"
SNAPSHOT_DIR = DATA_DIR / "instance-snapshots"
_management_lock = threading.RLock()
_history_lock = threading.Lock()
METRICS_FILE = DATA_DIR / "metrics.jsonl"


def _management_settings():
    defaults = {"default_policy": "notify", "activity_guard": True, "snapshot_retention": 5,
                "scheduled_backup_hours": 0, "last_backup": 0, "staged_rollouts": True}
    try:
        defaults.update(json.loads(MANAGEMENT_FILE.read_text()))
    except (OSError, ValueError):
        pass
    return defaults


def _management_save(settings):
    _migration_write_private(MANAGEMENT_FILE, json.dumps(settings, indent=2).encode())


def _instance_record(iid):
    rec = load_state()["integrations"].get(iid)
    if not rec:
        raise HTTPException(404, "Instance is not installed")
    return rec


def _instance_idle(iid):
    with _jobs_lock:
        if any(j.integration_id == iid and j.status == "running" for j in JOBS.values()):
            raise HTTPException(409, "Instance has an operation in progress")


def _snapshot_entries(iid):
    result = []
    for path in (SNAPSHOT_DIR / iid).glob("*/metadata.json"):
        try:
            meta = json.loads(path.read_text())
            result.append({"id": path.parent.name, "version": meta["record"].get("version"),
                           "created": meta["created"], "image": meta["image"], "reason": meta.get("reason", "replacement")})
        except (OSError, ValueError, KeyError):
            continue
    return sorted(result, key=lambda x: x["created"], reverse=True)


def _copy_volume(source, destination):
    shutil.copytree(source, destination, symlinks=True)
    if os.geteuid() == 0:
        for root, dirs, files in os.walk(source, followlinks=False):
            for item in [Path(root), *(Path(root) / name for name in dirs + files)]:
                dest = destination / item.relative_to(source)
                st = item.lstat()
                os.chown(dest, st.st_uid, st.st_gid, follow_symlinks=False)


def _snapshot_create(iid, existing, job, reason="replacement"):
    """Cold copy of managed volumes, plus an immutable tag for the old image."""
    rec = _instance_record(iid)
    key = uuid.uuid4().hex[:12]
    folder = SNAPSHOT_DIR / iid / key
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    tag = "uc-rollback/" + re.sub(r"[^a-z0-9_.-]", "-", iid.lower()) + ":" + key
    try:
        image = existing.image
        if not image.tag(tag.split(":")[0], key):
            raise RuntimeError("Could not retain previous image")
        for root, name in ((CONFIG_DIR, "config"), (RUNTIME_DATA_DIR, "integration-data")):
            src = root / iid
            if src.exists():
                _copy_volume(src, folder / name)
        meta = {"created": datetime.now(timezone.utc).isoformat(), "record": rec,
                "image": tag, "image_id": image.id, "reason": reason}
        _migration_write_private(folder / "metadata.json", json.dumps(meta, indent=2).encode())
        job.log(f"Saved previous image and configuration snapshot {key}")
        return folder
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        try:
            get_docker().images.remove(tag, force=False)
        except Exception:
            pass
        raise


def _snapshot_restore_data(iid, folder):
    """Replace only managed volume roots using directory swaps, reverting
    completed swaps if a later copy fails. No archive extraction."""
    token = uuid.uuid4().hex
    swaps = []
    try:
        for root, name in ((CONFIG_DIR, "config"), (RUNTIME_DATA_DIR, "integration-data")):
            dest = root / iid
            previous = root / (".rollback-" + token + "-" + iid)
            staged = root / (".restore-" + token + "-" + iid)
            root.mkdir(parents=True, exist_ok=True)
            source = folder / name
            if source.exists():
                _copy_volume(source, staged)
            if dest.exists():
                dest.rename(previous)
            swaps.append((dest, previous, staged))
            if staged.exists():
                staged.rename(dest)
        for dest, previous, staged in swaps:
            shutil.rmtree(previous, ignore_errors=True)
    except Exception:
        for dest, previous, staged in reversed(swaps):
            shutil.rmtree(dest, ignore_errors=True)
            if previous.exists():
                previous.rename(dest)
            shutil.rmtree(staged, ignore_errors=True)
        raise


def _snapshot_prune(iid, keep=None):
    keep = max(1, int(keep or _management_settings()["snapshot_retention"]))
    for item in _snapshot_entries(iid)[keep:]:
        try:
            get_docker().images.remove(item["image"], force=False)
        except Exception:
            # A running rollback may still use the image. Keep the snapshot.
            continue
        shutil.rmtree(SNAPSHOT_DIR / iid / item["id"], ignore_errors=True)


class InstanceMetadataBody(BaseModel):
    label: str | None = None
    group: str | None = None
    tags: list[str] | None = None
    web_ui_port: int | None = None
    web_ui_https: bool | None = None
    cpu_limit: float | None = None
    memory_limit_mb: int | None = None
    ignored_versions: list[str] | None = None
    inherit_update_policy: bool | None = None


@app.patch("/api/instances/{iid}/metadata", dependencies=[Depends(require_token)])
@serialize_allocation
def api_instance_metadata(iid: str, body: InstanceMetadataBody):
    _instance_idle(iid)
    patch = body.model_dump(exclude_none=True) if hasattr(body, "model_dump") else body.dict(exclude_none=True)
    if "label" in patch and not patch["label"].strip():
        raise HTTPException(400, "Display name must not be empty")
    if "web_ui_port" in patch and not 0 <= patch["web_ui_port"] <= 65535:
        raise HTTPException(400, "Invalid Web UI port")
    if "cpu_limit" in patch and not 0 <= patch["cpu_limit"] <= 128:
        raise HTTPException(400, "Invalid CPU limit")
    if "memory_limit_mb" in patch and not (patch["memory_limit_mb"] == 0 or 16 <= patch["memory_limit_mb"] <= 1048576):
        raise HTTPException(400, "Invalid memory limit")
    for key in ("tags", "ignored_versions"):
        if key in patch:
            patch[key] = list(dict.fromkeys(x.strip()[:120] for x in patch[key] if x.strip()))[:50]
    for key in ("label", "group"):
        if key in patch:
            patch[key] = patch[key].strip()[:100]
    with _state_lock:
        state = load_state()
        rec = state["integrations"].get(iid)
        if not rec:
            raise HTTPException(404, "Unknown instance")
        rec.update(patch)
        save_state(state)
    return {"ok": True}


@app.get("/api/instances/{iid}/snapshots", dependencies=[Depends(require_token)])
def api_instance_snapshots(iid: str):
    _instance_record(iid)
    return _snapshot_entries(iid)


def _rollback_worker(rec, snapshot, job):
    iid = rec["id"]
    existing = None
    running = False
    current = None
    try:
        with _install_lock:
            existing = _container_for(iid)
            if existing is None:
                raise RuntimeError("Current container is missing")
            existing.reload()
            running = existing.status in ("running", "restarting")
            if running:
                existing.stop(timeout=15)
            existing.reload()
            if existing.status not in ("exited", "created", "dead"):
                raise RuntimeError("Current container did not stop")
            current = _snapshot_create(iid, existing, job, "before rollback")
            job.stage(30, "Restoring previous configuration")
            meta = json.loads((snapshot / "metadata.json").read_text())
            old = meta["record"]
            # Use immutable retained image, not a mutable version tag.
            if get_docker().images.get(meta["image"]).id != meta["image_id"]:
                raise RuntimeError("Snapshot image identity changed")
            _snapshot_restore_data(iid, snapshot)
            entry = entry_from_record(old)
            _run_container(entry, iid, old.get("instance", 1), meta["image"], old.get("source", "image"),
                           int(old["port"]), old.get("env", {}), old.get("entrypoint") or None,
                           job, old.get("version", "latest"), old.get("stack"), snapshot_previous=False)
            job.finish("success", "Previous version and configuration restored")
            # Automatic updating must not immediately undo an explicit rollback.
            with _state_lock:
                state = load_state()
                r = state["integrations"].get(iid)
                if r:
                    r["inherit_update_policy"] = False
                    r["auto_update"] = False
                    r["update_policy"] = {"mode":"notify","delay_days":0,"maintenance_window":""}
                    save_state(state)
    except Exception as exc:
        try:
            c = _container_for(iid)
            if current is not None:
                if c is not None and c.status in ("running", "restarting"):
                    c.stop(timeout=15)
                _snapshot_restore_data(iid, current)
            if running and c is not None:
                c.start()
        except Exception as recovery:
            job.log(f"Rollback recovery failed: {recovery}. Snapshot retained.")
        job.finish("error", f"Rollback failed: {exc}")


@app.post("/api/instances/{iid}/snapshots/{sid}/rollback", dependencies=[Depends(require_token)])
@serialize_allocation
def api_instance_rollback(iid: str, sid: str):
    rec = _instance_record(iid)
    if not re.fullmatch(r"[a-f0-9]{12}", sid):
        raise HTTPException(404, "Unknown snapshot")
    folder = SNAPSHOT_DIR / iid / sid
    if not (folder / "metadata.json").is_file():
        raise HTTPException(404, "Unknown snapshot")
    meta = json.loads((folder / "metadata.json").read_text())
    port = resolve_port(int(meta["record"]["port"]), iid)
    job = new_job("rollback", iid, port)
    threading.Thread(target=_rollback_worker, args=(rec, folder, job), daemon=True).start()
    return {"job_id": job.id}


class CloneBody(BaseModel):
    port: int | None = None
    copy_configuration: bool = False


@app.post("/api/instances/{iid}/clone", dependencies=[Depends(require_token)])
@serialize_allocation
def api_instance_clone(iid: str, body: CloneBody):
    rec = _instance_record(iid)
    _instance_idle(iid)
    source = _container_for(iid)
    if source is None:
        raise HTTPException(409, "Source container is missing")
    if body.copy_configuration and source.status not in ("exited", "created"):
        raise HTTPException(409, "Stop the source before copying its configuration; environment-only clones do not require stopping")
    entry = entry_from_record(rec)
    dest, ordinal = next_instance_id(rec.get("integration_id", iid))
    port = resolve_port(body.port, dest)
    job = new_job("clone", dest, port)
    try:
        if body.copy_configuration:
            for root in (CONFIG_DIR, RUNTIME_DATA_DIR):
                if (root / iid).exists():
                    _copy_volume(root / iid, root / dest)
        # Rebuild metadata-patched integrations instead of reusing the source driver's ID.
        threading.Thread(target=do_install, args=(entry, dest, ordinal, port, rec.get("env", {}), job, rec.get("version","latest"), True), daemon=True).start()
    except Exception as exc:
        job.finish("error", str(exc))
    return {"job_id": job.id, "instance_id": dest}


def _activity_update_allowed(rec):
    if not _management_settings().get("activity_guard"):
        return True
    # Fail closed for registered Remotes that are unreachable or cannot be read.
    for remote in load_remotes()["remotes"].values():
        try:
            inventory = _migration_inventory(remote)
            instance_ids = {x["integration_id"] for x in inventory if x["driver_id"] == rec.get("driver_id") and x["driver_type"].upper() == "EXTERNAL"}
            ids = {e["entity_id"] for x in inventory if x["integration_id"] in instance_ids for e in x["entities"]}
            if not ids:
                continue
            for activity in _migration_list(remote, "/activities"):
                state = str((activity.get("attributes") or {}).get("state", "")).lower()
                if state in ("off", "idle", "inactive", "stopped"):
                    continue
                detail = _migration_get(remote, "/activities/" + _migration_path(activity["entity_id"]))
                if _migration_hits(detail.get("options", {}), ids):
                    return False
                # A summary without UI and button data may omit dependencies.
                for path in ("/buttons", "/ui"):
                    if _migration_hits(_migration_get(remote, "/activities/" + _migration_path(activity["entity_id"]) + path), ids):
                        return False
        except Exception:
            return False
    return True


class ManagementSettingsBody(BaseModel):
    default_policy: str = "notify"
    activity_guard: bool = True
    snapshot_retention: int = 5
    scheduled_backup_hours: int = 0
    staged_rollouts: bool = True


@app.get("/api/management/settings", dependencies=[Depends(require_token)])
def api_management_settings():
    return _management_settings()


@app.put("/api/management/settings", dependencies=[Depends(require_token)])
def api_management_settings_put(body: ManagementSettingsBody):
    if body.default_policy not in ("off","notify","stable","prerelease") or not 1 <= body.snapshot_retention <= 50 or not 0 <= body.scheduled_backup_hours <= 720:
        raise HTTPException(400, "Invalid management settings")
    with _management_lock:
        settings = _management_settings()
        settings.update(body.model_dump() if hasattr(body, "model_dump") else body.dict())
        _management_save(settings)
    return settings


def _record_metrics():
    now = datetime.now(timezone.utc).isoformat()
    data = {}
    for iid, rec in load_state()["integrations"].items():
        c = _container_for(iid)
        status = c.status if c else "missing"
        cached = _stats_cache["data"].get(iid, {})
        data[iid] = {"status": status, "cpu_pct": cached.get("cpu_pct"), "mem_used": cached.get("mem_used"),
                     "health": cached.get("health"), "restarts": c.attrs.get("RestartCount", 0) if c else None}
    with _history_lock:
        with METRICS_FILE.open("a") as stream:
            stream.write(json.dumps({"ts": now, "instances": data}) + "\n")
        if METRICS_FILE.stat().st_size > 32_000_000:
            lines = METRICS_FILE.read_text().splitlines()[-8640:]
            _migration_write_private(METRICS_FILE, ("\n".join(lines)+"\n").encode())


@app.get("/api/management/history", dependencies=[Depends(require_token)])
def api_management_history(hours: int = 24):
    hours = min(max(hours, 1), 720)
    cutoff = time.time() - hours * 3600
    rows = []
    with _history_lock:
        if METRICS_FILE.exists():
            for line in METRICS_FILE.read_text().splitlines():
                try:
                    row = json.loads(line)
                    if datetime.fromisoformat(row["ts"]).timestamp() >= cutoff:
                        rows.append(row)
                except (ValueError, KeyError):
                    continue
    return rows


@app.get("/api/management/ports", dependencies=[Depends(require_token)])
def api_management_ports():
    return [{"instance": iid, "label": rec.get("label", iid), "driver_port": rec.get("port"),
             "web_ui_port": rec.get("web_ui_port") or None}
            for iid, rec in load_state()["integrations"].items()]


@app.get("/api/management/matrix", dependencies=[Depends(require_token)])
def api_management_matrix():
    remotes = load_remotes()["remotes"]
    state = load_state()["integrations"]
    columns = []
    for rid, remote in remotes.items():
        try:
            drivers = _migration_list(remote, "/intg/drivers")
            rows = {}
            repairs = {}
            for iid, rec in state.items():
                entry = runtime_entry_for_record(rec)
                advertise = remote.get("advertise_ip") or detect_host_ip(remote["host"])
                expected = build_driver_payload(entry, rec, advertise, int(rec["port"]))["driver_url"] if advertise else None
                matches = [d for d in drivers if d.get("driver_id") == rec.get("driver_id")]
                good = any(_driver_is_ours(d, rec, expected) for d in matches)
                rows[iid] = "registered" if good else ("conflict" if matches else "unregistered")
                if not good and expected and len(matches)==1 and str(matches[0].get("driver_type") or "").upper()=="EXTERNAL":
                    repairs[iid] = {"observed_url":str(matches[0].get("driver_url") or ""),"expected_url":expected}
            owned = {r.get("driver_id") for r in state.values()}
            unknown = [{"driver_id": d.get("driver_id"),"name":d.get("name")} for d in drivers
                       if str(d.get("driver_type")).upper()=="EXTERNAL" and d.get("driver_id") not in owned]
            columns.append({"id": rid, "name": remote.get("name",rid), "rows":rows,"repairs":repairs,"unmanaged":unknown})
        except Exception:
            columns.append({"id":rid,"name":remote.get("name",rid),"rows":{},"error":"Remote unavailable"})
    return columns


def _scheduled_backup():
    with _management_lock:
        settings = _management_settings()
        interval = int(settings.get("scheduled_backup_hours",0))
        if not interval or time.time()-settings.get("last_backup",0) < interval*3600:
            return
        with _jobs_lock:
            if any(j.status=="running" for j in JOBS.values()):
                return
        # Online backup is best-effort, not a transactional database snapshot.
        folder = DATA_DIR / "scheduled-backups"
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        destination = folder / (datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S") + ".tar.gz")
        tmp = destination.with_suffix(".tmp")
        try:
            fd = os.open(tmp, os.O_CREAT|os.O_WRONLY|os.O_TRUNC,0o600)
            with os.fdopen(fd,"wb") as stream, tarfile.open(fileobj=stream,mode="w:gz") as tar:
                for path, name in ((STATE_FILE,"state.json"),(CONFIG_DIR,"config"),(RUNTIME_DATA_DIR,"integration-data")):
                    if path.exists():
                        tar.add(path,arcname=name)
            tmp.replace(destination)
            settings["last_backup"]=time.time()
            _management_save(settings)
            for path in sorted(folder.glob("*.tar.gz"),reverse=True)[settings["snapshot_retention"]:]:
                path.unlink()
        finally:
            tmp.unlink(missing_ok=True)


@app.get("/api/management/backups", dependencies=[Depends(require_token)])
def api_management_backups():
    return [{"name":p.name,"size":p.stat().st_size} for p in sorted((DATA_DIR/"scheduled-backups").glob("*.tar.gz"),reverse=True)]


@app.get("/api/management/backups/{name}", dependencies=[Depends(require_token)])
def api_management_backup_download(name: str):
    if not re.fullmatch(r"\d{8}-\d{6}\.tar\.gz",name):
        raise HTTPException(404,"Unknown backup")
    path=DATA_DIR/"scheduled-backups"/name
    if not path.is_file():
        raise HTTPException(404,"Unknown backup")
    return FileResponse(path,filename="uc-installer-"+name)




@app.get("/api/instances/{iid}/release-notes", dependencies=[Depends(require_token)])
def api_instance_release_notes(iid: str, tag: str):
    rec = _instance_record(iid)
    version = next((v for v in repo_versions(rec.get("repository","")) if v["tag"] == tag), None)
    if version and version.get("notes"):
        return {"tag":tag, "notes":version["notes"],"published_at":version.get("published_at")}
    owner, repo = owner_repo(rec.get("repository",""))
    if not owner or not repo or len(tag)>200:
        raise HTTPException(404,"Release notes unavailable")
    try:
        release = _gh(f"https://api.github.com/repos/{owner}/{repo}/releases/tags/{_migration_path(tag)}")
        return {"tag":tag,"notes":release.get("body") or "", "published_at":release.get("published_at")}
    except Exception:
        raise HTTPException(502,"Release notes unavailable; GitHub may be rate limited")


def _owned_listeners(container):
    """Host networking exposes all host TCP sockets in /proc/net/tcp.
    Match socket inodes against the actual container process file descriptors."""
    try:
        top = container.top(ps_args="-eo pid")
        pids = {int(row[0]) for row in top["Processes"]}
        inodes = set()
        for pid in pids:
            for fd in (Path("/proc")/str(pid)/"fd").iterdir():
                try:
                    value = os.readlink(fd)
                    match = re.fullmatch(r"socket:\[(\d+)\]",value)
                    if match:
                        inodes.add(match[1])
                except OSError:
                    continue
        ports = set()
        for path in (Path("/proc/net/tcp"),Path("/proc/net/tcp6")):
            if not path.exists():
                continue
            for line in path.read_text().splitlines()[1:]:
                row = line.split()
                if len(row)>9 and row[3]=="0A" and row[9] in inodes:
                    ports.add(int(row[1].split(":")[-1],16))
        return sorted(ports)
    except Exception:
        return None


@app.get("/api/instances/{iid}/listeners", dependencies=[Depends(require_token)])
def api_instance_listeners(iid: str):
    _instance_record(iid)
    c = _container_for(iid)
    return {"ports": _owned_listeners(c) if c and c.status=="running" else None}


@app.get("/api/management/remotes/{rid}/entities", dependencies=[Depends(require_token)])
def api_management_entities(rid: str):
    remote = _get_remote_or_404(rid)
    return _migration_inventory(remote)


@app.get("/api/management/logs", dependencies=[Depends(require_token)])
def api_management_logs(query: str = "", tail: int = 100):
    tail = min(max(tail,1),500)
    rows = []
    for iid in load_state()["integrations"]:
        c = _container_for(iid)
        if c is None:
            continue
        try:
            for line in c.logs(tail=tail,timestamps=True).decode("utf-8","replace").splitlines():
                if not query or query.casefold() in line.casefold():
                    rows.append({"instance":iid,"line":line})
        except Exception:
            continue
    return sorted(rows,key=lambda x:x["line"].split(" ",1)[0],reverse=True)[:5000]


@app.get("/api/management/storage", dependencies=[Depends(require_token)])
def api_management_storage():
    disk = shutil.disk_usage(DATA_DIR)
    def size(path):
        result = 0
        for root, dirs, files in os.walk(path,followlinks=False):
            for name in files:
                try:
                    result += (Path(root)/name).lstat().st_size
                except OSError:
                    pass
        return result
    result = {"total":disk.total,"used":disk.used,"free":disk.free,
              "directories":{name:size(path) for name,path in (
                  ("Configuration",CONFIG_DIR),("Runtime data",RUNTIME_DATA_DIR),
                  ("Rollback snapshots",SNAPSHOT_DIR),("Scheduled backups",DATA_DIR/"scheduled-backups"),
                  ("Migration backups",MIGRATION_DIR),("Source checkouts",APPS_DIR))}}
    try:
        info = get_docker().df()
        result["docker"] = {"images":len(info.get("Images") or []),
                            "containers":len(info.get("Containers") or []),
                            "image_bytes":sum(x.get("Size",0) or 0 for x in info.get("Images") or []),
                            "build_cache_bytes":sum(x.get("Size",0) or 0 for x in info.get("BuildCache") or [])}
    except Exception:
        result["docker"] = None
    return result


ENV_PROFILE_FILE = DATA_DIR / "environment-profiles.json"


def _env_profiles():
    try:
        return json.loads(ENV_PROFILE_FILE.read_text())
    except (OSError,ValueError):
        return {}


class EnvProfileBody(BaseModel):
    name: str
    env: dict[str,str]


@app.get("/api/management/environment-profiles",dependencies=[Depends(require_token)])
def api_environment_profiles():
    with _management_lock:
        return [{"name":name,"keys":sorted(env)} for name,env in sorted(_env_profiles().items())]


@app.post("/api/management/environment-profiles",dependencies=[Depends(require_token)])
def api_environment_profile_save(body: EnvProfileBody):
    name = body.name.strip()
    if not name or len(name)>100 or any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*",k) for k in body.env):
        raise HTTPException(400,"Invalid environment profile")
    with _management_lock:
        profiles = _env_profiles()
        profiles[name] = body.env
        _migration_write_private(ENV_PROFILE_FILE,json.dumps(profiles,indent=2).encode())
    return {"ok":True}


@app.delete("/api/management/environment-profiles/{name}",dependencies=[Depends(require_token)])
def api_environment_profile_delete(name: str):
    with _management_lock:
        profiles = _env_profiles()
        profiles.pop(name,None)
        _migration_write_private(ENV_PROFILE_FILE,json.dumps(profiles,indent=2).encode())
    return {"ok":True}


@app.post("/api/instances/{iid}/environment-profiles/{name}",dependencies=[Depends(require_token)])
@serialize_allocation
def api_environment_profile_apply(iid: str,name: str):
    rec = _instance_record(iid)
    profiles = _env_profiles()
    if name not in profiles:
        raise HTTPException(404,"Unknown profile")
    port = resolve_port(int(rec["port"]),iid)
    job = new_job("apply-environment-profile",iid,port)
    env = {**rec.get("env",{}),**profiles[name]}
    threading.Thread(target=do_reconfigure,args=(rec,port,env,job),daemon=True).start()
    return {"job_id":job.id}



@app.get("/")
def index():
    index_file = STATIC_DIR / "index.html"
    if index_file.exists():
        return FileResponse(str(index_file))
    return JSONResponse({"detail": "UI not found"}, status_code=404)


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

registry_commit()  # warm the registry-commit cache in the background

# Adopt any orphaned managed containers into state on startup.
try:
    reconcile_state()
except Exception:  # noqa: BLE001
    pass

# Health-transition + update-available monitor (records events; notifies when a
# webhook is configured via the GUI or UC_INSTALLER_ALERT_WEBHOOK).
threading.Thread(target=_alert_monitor, daemon=True).start()

if __name__ == "__main__":
    import uvicorn

    host = os.environ.get("UC_INSTALLER_HOST", "0.0.0.0")
    port = int(os.environ.get("UC_INSTALLER_PORT", "8900"))
    if not token_val():
        print("WARNING: no access token is set — the web UI and Docker "
              "control are open to anyone who can reach this port.")
    print(f"UC External Integration Installer -> http://{host}:{port}  (data: {DATA_DIR})")
    uvicorn.run(app, host=host, port=port)
