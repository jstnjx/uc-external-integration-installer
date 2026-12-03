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
import asyncio
import hashlib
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
import tempfile
import secrets
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, UploadFile, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from dashboard_cache import Snapshot
from installer_services.registry import RegistryService
from installer_services.updates import (VersionService, _vkey, version_gt, version_selection,
                                        update_policy, update_due, registry_versions,
                                        compute_update as _compute_update)
from installer_services.remote import (_mask, parse_address, detect_host_ip, remote_request,
                                      remote_all_drivers, _driver_url_port, _driver_is_ours, driver_payload)
from installer_services.docker_runtime import (get_docker, docker_available, _container_for,
                                               _host_port_bound, _wait_for_port_release,
                                               _tcp_port_accepting, _verify_container_started,
                                               _prepare_config_directory, prepare_runtime_volumes)
from installer_services.setup import SetupService, setup_request, setup_metadata
from installer_services.backup import backup_archive, restore_backup, restore_instance_backup, safe_extract as _safe_extract
from installer_services.connectivity import RemoteConnectivity, tcp_probe, websocket_probe, result as connectivity_result
from installer_services.deployment import atomic_json, deploy, journals, recover
from installer_services.entities import CoreRead, dependencies, command_definitions, quote, entity_view
from installer_services.management import matrix, validate_web_ui, discover_web_ui, ReleaseNotes, registration_etag, public_driver_url
from installer_services.batch import Batch
from installer_services.monitoring import History, DEFAULT_POLICY, normalize_policy
from installer_services.operations_store import OperationsStore
from installer_services.vault import read as vault_read, write as vault_write, VaultError, Sessions
from installer_services.remaining import build_profile, update_controls, apply_exclusions, presentation, scrub, support_zip, local_dependency_checks
from installer_services.advanced import (normalize_runtime, docker_options, managed_mounts, config_files,
    read_config, write_config, validate_text, tree_size, inspection, instance_name)
from installer_services.repository_auth import RepositoryCredentials, repo_key
from installer_services.backup_destinations import destination_settings, public_destination, copy_backup
from installer_services.snapshots import retain_snapshot, list_snapshots, snapshot_path
from installer_services.disaster import (create_backup, decrypt_archive, extract_portable, import_fresh,
    recover_import, resume_frozen, schedule_settings, public_schedule, schedule_due, backup_files,
    backup_path, prune_backups, private_dir, FILES as BACKUP_FILES, TREES as BACKUP_TREES)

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
DEPLOYMENT_DIR = DATA_DIR / "deployment-journal"
EVENTS_FILE = DATA_DIR / "events.jsonl"
HISTORY = History(DATA_DIR / "monitoring.sqlite3")
REPO_CREDENTIALS = RepositoryCredentials(DATA_DIR / "repository-credentials.json")
BACKUP_DIR = DATA_DIR / "backups"
BACKUP_SCHEDULE_FILE = DATA_DIR / "backup-schedule.json"
BACKUP_DESTINATION_FILE = DATA_DIR / "backup-destination.json"
SNAPSHOT_DIR = DATA_DIR / "config-snapshots"
BACKUP_FREEZE_FILE = DATA_DIR / "backup-freeze.json"
RESTORE_MANIFEST = DATA_DIR / "restore-manifest.json"
_startup_ready = threading.Event()
_shutdown_requested = threading.Event()
if os.environ.get("UC_INSTALLER_DISABLE_BACKGROUND") == "1":
    _startup_ready.set()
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
    if kind == "register":
        _request_snapshots("remotes")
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
            saved = vault_read(ALERTS_FILE)
            if isinstance(saved.get("webhook"), str):
                data["webhook"] = saved["webhook"].strip()
            ev = saved.get("events") or {}
            for c in NOTIFY_CATEGORIES:
                if c in ev:
                    data["events"][c] = bool(ev[c])
    except VaultError:
        raise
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
        vault_write(ALERTS_FILE, clean)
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
            saved = vault_read(SETTINGS_FILE)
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
    except VaultError:
        raise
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
        vault_write(SETTINGS_FILE, cur)
    _settings_cache = cur
    _request_snapshots("registry", "updates", "health", "self_update", "builds", "overview", "diagnostics")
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
    atomic_json(STATE_FILE, state)
    _request_snapshots("runtime", "stats", "versions", "updates")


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
            return vault_read(REMOTES_FILE)
        except VaultError:
            raise
        except Exception:
            pass
    return {"remotes": {}, "active": None}


def _get_remote_or_404(rid: str) -> dict[str, Any]:
    """Load a configured remote, retaining credentials for server-side requests."""
    remote = load_remotes()["remotes"].get(rid)
    if remote is None:
        raise HTTPException(404, "Unknown remote")
    return remote


def save_remotes(data: dict[str, Any]) -> None:
    vault_write(REMOTES_FILE, data)
    _request_snapshots("remotes", "overview", "diagnostics")


def build_driver_payload(entry: dict[str, Any], rec: dict[str, Any],
                         advertise_ip: str, port: int) -> dict[str, Any]:
    return driver_payload(entry, rec, external_runtime_profile(entry), advertise_ip, port)


# ---------------------------------------------------------------------------
# Registry client
# ---------------------------------------------------------------------------

_registry_service = RegistryService(REGISTRY_CACHE, registry_url_val, load_settings)


def fetch_registry(force: bool = False) -> dict[str, Any]:
    return _registry_service.fetch(force)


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
    if rec.get("build_profile"):
        entry["build_profile"] = rec["build_profile"]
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
    headers = github_headers()
    parts = parsed.path.strip("/").split("/")
    if len(parts) >= 3 and parts[0] == "repos":
        token = REPO_CREDENTIALS.for_repo(f"https://github.com/{parts[1]}/{parts[2]}")
        if token:
            headers["Authorization"] = f"Bearer {token}"
    resp = httpx.get(url, headers=headers, timeout=12.0, follow_redirects=False)
    resp.raise_for_status()
    return resp.json()

def _fetch_repo_versions(owner: str, repo: str) -> list[dict[str, Any]]:
    """Newest-first list of {tag, published_at, prerelease}. Releases, else tags."""
    try:
        releases = _gh(f"https://api.github.com/repos/{owner}/{repo}/releases?per_page=30")
        out = [
            {"tag": r["tag_name"], "published_at": r.get("published_at"),
             "prerelease": r.get("prerelease", False)}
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


_version_service = VersionService(owner_repo, fetch_registry, lambda: _registry_service.error, _fetch_repo_versions)


def repo_versions(repo: str) -> list[dict[str, Any]]:
    return _version_service.versions(repo)


def compute_update(rec: dict[str, Any], versions=None) -> dict[str, Any]:
    if (rec.get("update_controls") or {}).get("channel", "release") != "release":
        return apply_exclusions(rec, _channel_update(rec))
    if versions is None:
        versions = repo_versions(rec.get("repository") or "")
    return apply_exclusions(rec, _compute_update(rec, versions))


# ---------------------------------------------------------------------------
# Docker layer (lazy — the service still starts without a running daemon)
# ---------------------------------------------------------------------------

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


def _port_free(port: int, exclude: str | None = None) -> bool:
    """Free = not claimed by another managed instance and not bound on the host."""
    for iid, rec in load_state()["integrations"].items():
        if iid != exclude and (str(rec.get("port")) == str(port) or any(
                p.get("host") == port and p.get("protocol") == "tcp"
                for p in (rec.get("advanced_runtime") or {}).get("ports", []))):
            return False
    with _jobs_lock:
        if any(j.status == "running" and j.integration_id != exclude and
               (getattr(j, "port", None) == port or (port, "tcp") in getattr(j, "extra_ports", set()))
               for j in JOBS.values()):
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
    adopted = []
    for c in containers:
        instance_id = c.name
        if re.search(r"-rollback-[a-f0-9]{12}$", instance_id):
            continue
        if instance_id in state["integrations"] or _deployment_pending(instance_id):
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
        # The container inspection remains available even when Docker can no
        # longer inspect its image (for example after forced image removal).
        # Never resolve a mutable tag as a substitute for the original ID.
        from docker.errors import ImageNotFound

        image_id = c.attrs.get("Image") or ""
        image = (c.attrs.get("Config") or {}).get("Image") or image_id
        image_missing = False
        try:
            image_obj = c.image
            if image_obj is not None:
                image_id = image_obj.id or image_id
                image = (image_obj.tags or [image_id or image])[0]
        except ImageNotFound:
            image_missing = True
        state["integrations"][instance_id] = {
            "instance_id": instance_id, "id": instance_id, "integration_id": integration_id,
            "instance": ordinal, "name": name, "label": instance_label(name, ordinal),
            "driver_id": instance_driver_id(
                entry_base_driver_id(find_integration(integration_id) or {"id": integration_id}), ordinal),
            "repository": (find_integration(integration_id) or {}).get("repository", ""),
            "image": image, "image_id": image_id,
            "source": labels.get(LABEL_SOURCE, "unknown"), "port": port,
            "env": {}, "entrypoint": "", "version": "latest", "stack": None,
            "installed_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "adopted": True,
        }
        adopted.append((instance_id, image_missing))
    if adopted:
        save_state(state)
        for instance_id, image_missing in adopted:
            if image_missing:
                record_event("error", instance_id,
                             f"Adopted orphaned container '{instance_id}', but its Docker image is missing; "
                             "inspect the instance before rebuilding")
            else:
                record_event("state", instance_id, f"Adopted orphaned container '{instance_id}'")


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
    env = REPO_CREDENTIALS.git_environment(repo)
    def git(args, **kwargs):
        return subprocess.run(args, env=env, **kwargs)
    pinned = bool(ref and ref != "latest")
    if pinned and re.fullmatch(r"[a-fA-F0-9]{40}", str(ref)):
        shutil.rmtree(app_dir, ignore_errors=True)
        app_dir.parent.mkdir(parents=True, exist_ok=True)
        git(["git","clone","--no-checkout","--depth","1",repo,str(app_dir)],check=True)
        git(["git","-C",str(app_dir),"fetch","--depth","1","origin",str(ref)],check=True)
        git(["git","-C",str(app_dir),"checkout","--detach","FETCH_HEAD"],check=True)
        if git(["git","-C",str(app_dir),"rev-parse","HEAD"],check=True,capture_output=True,text=True).stdout.strip().lower() != str(ref).lower():
            raise RuntimeError("Fetched commit does not match requested SHA")
    elif pinned:
        shutil.rmtree(app_dir, ignore_errors=True)
        log(f"Cloning {repo} at {ref} ...")
        app_dir.parent.mkdir(parents=True, exist_ok=True)
        result = git(
            ["git", "clone", "--recurse-submodules", "--depth", "1", "--branch", str(ref), repo, str(app_dir)]
        )
        if result.returncode != 0:
            # The ref may be a commit rather than a tag/branch.
            shutil.rmtree(app_dir, ignore_errors=True)
            git(
                ["git", "clone", "--recurse-submodules", "--depth", "1", repo, str(app_dir)], check=True
            )
            git(
                ["git", "-C", str(app_dir), "fetch", "--depth", "1", "origin", str(ref)], check=False
            )
            git(["git", "-C", str(app_dir), "checkout", str(ref)], check=True)
    elif (app_dir / ".git").exists():
        current = git(
            ["git", "-C", str(app_dir), "config", "--get", "remote.origin.url"],
            capture_output=True, text=True, check=False,
        ).stdout.strip()
        comparable = lambda value: re.sub(r"\.git$", "", str(value).rstrip("/"))
        if current and comparable(current) != comparable(repo):
            log(f"Stored source points to {current}; recloning {repo} ...")
            shutil.rmtree(app_dir, ignore_errors=True)
            app_dir.parent.mkdir(parents=True, exist_ok=True)
            git(
                ["git", "clone", "--recurse-submodules", "--depth", "1", repo, str(app_dir)], check=True
            )
        else:
            log(f"Updating source in {app_dir.name} ...")
            git(["git", "-C", str(app_dir), "pull", "--ff-only"], check=True)
    else:
        log(f"Cloning {repo} ...")
        app_dir.parent.mkdir(parents=True, exist_ok=True)
        git(
            ["git", "clone", "--recurse-submodules", "--depth", "1", repo, str(app_dir)], check=True
        )

    # Several first-party integrations depend on git submodules or git-pinned
    # packages. Keep them initialized after both clone and update operations.
    git(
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
        self.persistent = False
        self.source_commit = None
        self.channel_digest = None

    def persist(self):
        if self.persistent:
            try:
                _operations().save_job(self.to_dict())
            except Exception:
                pass

    def stage(self, percent: int, phase: str) -> None:
        with self._lock:
            self.progress = max(self.progress, percent)
            self.phase = phase
            self.updated = time.time()
        self.persist()

    def log(self, line: str) -> None:
        with self._lock:
            self.lines.append(scrub(line.rstrip("\n"), getattr(self, "redact", ())))
            self.lines = self.lines[-500:]
            self.updated = time.time()
        self.persist()

    def finish(self, status: str, line: str | None = None) -> None:
        if line:
            self.log(line)
        with self._lock:
            self.status = status
            self.phase = "Completed" if status == "success" else "Failed"
            if status == "success":
                self.progress = 100
            self.updated = time.time()
        self.persist()
        _request_snapshots("runtime", "stats", "remotes", "updates", "overview")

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
                "port": self.port,
                "extra_ports": sorted(getattr(self,"extra_ports",set())),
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
    if kind != "backup-recovery":
        _ensure_system_idle()
    if kind not in ("update", "deployment-recovery") and _setup_lease_active(integration_id):
        raise HTTPException(409,"Native integration setup in progress")
    if kind not in ("update", "deployment-recovery") and _deployment_pending(integration_id):
        raise HTTPException(409, "Deployment recovery is required; open Connection diagnostics")
    job = Job(kind, integration_id)
    job.port = port
    job.persistent = True
    with _jobs_lock:
        if any(j.kind == "update" and j.integration_id == "self" and j.status == "running" for j in JOBS.values()):
            raise HTTPException(409, "Installer update in progress")
        if any(j.integration_id == integration_id and j.status == "running" for j in JOBS.values()):
            raise HTTPException(409, "An operation is already running for this instance")
        _operations().save_job(job.to_dict())
        JOBS[job.id] = job
        # keep the map from growing unbounded
        if len(JOBS) > 100:
            oldest = sorted((j for j in JOBS.values() if j.status != "running"), key=lambda j: j.created)[:len(JOBS)-100]
            for j in oldest:
                JOBS.pop(j.id, None)
    return job


def _operations():
    return OperationsStore(DATA_DIR)


import queue as _queue_module
_job_queue = _queue_module.Queue()


def _enqueue(job, recipe):
    try:
        job.redact = tuple((recipe.get("env") or {}).values())
        _operations().save_job(job.to_dict(), recipe)
        _job_queue.put(job.id)
    except Exception:
        job.finish("error", "Could not persist queued operation")
        raise HTTPException(503, "Could not persist queued operation")


def _recover_queued_jobs():
    for row in _operations().recover():
        job = Job(row["kind"], row["integration_id"])
        job.id = row["id"]
        job.port = row.get("port")
        job.extra_ports = {tuple(p) for p in row.get("extra_ports",[])}
        job.created = row["created"]
        job.lines = row.get("lines", [])
        job.persistent = True
        with _jobs_lock:
            JOBS[job.id] = job
        _job_queue.put(job.id)


def _queue_worker():
    _startup_ready.wait()
    while True:
        identity = _job_queue.get()
        job = JOBS.get(identity)
        try:
            if not job or job.status != "running":
                continue
            _ensure_system_idle()
            recipe = _operations().claim(identity)
            if not recipe:
                job.finish("error", "Queued recipe unavailable")
                continue
            job.redact = tuple((recipe.get("env") or {}).values())
            iid = job.integration_id
            if _deployment_pending(iid):
                raise RuntimeError("Deployment recovery required")
            if recipe["action"] == "install":
                if not _port_free(recipe["port"], exclude=iid):
                    raise RuntimeError("Queued port is no longer available")
                do_install(recipe["entry"], iid, recipe["ordinal"], recipe["port"],
                           recipe["env"], job, recipe["version"], recipe["reuse"])
            else:
                rec = _installed_record(iid)
                if rec.get("updated_at") != recipe.get("expected"):
                    raise RuntimeError("Instance changed since operation was queued")
                if recipe["action"] == "rebuild":
                    do_rebuild(rec, job, recipe["version"], recipe["preserve"])
                elif recipe["action"] == "config":
                    if not _port_free(recipe["port"], exclude=iid):
                        raise RuntimeError("Queued port is no longer available")
                    runtime = _validated_runtime(entry_from_record(rec), recipe["port"], recipe.get("runtime",rec.get("advanced_runtime")),check_devices=True)
                    job.extra_ports = _reserve_mappings(iid, runtime, rec)
                    do_reconfigure(rec, recipe["port"], recipe["env"], job, runtime)
                else:
                    raise RuntimeError("Unsupported queued operation")
            if job.status == "running":
                job.finish("error", "Queued worker returned without an outcome")
        except Exception as exc:
            if job:
                job.finish("error", f"Queued operation failed: {exc}")
        finally:
            _job_queue.task_done()


# ---- install / recreate work (runs in a worker thread) ---------------------


def _pull_image(image: str, job: Job) -> bool:
    import docker

    client = get_docker()
    job.log(f"Looking for image {image} ...")
    try:
        last = ""
        for chunk in client.api.pull(image, stream=True, decode=True):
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
        if not (app_dir / relative).resolve().is_relative_to(app_dir.resolve()):
            raise RuntimeError("Dockerfile escapes the build context")
        if not (app_dir / relative).is_file():
            raise RuntimeError(f"Configured Dockerfile does not exist: {candidate}")
        return relative.as_posix()
    for candidate in ("Dockerfile", "docker/Dockerfile", "Dockerfile.prod"):
        if (app_dir / candidate).exists():
            return candidate
    return None


def _docker_build(client, app_dir: Path, dockerfile: str, tag: str, job: Job, profile=None) -> None:
    options = {}
    profile = profile or {}
    if profile.get("build_args"):
        options["buildargs"] = profile["build_args"]
    if profile.get("platform"):
        options["platform"] = profile["platform"]
    for chunk in client.api.build(
        path=str(app_dir), dockerfile=dockerfile, tag=tag, rm=True, pull=True, decode=True,
        network_mode="host", **options,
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
    job.source_commit = subprocess.check_output(["git","-C",str(app_dir),"rev-parse","HEAD"],text=True).strip()
    build_options = entry.get("build_profile") or {}

    safe = re.sub(r"[^a-z0-9_.-]", "-", (version or "latest").lower())
    image_name = re.sub(r"[^a-z0-9_.-]", "-", (image_scope or integration_id).lower())
    tag = f"uc-local/{image_name}:{safe}"
    client = get_docker()
    source_dir = _source_build_dir(app_dir, entry, job)
    for issue in local_dependency_checks(source_dir):
        job.log("Source dependency check: "+issue)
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
            _docker_build(client, source_dir, repo_dockerfile, tag, job, build_options)
            job.log(f"Built {tag}")
            return tag, None, "dockerfile"

        stack = detect_stack(source_dir)
        dockerfile, entrypoint = _prepare_stack_build(source_dir, stack, job, entry)
        if dockerfile is not None:
            job.log(f"Detected a {stack} project. Building {tag} ...")
            try:
                _docker_build(client, source_dir, dockerfile, tag, job, build_options)
                job.log(f"Built {tag}")
                return tag, entrypoint, stack
            except Exception as exc:  # noqa: BLE001
                job.log(f"{stack} build failed: {exc}")
                if not _nixpacks_available() or build_options.get("platform") or build_options.get("build_args"):
                    raise
                job.log("Retrying with Nixpacks ...")

        if _nixpacks_available() and not build_options.get("platform") and not build_options.get("build_args"):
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



def _runtime_volumes(entry: dict[str, Any], instance_id: str, image: str,
                     job: Job) -> dict[str, dict[str, str]]:
    return prepare_runtime_volumes(RUNTIME_DATA_DIR, external_runtime_profile(entry), instance_id, image, job)


def _deployment_paths(instance_id):
    return {"config": CONFIG_DIR / instance_id, "integration-data": RUNTIME_DATA_DIR / instance_id}


def _restore_deployment_record(instance_id, previous):
    if previous:
        record_integration(previous)
    else:
        forget_integration(instance_id)


def _connectivity_service():
    return RemoteConnectivity(remote_request, _expected_driver_url, _driver_is_ours,
                              lambda: load_remotes().get("remotes", {}))


def _deployment_pending(instance_id):
    return [j for j in journals(DEPLOYMENT_DIR) if j.data["instance_id"] == instance_id]


def _ensure_system_idle():
    if not _startup_ready.is_set():
        raise HTTPException(503, "Installer startup recovery in progress")
    if BACKUP_FREEZE_FILE.exists() or (DATA_DIR / ".disaster-import").exists():
        raise HTTPException(409, "Backup or disaster import recovery is required")
    with _jobs_lock:
        if any(j.kind in ("system-backup", "system-restore", "backup-recovery") and j.status == "running"
               for j in JOBS.values()):
            raise HTTPException(409, "Backup or disaster recovery operation in progress")


def _ensure_instance_idle(instance_id, allow_setup=False):
    _ensure_system_idle()
    if not allow_setup and _setup_lease_active(instance_id):
        raise HTTPException(409,"Native integration setup in progress")
    with _jobs_lock:
        if any(j.integration_id == instance_id and j.status == "running" for j in JOBS.values()):
            raise HTTPException(409, "Instance operation in progress")
    if _deployment_pending(instance_id):
        raise HTTPException(409, "Deployment recovery is required; open Connection diagnostics")


def _ensure_maintenance_idle():
    _ensure_system_idle()
    with _jobs_lock:
        if any(j.status == "running" for j in JOBS.values()):
            raise HTTPException(409, "Wait for active integration operations to finish")
    if any(_setup_lease_active(iid) for iid in load_state()["integrations"]):
        raise HTTPException(409,"Finish native integration setup first")
    if journals(DEPLOYMENT_DIR):
        raise HTTPException(409, "Resolve pending deployment recovery first")


def _runtime_ws_path(entry):
    ws_path = str(external_runtime_profile(entry).get("ws_path") or "").strip()
    if ws_path and not ws_path.startswith("/"):
        ws_path = "/" + ws_path
    return ws_path.rstrip("/") or "/"


def _verify_application(port, entry, job):
    deadline = time.monotonic() + 18
    while True:
        probe = websocket_probe(port, _runtime_ws_path(entry))
        if probe["status"] in ("ok", "auth_required"):
            job.log("Integration API: " + probe["detail"])
            return probe
        if time.monotonic() >= deadline:
            raise RuntimeError("Integration API readiness failed: " + probe["detail"])
        time.sleep(1)


def _run_container(
    entry: dict[str, Any], instance_id: str, ordinal: int, image: str, source: str,
    port: int, extra_env: dict[str, str], entrypoint: str | None, job: Job,
    version: str = "latest", stack: str | None = None, platform: str | None = None,
    selection: str | None = None, advanced_runtime: dict | None = None,
    prepare_change=None, restore_state: str | None = None, record_patch=None,
):
    integration_id = entry["id"]
    cfg = CONFIG_DIR / instance_id
    previous = load_state()["integrations"].get(instance_id)
    prev = dict(previous or {})
    existing = _container_for(instance_id)
    if restore_state is not None and existing is not None:
        raise RuntimeError("Disaster recovery can recreate only missing containers")
    if existing is not None:
        existing.reload()
        labels = existing.attrs.get("Config", {}).get("Labels") or {}
        if labels.get(LABEL_MANAGED) != "managed" or labels.get(LABEL_INSTANCE, instance_id) != instance_id:
            raise RuntimeError("Container name belongs to an unmanaged container; refusing replacement")
        if previous and not prev.get("image_id") and existing.image:
            prev["image_id"] = existing.image.id
            previous = prev
    env = base_environment(port, entrypoint, entry)
    env.update({str(k): str(v) for k, v in (extra_env or {}).items()})
    runtime = _validated_runtime(entry, port, advanced_runtime if advanced_runtime is not None else prev.get("advanced_runtime"))
    if runtime["network"] == "bridge":
        env["UC_INTEGRATION_HTTP_PORT"] = str(port)
        env["UC_INTEGRATION_HTTP_HOST"] = "0.0.0.0"
    base_driver = entry_base_driver_id(entry)
    driver_id = instance_driver_id(base_driver, ordinal)
    name = entry.get("name", integration_id)
    label = instance_label(name, ordinal)
    volumes = {str(cfg): {"bind": "/config", "mode": "rw"}}
    run_kwargs: dict[str, Any] = docker_options(runtime, port)
    platform = platform or (entry.get("build_profile") or {}).get("platform")
    if platform:
        run_kwargs["platform"] = platform
    command = external_runtime_profile(entry).get("command")
    if command:
        run_kwargs["command"] = command
    current = {
        "instance_id": instance_id,
        "id": instance_id,
        "integration_id": integration_id,
        "instance": ordinal,
        "name": name,
        "label": (prev.get("presentation") or {}).get("label") or label,
        "presentation": prev.get("presentation") or {},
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
        "version_selection": selection or (version_selection(prev) if prev else ("latest" if version == "latest" else "pinned")),
        "stack": stack if stack is not None else prev.get("stack"),
        "official": bool(entry.get("official") or external_runtime_profile(entry).get("patch_driver_metadata")),
        "auto_update": prev.get("auto_update", False),
        "update_policy": prev.get("update_policy"),
        "update_controls": prev.get("update_controls"),
        "build_profile": entry.get("build_profile") or {},
        "source_commit": job.source_commit or (prev.get("source_commit") if source == prev.get("source") and version == prev.get("version") else None),
        "channel_digest": job.channel_digest or (prev.get("channel_digest") if image == prev.get("image_id") else None),
        "web_ui": prev.get("web_ui"),
        "advanced_runtime": runtime,
        "installed_at": prev.get("installed_at") or datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }

    if record_patch:
        current.update({k:v for k,v in record_patch.items() if k in ("update_policy","auto_update","update_controls")})
    if any(iid != instance_id and r.get("driver_id")==driver_id for iid,r in load_state()["integrations"].items()):
        raise RuntimeError("Driver identifier is already allocated to another instance")
    service = _connectivity_service()
    job.stage(60, "Capturing Remote registration baseline")
    known_remotes = set()
    if previous and "remotes" in _snapshots:
        known_remotes = {row["remote_id"] for row in api_registrations().get(instance_id, [])}
    if restore_state is not None and previous and current["driver_id"] != previous.get("driver_id"):
        raise RuntimeError("Recovered driver identity differs from backup")
    baseline = [] if restore_state is not None else service.capture(previous, current, job, known_remote_ids=known_remotes)
    if baseline:
        job.log(f"Captured {len(baseline)} matching Remote registration(s)")
    else:
        job.log("No reachable matching Remote registrations to validate")
    if image.startswith("sha256:") and prev.get("image"):
        current["image"] = prev["image"]

    original_state = existing.status if existing is not None and (advanced_runtime is not None or prepare_change is not None) else "running"
    desired = restore_state if restore_state is not None else original_state

    def prepare():
        job.stage(70, "Preparing runtime")
        _prepare_config_directory(image, cfg, job)
        volumes.update(_runtime_volumes(entry, instance_id, image, job))
        volumes.update(managed_mounts(RUNTIME_DATA_DIR / instance_id / "custom-mounts", runtime,
                                     _prepare_config_directory, image, job))
        if prepare_change is not None:
            prepare_change()
            _prepare_config_directory(image, cfg, job)
            volumes.update(_runtime_volumes(entry, instance_id, image, job))
            volumes.update(managed_mounts(RUNTIME_DATA_DIR / instance_id / "custom-mounts", runtime,
                                          _prepare_config_directory, image, job))

    def create():
        job.stage(75, "Waiting for port release")
        _wait_for_port_release(port, job)
        for mapping in runtime["ports"]:
            if mapping["protocol"] == "tcp":
                _wait_for_port_release(mapping["host"], job)
            elif _udp_bound(mapping["host"]):
                raise RuntimeError(f"UDP port {mapping['host']} is already occupied")
        job.stage(80, "Creating container")
        job.log(f"Creating container '{instance_id}' on port {port} ...")
        containers = get_docker().containers
        if desired in ("running", "restarting", "paused", "missing"):
            launch = containers.run
            run_kwargs["detach"] = True
        else:
            launch = containers.create
        return launch(
            image,
            name=instance_id,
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
                "uc.deployment.job": job.id,
            },
            **run_kwargs,
        )
    
    def verify(container):
        if desired not in ("running", "restarting", "paused", "missing"):
            if any(row.get("state") == "ACTIVE" or row.get("old_url") != row.get("new_url") for row in baseline):
                raise RuntimeError("Stopped container has a registration requiring live verification")
            container.reload()
            if container.status not in ("created", "exited"):
                raise RuntimeError("Stopped deployment did not remain stopped")
            current["image_id"] = container.image.id
            current["updated_at"] = datetime.now(timezone.utc).isoformat()
            job.log("Container created without starting; readiness will be checked when explicitly started")
            return
        job.stage(90, "Verifying Docker and Integration API startup")
        _verify_container_started(container, job, port)
        probe = _verify_application(port, entry, job)
        current["image_id"] = container.image.id
        job.stage(95, "Validating Remote connectivity")
        active = service.verify(baseline, job, expected_version=probe.get("driver_version"))
        if probe["status"] == "auth_required":
            if active:
                job.log("Authenticated connection confirmed by an active Remote")
            elif probe.get("protocol"):
                job.log("WARNING: UC API recognized; authenticated request could not be verified")
            elif previous and restore_state is None:
                raise RuntimeError("Protected WebSocket could not be verified by an active Remote; replacement refused")
            else:
                job.log("WARNING: WebSocket authentication required; complete registration and run Connection diagnostics")
        if desired == "paused":
            container.pause()
        current["updated_at"] = datetime.now(timezone.utc).isoformat()

    deploy(journal_root=DEPLOYMENT_DIR, job=job, instance_id=instance_id,
           previous=previous, existing=existing, paths=_deployment_paths(instance_id),
           baseline=baseline, lookup=_container_for, prepare=prepare, create=create,
           verify=verify, commit_record=lambda: record_integration(current),
           restore_record=_restore_deployment_record, remote_verify=service.verify,
           prior_ready=bool(existing and existing.status == "running" and prev.get("port")
                            and _tcp_port_accepting(int(prev["port"]))),
           verify_restored=_verify_restored_container,
           snapshot_callback=lambda journal: _archive_deployment(instance_id, journal, previous, existing))
    record_event("install", instance_id, f"{label} started on port {port} ({source})")
    _request_snapshots("remotes", "overview")
    job.log("Done.")


def do_install(entry: dict[str, Any], instance_id: str, ordinal: int, port: int,
               extra_env: dict[str, str], job: Job, version: str = "latest",
               reuse: bool = False, selection: str | None = None, prepare_change=None,
               advanced_runtime=None, force_source=False, record_patch=None):
    try:
        if _install_lock.locked():
            job.log("Another install is in progress — queued, waiting ...")
        with _install_lock:
            job.redact = tuple(extra_env.values())
            entry, advanced_runtime = _apply_saved_build_profile(entry, instance_id, advanced_runtime)
            if force_source:
                entry["external_runtime"] = {**(entry.get("external_runtime") or {}), "force_source_build": True}
            _assert_install_resources()
            job.stage(10, "Resolving version")
            version = version or "latest"
            selection = selection or ("latest" if version == "latest" else "pinned")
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
            if reuse and not patch_metadata and not entry.get("build_profile"):
                sib = next((r for iid, r in load_state()["integrations"].items()
                            if iid != instance_id
                            and r.get("integration_id") == entry["id"]
                            and r.get("version", "latest") == version
                            and r.get("image")), None)
                if sib:
                    job.log(f"Reusing image {sib['image']} from {sib.get('label', sib['id'])} "
                            f"({sib.get('source')})")
                    job.source_commit = sib.get("source_commit")
                    _run_container(entry, instance_id, ordinal, sib.get("image_id") or sib["image"], sib.get("source", "image"),
                                   port, extra_env, sib.get("entrypoint") or None, job, version,
                                   sib.get("stack"), selection=selection, prepare_change=prepare_change,
                                   advanced_runtime=advanced_runtime, record_patch=record_patch)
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
                           extra_env, entrypoint, job, version, stack, selection=selection,
                           prepare_change=prepare_change, advanced_runtime=advanced_runtime, record_patch=record_patch)
        job.finish("success")
    except Exception as exc:  # noqa: BLE001
        record_event("error", instance_id, scrub(f"install failed: {exc}",getattr(job,"redact",())))
        job.finish("error", f"ERROR: {exc}")


def do_reconfigure(rec: dict[str, Any], port: int, extra_env: dict[str, str], job: Job, advanced_runtime=None):
    """Re-run an existing instance with new port/env, reusing its resolved image."""
    try:
        job.stage(20, "Reconfiguring runtime")
        integration_id = rec.get("integration_id", rec["id"])
        entry = entry_from_record(rec)
        existing = _container_for(rec["instance_id"])
        image = (existing.image.id if existing and existing.image else rec.get("image_id")) or rec.get("image") or image_from_repo(rec.get("repository", ""))
        source = rec.get("source", "ghcr")
        entrypoint = rec.get("entrypoint") or None
        version = rec.get("version", "latest")
        desired = _desired_restore_state(rec["id"]) if existing is None else None
        _run_container(entry, rec["instance_id"], rec.get("instance", 1), image, source,
                       port, extra_env, entrypoint, job, version, rec.get("stack"),
                       advanced_runtime=advanced_runtime if advanced_runtime is not None else rec.get("advanced_runtime") or {}, restore_state=desired)
        if desired is not None:
            HISTORY.suspend(rec["id"], desired not in ("running", "restarting"))
        job.finish("success")
    except Exception as exc:  # noqa: BLE001
        job.finish("error", f"ERROR: {exc}")


def do_rebuild(rec: dict[str, Any], job: Job, version: str | None = None,
               preserve_selection: bool = False):
    """Force a fresh pull/build of an existing instance."""
    integration_id = rec.get("integration_id", rec["id"])
    entry = resolve_integration_entry(integration_id) or entry_from_record(rec)
    controls = rec.get("update_controls") or {}
    if controls.get("channel", "release") != "release" and (version is None or preserve_selection):
        return _rebuild_channel(rec, job, entry, controls, version)
    if not entry.get("repository"):
        job.finish("error", "ERROR: no source repository is stored for this integration")
        return
    selection = version_selection(rec) if preserve_selection or not version else None
    target = version or ("latest" if selection == "latest" else rec.get("version", "latest"))
    do_install(entry, rec["instance_id"], rec.get("instance", 1), int(rec["port"]),
               rec.get("env", {}), job, target, selection=selection)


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
            if _deployment_pending(instance_id):
                raise RuntimeError("Deployment recovery is required before replacing this archive")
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
    advanced_runtime: dict[str, Any] | None = None


class RebuildBody(BaseModel):
    version: str | None = None
    preserve_selection: bool = False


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


_sessions = Sessions()

def require_token(authorization: str | None = Header(default=None),
                  token: str | None = Query(default=None)) -> None:
    tok = token_val()
    if not tok:
        return
    supplied = None
    if authorization and authorization.lower().startswith("bearer "):
        supplied = authorization[7:].strip()
    supplied = supplied or token
    if not _sessions.valid(supplied, tok):
        raise HTTPException(status_code=401, detail="Invalid or missing token")


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------

app = FastAPI(title="UC External Integration Installer", version=APP_VERSION)


def _collect_health() -> dict[str, Any]:
    reg_ok, version, count = True, None, 0
    try:
        data = api_registry()
        version = data.get("version")
        count = len(data.get("integrations", []))
        reg_ok = bool(data["cache"]["updated_at"]) and not data.get("stale")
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


def _collect_update_status() -> dict[str, Any]:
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

@self_update_cached
def _collect_update_builds() -> dict[str, Any]:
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
@serialize_allocation
def api_update_apply(body: UpdateBody | None = None) -> dict[str, str]:
    _ensure_maintenance_idle()
    if not shutil.which("git"):
        raise HTTPException(500, "git is not installed on the host")
    ref = (body.ref if body else None)
    job = new_job("update", "self")
    threading.Thread(target=do_update, args=(job, ref), daemon=True).start()
    return {"job_id": job.id}


def _installed_ids() -> set[str]:
    return set(load_state()["integrations"].keys())


def _collect_registry(refresh: bool = False) -> dict[str, Any]:
    data = fetch_registry(force=refresh)
    return _registry_view(data)


def _registry_view(data):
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
        "stale": bool(_registry_service.error),
        "categories": list(cats.values()),
        "developers": devs,
        "integrations": items,
    }


def _collect_installed() -> list[dict[str, Any]]:
    state = load_state()
    if not docker_available():
        raise RuntimeError("Docker unavailable")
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
    _enqueue(job, {"action":"install","entry":entry,"ordinal":ordinal,"port":port,"env":body.env,"version":version,"reuse":ordinal>1})
    return {"job_id": job.id, "instance_id": instance_id, "integration_id": integration_id}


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
    _enqueue(job, {"action":"install","entry":entry,"ordinal":1,"port":port,"env":body.env,"version":body.version or "latest","reuse":False})
    return {"job_id": job.id, "instance_id": integration_id}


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
    _enqueue(job, {"action":"install","entry":entry,"ordinal":ordinal,"port":port,"env":body.env,"version":body.version or "latest","reuse":True})
    return {"job_id": job.id, "instance_id": instance_id}


@app.post("/api/instances/{instance_id}/config", dependencies=[Depends(require_token)])
@serialize_allocation
def api_config(instance_id: str, body: ConfigBody) -> dict[str, str]:
    rec = load_state()["integrations"].get(instance_id)
    if rec is None:
        raise HTTPException(404, "Instance is not installed")
    if not docker_available():
        raise HTTPException(503, "Docker is not available")
    _ensure_instance_idle(instance_id)
    port = resolve_port(body.port or int(rec.get("port") or 0), instance_id=instance_id)
    try:
        runtime = _validated_runtime(entry_from_record(rec), port,
                                     body.advanced_runtime if body.advanced_runtime is not None else rec.get("advanced_runtime"),
                                     check_devices=body.advanced_runtime is not None)
    except (ValueError,TypeError,OSError) as exc:
        raise HTTPException(400,str(exc))
    ports = _reserve_mappings(instance_id, runtime, rec)
    job = new_job("reconfigure", instance_id, port)
    job.extra_ports = ports
    _enqueue(job, {"action":"config","port":port,"env":body.env,"runtime":runtime,"expected":rec.get("updated_at")})
    return {"job_id": job.id}


@app.post("/api/instances/{instance_id}/rebuild", dependencies=[Depends(require_token)])
@serialize_allocation
def api_rebuild(instance_id: str, body: RebuildBody) -> dict[str, str]:
    rec = load_state()["integrations"].get(instance_id)
    if rec is None:
        raise HTTPException(404, "Instance is not installed")
    if not docker_available():
        raise HTTPException(503, "Docker is not available")
    if body.preserve_selection and body.version and apply_exclusions(rec,{"latest_version":body.version})["blocked"]:
        raise HTTPException(409,"Update is excluded, postponed or suspended; review Update controls")
    job = new_job("rebuild", instance_id, int(rec["port"]))
    _enqueue(job, {"action":"rebuild","version":body.version,"preserve":body.preserve_selection,"expected":rec.get("updated_at")})
    return {"job_id": job.id}


class AutoUpdateBody(BaseModel):
    enabled: bool


@app.post("/api/instances/{instance_id}/auto-update", dependencies=[Depends(require_token)])
@serialize_allocation
def api_auto_update(instance_id: str, body: AutoUpdateBody) -> dict[str, Any]:
    _ensure_instance_idle(instance_id)
    state = load_state()
    rec = state["integrations"].get(instance_id)
    if rec is None:
        raise HTTPException(404, "Instance is not installed")
    with _state_lock:
        state = load_state()
        rec = state["integrations"].get(instance_id)
        if rec is None:
            raise HTTPException(404, "Instance is not installed")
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
    live = {j.id:j.to_dict() for j in jobs}
    for row in _operations().jobs():
        live.setdefault(row["id"], row)
    return sorted(live.values(), key=lambda row:row["created"])


@app.get("/api/jobs/{job_id}", dependencies=[Depends(require_token)])
def api_job(job_id: str) -> dict[str, Any]:
    job = JOBS.get(job_id)
    if job is None:
        archived = _operations().get_job(job_id)
        if archived is None:
            raise HTTPException(404, "Unknown job")
        return archived
    return job.to_dict()


@serialize_allocation
def _lifecycle(instance_id: str, action: str) -> dict[str, str]:
    if not docker_available():
        raise HTTPException(503, "Docker is not available")
    _ensure_instance_idle(instance_id)
    _installed_record(instance_id)
    c = _owned_container(instance_id)
    if action == "stop":
        HISTORY.suspend(instance_id, True)
    getattr(c, action)()
    if action != "stop":
        HISTORY.suspend(instance_id, False)
    _request_snapshots("runtime", "stats", "overview")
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
def api_remove(instance_id: str, purge: bool = False, acknowledge_dependencies: bool = False):
    _ensure_instance_idle(instance_id)
    rec = _installed_record(instance_id)
    if rec.get("driver_id"):
        _guard_dependencies(rec["driver_id"], load_remotes().get("remotes", {}), acknowledge_dependencies)
    integration_id = rec.get("integration_id", instance_id)
    if not docker_available():
        raise HTTPException(503, "Docker is not available")
    c = _container_for(instance_id)
    if c is not None:
        c.reload()
        labels = (c.attrs.get("Config") or {}).get("Labels") or {}
        if labels.get(LABEL_MANAGED) != "managed" or labels.get(LABEL_INSTANCE, instance_id) != instance_id:
            raise HTTPException(409, "Container is not managed by this installer")
        c.remove(force=True)
    forget_integration(instance_id)
    HISTORY.forget(instance_id)
    if RESTORE_MANIFEST.exists():
        manifest = _restore_manifest_data()
        manifest.get("instances", {}).pop(instance_id, None)
        atomic_json(RESTORE_MANIFEST, manifest)
    if purge:
        _operations().remove_deployments(instance_id)
        try:
            for image in get_docker().images.list(name="uc-history/"+instance_id):
                for tag in image.tags:
                    if tag.startswith("uc-history/"+instance_id+":"):
                        get_docker().images.remove(tag,force=False)
        except Exception:
            pass
        shutil.rmtree(SNAPSHOT_DIR / instance_id, ignore_errors=True)
        shutil.rmtree(DATA_DIR / "config-history" / instance_id, ignore_errors=True)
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


def _collect_versions(integration_id: str) -> dict[str, Any]:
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


def _collect_updates() -> dict[str, Any]:
    out: dict[str, Any] = {}
    versions = _snapshot_value("versions", {})
    for integration_id, rec in load_state()["integrations"].items():
        try:
            entry = versions.get(rec.get("integration_id", integration_id), {})
            out[integration_id] = {**compute_update(rec, entry.get("versions", [])),
                                   "policy_mode":update_policy(rec).get("mode"),
                                   "controls":rec.get("update_controls") or {}}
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
        "net_rx": sum(int(n.get("rx_bytes", 0)) for n in st["networks"].values()) if st.get("networks") else None,
        "net_tx": sum(int(n.get("tx_bytes", 0)) for n in st["networks"].values()) if st.get("networks") else None,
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
                data[iid] = {"status": "missing", "record_updated_at":rec.get("updated_at")}
                continue
            state = c.attrs.get("State", {}) or {}
            docker_health = (state.get("Health") or {}).get("Status")
            data[iid] = {
                "status": c.status,
                "health": docker_health,
                "started_at": state.get("StartedAt"),
                "restart_count": c.attrs.get("RestartCount", 0),
                "record_updated_at": rec.get("updated_at"),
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
                for fut in cf.as_completed(futs):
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
    records = load_state()["integrations"]
    return {iid:stat for iid,stat in _stats_cache["data"].items()
            if iid in records and stat.get("record_updated_at")==records[iid].get("updated_at")}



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


def _remote_identity(remote):
    import hashlib
    return hashlib.sha256(json.dumps(remote, sort_keys=True).encode()).hexdigest()


def _collect_remote_snapshot():
    from concurrent.futures import ThreadPoolExecutor
    remotes = load_remotes()["remotes"]
    previous, _ = _snapshots["remotes"].read()
    previous = previous or {}
    def read_remote(item):
        rid, remote = item
        identity = _remote_identity(remote)
        started = time.monotonic()
        try:
            drivers = remote_all_drivers(remote, timeout=5.0, strict=True)
            advertise = remote.get("advertise_ip") or detect_host_ip(remote["host"])
            return rid, {"identity": identity, "drivers": drivers, "advertise": advertise,
                         "reachable": True, "latency_ms": round((time.monotonic()-started)*1000),
                         "updated_at": time.time()}
        except Exception:
            old = previous.get(rid, {})
            old = old if old.get("identity") == identity else {}
            return rid, {**old, "identity": identity, "reachable": False,
                         "error": "Remote unreachable", "latency_ms": None}
    if not remotes:
        return {}
    with ThreadPoolExecutor(max_workers=min(8, len(remotes))) as executor:
        return dict(executor.map(read_remote, remotes.items()))


def api_registrations() -> dict[str, list[dict[str, Any]]]:
    remotes = load_remotes()["remotes"]
    records = load_state()["integrations"]
    result = {iid: [] for iid in records}
    snapshot, _ = _snapshots["remotes"].read()
    for rid, remote in remotes.items():
        data = (snapshot or {}).get(rid, {})
        if data.get("identity") != _remote_identity(remote):
            continue
        drivers = [d for d in data.get("drivers", []) if isinstance(d, dict)]
        advertise = data.get("advertise")
        for iid, rec in records.items():
            entry = entry_from_record(rec)
            expected_url = build_driver_payload(entry, rec, advertise, int(rec.get("port") or 0))["driver_url"] if advertise else None
            driver = next((d for d in drivers if _driver_is_ours(d, rec, expected_url)), None)
            if driver:
                reported = driver.get("version")
                result[iid].append({"remote_id": rid, "remote_name": remote.get("name", rid),
                                    "version": str(reported or ""), "stale": not data.get("reachable"),
                                    "version_mismatch": bool(reported and rec.get("version") not in (None, "latest", "") and str(reported).lstrip("v") != str(rec.get("version")).lstrip("v"))})
    return result


@app.get("/api/remotes", dependencies=[Depends(require_token)])
def api_remotes_list() -> dict[str, Any]:
    data = load_remotes()
    return {
        "remotes": [_mask(r) for r in data["remotes"].values()],
        "active": data.get("active"),
    }


@app.post("/api/remotes", dependencies=[Depends(require_token)])
@serialize_allocation
def api_remotes_create(body: RemoteBody) -> dict[str, Any]:
    _ensure_system_idle()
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
@serialize_allocation
def api_remotes_update(rid: str, body: RemoteBody) -> dict[str, Any]:
    _ensure_system_idle()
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
@serialize_allocation
def api_remotes_delete(rid: str) -> dict[str, str]:
    _ensure_system_idle()
    with _remotes_lock:
        data = load_remotes()
        data["remotes"].pop(rid, None)
        if data.get("active") == rid:
            data["active"] = next(iter(data["remotes"]), None)
        save_remotes(data)
    return {"status": "removed"}


@app.post("/api/remotes/active", dependencies=[Depends(require_token)])
@serialize_allocation
def api_remotes_active(body: ActiveRemoteBody) -> dict[str, Any]:
    _ensure_system_idle()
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


def _collect_remotes_drivers(rid: str) -> Any:
    remote = _get_remote_or_404(rid)
    try:
        return remote_all_drivers(remote)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Remote error: {exc}")


@app.post("/api/remotes/{rid}/register", dependencies=[Depends(require_token)])
@serialize_allocation
def api_remotes_register(rid: str, body: RegisterBody) -> dict[str, Any]:
    _ensure_instance_idle(body.integration_id)
    remote = _get_remote_or_404(rid)
    rec = load_state()["integrations"].get(body.integration_id)
    if rec is None:
        raise HTTPException(404, "Instance is not installed")
    entry = entry_from_record(rec)
    port = int(rec.get("port"))
    advertise = body.advertise_ip or remote.get("advertise_ip") or detect_host_ip(remote["host"])
    if not advertise:
        raise HTTPException(
            400, "Could not determine this host's IP — set an advertise IP on the remote"
        )
    payload = build_driver_payload(entry, rec, advertise, port)

    # Never delete an existing driver to repair its endpoint: that may remove
    # configured entities and profile references. Route conflicts to explicit
    # non-destructive repair in the matrix.
    existing_driver: dict[str, Any] | None = None
    try:
        existing_driver = next(
            (
                d for d in remote_all_drivers(remote, timeout=10.0, strict=True)
                if isinstance(d, dict) and d.get("driver_id") == payload["driver_id"]
            ),
            None,
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Could not verify existing Remote registrations ({type(exc).__name__})") from exc

    replaced_stale = False
    if existing_driver is not None:
        existing_url = str(existing_driver.get("driver_url") or "")
        existing_type = str(existing_driver.get("driver_type") or "").upper()
        if existing_type != "EXTERNAL":
            raise HTTPException(409, "Driver ID belongs to a non-external driver")
        if existing_url == payload["driver_url"]:
            if existing_driver.get("version") != payload["version"]:
                refresh_remote_registrations(rec, rec, entry, None, only_remote=rid)
            state = existing_driver.get("driver_state") or existing_driver.get("state")
            with _remote_drivers_lock:
                _remote_drivers_cache.pop(rid, None)
            _request_snapshots("remotes", "overview")
            return {
                "ok": True,
                "driver_id": payload["driver_id"],
                "driver_url": payload["driver_url"],
                "confirmed": True,
                "driver_state": state,
                "remote_status": 409,
                "already_registered": True,
                "replaced_stale": False,
            }
        raise HTTPException(409, "Driver ID is already registered with a different endpoint. Review it in the Registration matrix and use Repair URL; existing entities will not be deleted.")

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


@app.delete("/api/remotes/{rid}/drivers/{driver_id}", dependencies=[Depends(require_token)])
@serialize_allocation
def api_remotes_unregister(rid: str, driver_id: str, acknowledge_dependencies: bool = False) -> dict[str, str]:
    for iid, rec in load_state()["integrations"].items():
        if rec.get("driver_id") == driver_id:
            _ensure_instance_idle(iid)
    remote = _get_remote_or_404(rid)
    _guard_dependencies(driver_id, {rid: remote}, acknowledge_dependencies)
    try:
        r = remote_request(remote, "DELETE", "/intg/drivers/" + quote(driver_id), timeout=15.0)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Could not reach remote: {exc}")
    if r.status_code in (200, 204):
        with _remote_drivers_lock:
            _remote_drivers_cache.pop(rid, None)
        record_event("register", None, f"unregistered {driver_id} from {remote.get('name', rid)}")
        return {"status": "unregistered", "driver_id": driver_id}
    raise HTTPException(502, f"Remote returned {r.status_code}")


# ---- native integration setup through the Remote Core API ------------------

class IntegrationSetupStartBody(BaseModel):
    setup_data: dict[str, str] = {}
    reconfigure: bool = False


class IntegrationSetupInputBody(BaseModel):
    input_values: dict[str, str] | None = None
    confirm: bool | None = None


def _integration_setup_target(rid: str, instance_id: str):
    remote = _get_remote_or_404(rid)
    rec = load_state()["integrations"].get(instance_id)
    if not rec:
        raise HTTPException(404, "Instance is not installed")
    driver_id = rec.get("driver_id")
    if not driver_id:
        raise HTTPException(409, "Instance has no driver ID; register it first")
    return remote, rec, str(driver_id)


def _integration_setup_request(remote, method, path, body=None, missing_ok=False):
    return setup_request(remote_request, remote, method, path, body, missing_ok)


def _expected_driver_url(remote, rec):
    advertise = remote.get("advertise_ip") or detect_host_ip(remote["host"])
    return build_driver_payload(entry_from_record(rec), rec, advertise, int(rec.get("port") or 0))["driver_url"] if advertise else None


def _integration_setup_metadata(remote, rec, driver_id):
    return setup_metadata(_integration_setup_request, _expected_driver_url, _driver_is_ours, remote, rec, driver_id)


def _setup_service():
    return SetupService(_integration_setup_request, _integration_setup_metadata, _request_snapshots)


def _integration_setup_response(data):
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


@app.get("/api/remotes/{rid}/instances/{instance_id}/setup", dependencies=[Depends(require_token)])
def api_integration_setup_metadata(rid: str, instance_id: str):
    remote, rec, driver_id = _integration_setup_target(rid, instance_id)
    return _integration_setup_response(_setup_service().describe(remote, rec, driver_id))


@app.post("/api/remotes/{rid}/instances/{instance_id}/setup", dependencies=[Depends(require_token)])
@serialize_allocation
def api_integration_setup_start(rid: str, instance_id: str, body: IntegrationSetupStartBody):
    _ensure_instance_idle(instance_id)
    remote, rec, driver_id = _integration_setup_target(rid, instance_id)
    data = _setup_service().start(remote, rec, driver_id, body.setup_data, body.reconfigure)
    _touch_setup_lease(instance_id,rid,data)
    return _integration_setup_response(data)


@app.get("/api/remotes/{rid}/instances/{instance_id}/setup/status", dependencies=[Depends(require_token)])
@serialize_allocation
def api_integration_setup_status(rid: str, instance_id: str):
    remote, _, driver_id = _integration_setup_target(rid, instance_id)
    data = _setup_service().status(remote, driver_id)
    _touch_setup_lease(instance_id,rid,data)
    return _integration_setup_response(data)


@app.put("/api/remotes/{rid}/instances/{instance_id}/setup", dependencies=[Depends(require_token)])
@serialize_allocation
def api_integration_setup_input(rid: str, instance_id: str, body: IntegrationSetupInputBody):
    _ensure_instance_idle(instance_id, allow_setup=True)
    _assert_setup_owner(instance_id,rid)
    remote, rec, driver_id = _integration_setup_target(rid, instance_id)
    data = _setup_service().input(remote, rec, driver_id, body.input_values, body.confirm)
    _touch_setup_lease(instance_id,rid,data)
    return _integration_setup_response(data)


@app.put("/api/remotes/{rid}/instances/{instance_id}/setup/keepalive", dependencies=[Depends(require_token)])
@serialize_allocation
def api_integration_setup_keepalive(rid: str, instance_id: str):
    _ensure_instance_idle(instance_id, allow_setup=True)
    _assert_setup_owner(instance_id,rid)
    remote, _, driver_id = _integration_setup_target(rid, instance_id)
    data = _setup_service().keepalive(remote, driver_id)
    if not isinstance(data,dict) or not data.get("state"):
        data = _setup_service().status(remote,driver_id)
    _touch_setup_lease(instance_id,rid,data)
    return _integration_setup_response(data)


@app.delete("/api/remotes/{rid}/instances/{instance_id}/setup", dependencies=[Depends(require_token)])
@serialize_allocation
def api_integration_setup_abort(rid: str, instance_id: str):
    _ensure_instance_idle(instance_id, allow_setup=True)
    _assert_setup_owner(instance_id,rid)
    remote, rec, driver_id = _integration_setup_target(rid, instance_id)
    data = _setup_service().abort(remote, rec, driver_id)
    _touch_setup_lease(instance_id,rid,{"state":"ABORTED"})
    return _integration_setup_response(data)


def _verify_restored_container(container, previous, job):
    if previous and previous.get("port"):
        _verify_container_started(container, job, int(previous["port"]))


def _recover_deployment(journal, job):
    return recover(journal, _deployment_paths(journal.data["instance_id"]), _container_for,
                   _restore_deployment_record, _connectivity_service().verify, job,
                   verify_restored=_verify_restored_container)


@app.get("/api/instances/{instance_id}/connectivity", dependencies=[Depends(require_token)])
def api_instance_connectivity(instance_id: str):
    rec = load_state()["integrations"].get(instance_id)
    pending = _deployment_pending(instance_id)
    if not rec and not pending:
        raise HTTPException(404, "Instance is not installed")
    with _jobs_lock:
        busy = any(j.integration_id == instance_id and j.status == "running" for j in JOBS.values())
    result = {"instance_id": instance_id, "checked_at": datetime.now(timezone.utc).isoformat(),
              "busy": busy, "recovery_pending": bool(pending),
              "recovery": [{"id": j.directory.name, "phase": j.data["phase"]} for j in pending],
              "remotes": []}
    if busy:
        result.update({k: connectivity_result("pending", "Deployment in progress") for k in ("container", "tcp", "websocket")})
        return _integration_setup_response(result)
    if not rec:
        rec = pending[0].data.get("previous") or {}
    try:
        container = _container_for(instance_id)
        if container is None:
            result["container"] = connectivity_result("error", "Container missing")
        else:
            container.reload()
            result["container"] = connectivity_result(
                "ok" if container.status == "running" else "error",
                str(container.status), restart_count=container.attrs.get("RestartCount", 0))
    except Exception as exc:
        result["container"] = connectivity_result("unknown", f"Docker query failed ({type(exc).__name__})")
    port = rec.get("port")
    result["tcp"] = tcp_probe(port) if port and result["container"]["status"] == "ok" else connectivity_result("unknown", "No running container to probe")
    result["websocket"] = websocket_probe(port, _runtime_ws_path(entry_from_record(rec))) if result["tcp"]["status"] == "ok" else connectivity_result("unknown", "TCP listener is unavailable")
    if rec.get("driver_id"):
        result["remotes"] = _connectivity_service().inspect(rec)
    return _integration_setup_response(result)


def _recovery_summary():
    with _jobs_lock:
        busy = {j.integration_id for j in JOBS.values() if j.status == "running"}
    return [{"instance_id": j.data["instance_id"], "phase": j.data["phase"]}
            for j in journals(DEPLOYMENT_DIR) if j.data["instance_id"] not in busy]


@app.get("/api/deployments/recovery", dependencies=[Depends(require_token)])
def api_deployments_recovery():
    return _integration_setup_response({"pending": _recovery_summary()})


def _do_deployment_recovery(instance_id, job):
    try:
        job.stage(30, "Restoring previous deployment or finalizing committed deployment")
        for journal in _deployment_pending(instance_id):
            _recover_deployment(journal, job)
        record_event("state", instance_id, "Deployment recovery completed")
        job.finish("success", "Deployment recovery completed")
    except Exception as exc:
        record_event("error", instance_id, f"Deployment recovery failed ({type(exc).__name__})")
        job.finish("error", f"Recovery incomplete: {type(exc).__name__}; original journal retained")


@app.post("/api/instances/{instance_id}/deployment-recovery", dependencies=[Depends(require_token)])
@serialize_allocation
def api_deployment_recovery(instance_id: str):
    if not _deployment_pending(instance_id):
        return {"pending": False}
    job = new_job("deployment-recovery", instance_id)
    threading.Thread(target=_do_deployment_recovery, args=(instance_id, job), daemon=True).start()
    return {"job_id": job.id, "pending": True}


# ---- P1 integration management ------------------------------------------------

def _installed_record(instance_id):
    rec = load_state()["integrations"].get(instance_id)
    if not rec:
        raise HTTPException(404, "Instance is not installed")
    return rec


def _management_core(rid, instance_id, require_match=True):
    remote = _get_remote_or_404(rid)
    rec = _installed_record(instance_id)
    core = CoreRead(remote_request, remote)
    if not rec.get("driver_id"):
        raise HTTPException(409, "Integration has no driver ID")
    try:
        driver = core.driver(rec["driver_id"])
    except Exception as exc:
        raise HTTPException(502, f"Remote Core API unavailable ({type(exc).__name__})")
    if driver is None:
        raise HTTPException(409, "Register this integration on the Remote first")
    expected = _expected_driver_url(remote, rec)
    if str(driver.get("driver_type") or "").upper() != "EXTERNAL":
        raise HTTPException(409, "Driver ID is not an external driver")
    if require_match and (not expected or driver.get("driver_url") != expected):
        raise HTTPException(409, "Registration endpoint does not match; review it in the matrix")
    return core, rec, driver, expected


def _guard_dependencies(driver_id, remotes, acknowledged):
    # All destructive entry points must either pass a fresh scan or explicitly
    # acknowledge the impact and possible unavailable configuration sections.
    if acknowledged:
        return
    report = dependencies(remote_request, remotes, driver_id)
    if not report["complete"] or report["reference_count"]:
        raise HTTPException(409, "Dependency review required before removal or unregistration")


@app.get("/api/registration-matrix", dependencies=[Depends(require_token)])
def api_registration_matrix():
    data = _snapshot_value("remotes", {}) or {}
    return _integration_setup_response(matrix(load_state()["integrations"],
        load_remotes().get("remotes", {}), data, _remote_identity,
        lambda rec, advertise: build_driver_payload(entry_from_record(rec), rec, advertise,
                                                     int(rec.get("port") or 0))["driver_url"] if advertise else None))


class RegistrationRepairBody(BaseModel):
    current_url: str | None = None  # compatibility for direct API clients
    registration_etag: str | None = None
    repair_url: bool = False


@app.post("/api/remotes/{rid}/instances/{instance_id}/reconnect", dependencies=[Depends(require_token)])
@serialize_allocation
def api_reconnect_integration(rid: str, instance_id: str, body: RegistrationRepairBody):
    _ensure_instance_idle(instance_id)
    core, rec, driver, expected = _management_core(rid, instance_id, require_match=not body.repair_url)
    actual = driver.get("driver_url")
    if body.repair_url:
        matches = (body.registration_etag == registration_etag(driver) if body.registration_etag
                   else actual == body.current_url)
        if not expected or not matches:
            raise HTTPException(409, "Registration changed; refresh the matrix and review again")
        if not _tcp_port_accepting(int(rec["port"])):
            raise HTTPException(409, "Integration listener is not available")
    try:
        session = core.get("/intg/setup/" + quote(rec["driver_id"]), missing=True)
        if isinstance(session, dict) and session.get("state") in ("NEW", "SETUP", "WAIT_USER_ACTION"):
            raise HTTPException(409, "Integration setup is in progress")
        if body.repair_url:
            response = remote_request(core.remote, "PATCH", "/intg/drivers/" + quote(rec["driver_id"]),
                                      json_body={"driver_url": expected}, timeout=20)
            response.raise_for_status()
        else:
            if driver.get("enabled") is False:
                raise HTTPException(409, "Driver is disabled on this Remote")
            instances = [instance for instance in core.instances(rec["driver_id"]) if instance.get("enabled") is not False]
            if not instances:
                raise HTTPException(409, "No enabled integration instances; complete native setup first")
            for instance in instances:
                response = remote_request(core.remote, "PUT", "/intg/instances/" +
                                          quote(instance["integration_id"]) + "?cmd=CONNECT", timeout=15)
                response.raise_for_status()
        latest = core.driver(rec["driver_id"])
        if not latest or latest.get("driver_url") != expected:
            raise HTTPException(502, "Remote did not confirm the expected registration URL")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(502, f"Remote reconnect or repair failed ({type(exc).__name__})")
    finally:
        _request_snapshots("remotes", "overview")
    record_event("register", instance_id, f"registration {'repaired' if body.repair_url else 'reconnect requested'} on {rid}")
    return {"driver_state": latest.get("driver_state"), "driver_url": expected, "version": latest.get("version")}


@app.get("/api/instances/{instance_id}/dependencies", dependencies=[Depends(require_token)])
def api_instance_dependencies(instance_id: str, remote_id: str | None = None):
    rec = _installed_record(instance_id)
    remotes = {remote_id: _get_remote_or_404(remote_id)} if remote_id else load_remotes().get("remotes", {})
    return _integration_setup_response(dependencies(remote_request, remotes, rec.get("driver_id") or instance_id))


@app.get("/api/remotes/{rid}/drivers/{driver_id}/dependencies", dependencies=[Depends(require_token)])
def api_driver_dependencies(rid: str, driver_id: str):
    return _integration_setup_response(dependencies(remote_request, {rid: _get_remote_or_404(rid)}, driver_id))


@app.get("/api/remotes/{rid}/instances/{instance_id}/entities", dependencies=[Depends(require_token)])
def api_integration_entities(rid: str, instance_id: str):
    core, rec, _, _ = _management_core(rid, instance_id)
    try:
        return _integration_setup_response(core.entities(rec["driver_id"]))
    except Exception as exc:
        raise HTTPException(502, f"Entity discovery failed ({type(exc).__name__})")


@app.get("/api/remotes/{rid}/instances/{instance_id}/entities/{entity_id}/commands", dependencies=[Depends(require_token)])
def api_entity_commands(rid: str, instance_id: str, entity_id: str):
    core, rec, _, _ = _management_core(rid, instance_id)
    try:
        entity = core.owned_entity(rec["driver_id"], entity_id)
        commands = command_definitions(core, entity_id)
        return _integration_setup_response({"entity": entity_view(entity), "commands": commands})
    except PermissionError:
        raise HTTPException(403, "Entity does not belong to this integration or command discovery is unauthorized")
    except Exception as exc:
        raise HTTPException(502, f"Entity command discovery failed ({type(exc).__name__})")


class TestCommandBody(BaseModel):
    command_id: str
    params: dict[str, Any] = {}
    confirmed: bool = False


@app.put("/api/remotes/{rid}/instances/{instance_id}/entities/{entity_id}/command", dependencies=[Depends(require_token)])
@serialize_allocation
def api_test_entity_command(rid: str, instance_id: str, entity_id: str, body: TestCommandBody):
    _ensure_instance_idle(instance_id)
    if not body.confirmed:
        raise HTTPException(400, "Explicit command confirmation is required")
    if len(json.dumps(body.params)) > 16000:
        raise HTTPException(400, "Command parameters too large")
    core, rec, _, _ = _management_core(rid, instance_id)
    try:
        core.owned_entity(rec["driver_id"], entity_id)
        available = {x["id"] for x in command_definitions(core, entity_id)}
        if body.command_id not in available:
            raise HTTPException(400, "Command is not supported by this entity")
        response = remote_request(core.remote, "PUT", "/entities/" + quote(entity_id) + "/command",
                                  json_body={"cmd_id": body.command_id, "params": body.params}, timeout=20)
        response.raise_for_status()
    except HTTPException:
        raise
    except PermissionError:
        raise HTTPException(403, "Entity command is not authorized")
    except Exception as exc:
        raise HTTPException(502, f"Remote did not confirm command execution ({type(exc).__name__})")
    record_event("state", instance_id, f"entity command test: {body.command_id} on {rid}")
    return {"accepted": True}


class WebUIBody(BaseModel):
    url: str = ""
    port: int | None = None
    path: str = "/"
    scheme: str = "http"
    embed: bool = False


@app.get("/api/instances/{instance_id}/web-ui", dependencies=[Depends(require_token)])
def api_instance_web_ui(instance_id: str):
    rec = _installed_record(instance_id)
    candidates = _web_ui_candidates(instance_id, rec)
    return _integration_setup_response({"settings": rec.get("web_ui") or {}, "candidates": candidates})


@app.put("/api/instances/{instance_id}/web-ui", dependencies=[Depends(require_token)])
@serialize_allocation
def api_save_instance_web_ui(instance_id: str, body: WebUIBody):
    _ensure_instance_idle(instance_id)
    try:
        settings = validate_web_ui(body.url, body.port, body.path, body.scheme, body.embed)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    with _state_lock:
        state = load_state()
        rec = state["integrations"].get(instance_id)
        if not rec:
            raise HTTPException(404, "Instance is not installed")
        rec["web_ui"] = settings
        save_state(state)
    return {"settings": settings}


@app.get("/api/instances/{instance_id}/web-ui/discover", dependencies=[Depends(require_token)])
def api_discover_instance_web_ui(instance_id: str):
    rec = _installed_record(instance_id)
    _ensure_instance_idle(instance_id)
    container = _container_for(instance_id)
    if container is None:
        raise HTTPException(404, "Container not found")
    return _integration_setup_response(discover_web_ui(container, rec.get("port")))


_release_notes = ReleaseNotes(_gh, owner_repo)


@app.get("/api/instances/{instance_id}/release-notes", dependencies=[Depends(require_token)])
def api_instance_release_notes(instance_id: str, tag: str = Query(..., min_length=1, max_length=200)):
    rec = _installed_record(instance_id)
    return _integration_setup_response(_release_notes.get(rec.get("repository") or "", tag, rec.get("version")))


# Batch updates use the existing per-instance job reservations and P0
# transactional deployment. They never bypass the normal rebuild pipeline.
_batches = {}
_batches_lock = threading.Lock()


class BatchItemBody(BaseModel):
    instance_id: str
    version: str


class BatchUpdateBody(BaseModel):
    items: list[BatchItemBody]
    stop_on_error: bool = True


def _recover_update_batches():
    store = _operations()
    for saved in store.batches():
        if saved.get("status") != "running":
            continue
        def restored_job(identity, kind, iid, port=None):
            data = store.get_job(identity) or {}
            job = Job(kind, iid)
            job.id = identity
            job.created = data.get("created", time.time())
            job.port = port
            job.lines = data.get("lines", [])
            job.persistent = True
            return job
        parent = restored_job(saved["id"], "batch-update", "batch:"+saved["id"])
        items = []
        outcomes = {}
        for row in saved["items"]:
            iid = row["instance_id"]
            rec = load_state()["integrations"].get(iid) or {}
            child = restored_job(row["job_id"], "batch-member", iid, row.get("port",rec.get("port")))
            outcome = row["outcome"]
            persisted = store.get_job(child.id) or {}
            if outcome == "running":
                outcome = "success" if persisted.get("status") == "success" else "error"
            if outcome == "queued" and (not rec or iid in [j.integration_id for j in JOBS.values() if j.status=="running"]):
                outcome = "error"
            if outcome == "queued":
                JOBS[child.id] = child
                child.persist()
            else:
                child.status = "success" if outcome == "success" else "error"
                child.progress = 100 if outcome == "success" else row.get("progress",0)
                child.persist()
            items.append({**row,"job":child})
            outcomes[iid] = outcome
        JOBS[parent.id] = parent
        parent.persist()
        batch = Batch(parent,items,saved["stop_on_error"],persist=store.save_batch)
        batch.outcomes.update(outcomes)
        if saved.get("stop_requested"):
            batch.stopping.set()
        batch.save()
        with _batches_lock:
            _batches[parent.id] = batch
        threading.Thread(target=_batch_update_worker,args=(batch,),daemon=True).start()


def _batch_update_worker(batch):
    _startup_ready.wait()
    def execute(item):
        rec = _installed_record(item["instance_id"])
        if str(rec.get("version") or "latest") != item["installed_version"]:
            raise RuntimeError("Installed version changed after batch review")
        if apply_exclusions(rec,{"latest_version":item["version"]})["blocked"]:
            raise RuntimeError("Update excluded since batch review")
        if _deployment_pending(item["instance_id"]):
            raise RuntimeError("Deployment recovery required")
        do_rebuild(rec, item["job"], version=item["version"], preserve_selection=True)
    batch.run(execute)


@app.post("/api/update-batches", dependencies=[Depends(require_token)])
@serialize_allocation
def api_create_update_batch(body: BatchUpdateBody):
    if not body.items or len(body.items) > 100:
        raise HTTPException(400, "Select between 1 and 100 updates")
    ids = [row.instance_id for row in body.items]
    if len(ids) != len(set(ids)):
        raise HTTPException(400, "Duplicate integration in update selection")
    if not docker_available():
        raise HTTPException(503, "Docker is not available")
    if "updates" in _snapshots:
        meta = _cached_meta("updates")
        if not meta.get("updated_at") or meta.get("error"):
            raise HTTPException(409, "Update snapshot unavailable or stale; check for updates first")
    if "registry" in _snapshots and (_snapshot_value("registry", {}) or {}).get("stale"):
        raise HTTPException(409, "Registry information is stale; check for updates first")
    current = api_updates()
    records = load_state()["integrations"]
    selections = []
    for row in body.items:
        rec = records.get(row.instance_id)
        update = current.get(row.instance_id) or {}
        if not rec or not update.get("update_available") or update.get("latest_version") != row.version or update.get("blocked"):
            raise HTTPException(409, "Update availability changed; refresh and review again")
        _ensure_instance_idle(row.instance_id)
        selections.append({"instance_id": row.instance_id, "name": rec.get("label") or row.instance_id,
                           "installed_version": rec.get("version") or "latest", "version": row.version, "port": rec["port"]})
    parent = new_job("batch-update", "batch:" + uuid.uuid4().hex)
    created = []
    try:
        for item in selections:
            item["job"] = new_job("batch-member", item["instance_id"], int(item["port"]))
            created.append(item["job"])
    except Exception:
        for job in created:
            job.finish("error", "Batch reservation cancelled")
        parent.finish("error", "Batch reservation failed")
        raise
    batch = Batch(parent, selections, body.stop_on_error, persist=_operations().save_batch)
    batch.save()
    with _batches_lock:
        if len(_batches) >= 50:
            for key, old in list(_batches.items()):
                if old.parent.status != "running":
                    _batches.pop(key)
                    break
        _batches[parent.id] = batch
    threading.Thread(target=_batch_update_worker, args=(batch,), daemon=True).start()
    return batch.view()


@app.get("/api/update-batches", dependencies=[Depends(require_token)])
def api_update_batches():
    with _batches_lock:
        return {"batches": [b.view() for b in reversed(list(_batches.values()))]}


@app.get("/api/update-batches/{batch_id}", dependencies=[Depends(require_token)])
def api_update_batch(batch_id: str):
    with _batches_lock:
        batch = _batches.get(batch_id)
    if batch is None:
        raise HTTPException(404, "Update batch not found")
    return batch.view()


@app.post("/api/update-batches/{batch_id}/stop", dependencies=[Depends(require_token)])
def api_stop_update_batch(batch_id: str):
    with _batches_lock:
        batch = _batches.get(batch_id)
    if batch is None:
        raise HTTPException(404, "Update batch not found")
    if batch.parent.status == "running":
        batch.stop()
    return batch.view()


# ---- P2 advanced runtime, monitoring and encrypted recovery -----------------

def _validated_runtime(entry, port, value, check_devices=False):
    profile = external_runtime_profile(entry)
    builtin = profile.get("persistent_mounts") or []
    targets = [m.get("target") for m in builtin if isinstance(m, dict) and isinstance(m.get("target"), str)]
    if value and value.get("mounts") and any(isinstance(m, dict) and m.get("name") == "custom-mounts" for m in builtin):
        raise ValueError("Integration uses reserved custom-mounts storage")
    return normalize_runtime(value, port, targets, check_devices=check_devices)


def _udp_bound(port):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.bind(("0.0.0.0", int(port)))
            return False
        except OSError:
            return True


def _reserve_mappings(iid, runtime, old):
    requested = {(p["host"], p["protocol"]) for p in runtime["ports"]}
    previous = {(p["host"], p["protocol"]) for p in (old.get("advanced_runtime") or {}).get("ports", [])}
    for other, rec in load_state()["integrations"].items():
        if other == iid:
            continue
        claimed = {(rec.get("port"), "tcp")} | {(p["host"], p["protocol"]) for p in (rec.get("advanced_runtime") or {}).get("ports", [])}
        if requested & claimed:
            raise HTTPException(409, "Additional port is reserved by another integration")
    with _jobs_lock:
        for j in JOBS.values():
            if j.integration_id != iid and j.status == "running":
                claimed = {(j.port, "tcp")} | getattr(j, "extra_ports", set())
                if claimed & requested:
                    raise HTTPException(409, "Additional port is reserved by an active job")
    for port, protocol in requested - previous:
        if (_host_port_bound(port) if protocol == "tcp" else _udp_bound(port)):
            raise HTTPException(409, f"Additional {protocol.upper()} port {port} is occupied")
    return requested


def _owned_container(iid, required=True):
    c = _container_for(iid)
    if c is None:
        if required:
            raise HTTPException(404, "Container not found")
        return None
    c.reload()
    labels = (c.attrs.get("Config") or {}).get("Labels") or {}
    if labels.get(LABEL_MANAGED) != "managed" or labels.get(LABEL_INSTANCE, iid) != iid:
        raise HTTPException(409, "Container is not managed by this installer")
    return c


def _restore_manifest_data():
    if RESTORE_MANIFEST.exists():
        return json.loads(RESTORE_MANIFEST.read_text())
    return {"instances": {}}


def _desired_restore_state(iid):
    row = _restore_manifest_data().get("instances", {}).get(iid)
    if row:
        state = row.get("state")
        return state if state in ("running", "restarting", "paused") else "exited"
    return None


def _reconfigure_extended(rec, job, runtime=None, prepare_change=None):
    try:
        iid = rec["id"]
        c = _owned_container(iid, required=False)
        image = c.image.id if c else rec.get("image_id") or rec.get("image")
        if not image:
            raise RuntimeError("No retained image; rebuild integration first")
        desired = _desired_restore_state(iid) if c is None else None
        if c is None and desired is None:
            raise RuntimeError("Container missing; rebuild integration first")
        _run_container(entry_from_record(rec), iid, rec.get("instance", 1), image, rec.get("source", "image"),
                       int(rec["port"]), rec.get("env") or {}, rec.get("entrypoint") or None, job,
                       rec.get("version") or "latest", rec.get("stack"), selection=version_selection(rec),
                       advanced_runtime=runtime, prepare_change=prepare_change, restore_state=desired)
        job.finish("success")
    except Exception as exc:
        job.finish("error", f"Advanced configuration failed: {exc}")


class AdvancedRuntimeBody(BaseModel):
    settings: dict[str, Any]


@app.get("/api/instances/{instance_id}/advanced-runtime", dependencies=[Depends(require_token)])
def api_advanced_runtime(instance_id: str):
    rec = _installed_record(instance_id)
    return _integration_setup_response({"settings": _validated_runtime(entry_from_record(rec), rec["port"], rec.get("advanced_runtime"))})


@app.put("/api/instances/{instance_id}/advanced-runtime", dependencies=[Depends(require_token)])
@serialize_allocation
def api_save_advanced_runtime(instance_id: str, body: AdvancedRuntimeBody):
    _ensure_instance_idle(instance_id)
    rec = _installed_record(instance_id)
    try:
        runtime = _validated_runtime(entry_from_record(rec), rec["port"], body.settings, check_devices=True)
    except (ValueError, TypeError, OSError) as exc:
        raise HTTPException(400, str(exc))
    if not docker_available():
        raise HTTPException(503, "Docker is not available")
    ports = _reserve_mappings(instance_id, runtime, rec)
    job = new_job("advanced-config", instance_id, int(rec["port"]))
    job.extra_ports = ports
    threading.Thread(target=_reconfigure_extended, args=(rec, job, runtime), daemon=True).start()
    return {"job_id": job.id}


@app.get("/api/instances/{instance_id}/container-inspection", dependencies=[Depends(require_token)])
def api_container_inspection(instance_id: str, reveal_environment: bool = False):
    _installed_record(instance_id)
    return _integration_setup_response(inspection(_owned_container(instance_id), reveal_environment))


def _config_root(iid):
    _installed_record(iid)
    instance_name(iid)
    return CONFIG_DIR / iid


@app.get("/api/instances/{instance_id}/config-files", dependencies=[Depends(require_token)])
def api_config_files(instance_id: str):
    try:
        return _integration_setup_response(config_files(_config_root(instance_id)))
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/instances/{instance_id}/config-file", dependencies=[Depends(require_token)])
def api_read_config_file(instance_id: str, path: str):
    try:
        return _integration_setup_response(read_config(_config_root(instance_id), path))
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc))


class ConfigFileBody(BaseModel):
    path: str
    content: str
    etag: str


def _config_history_root(iid):
    return private_dir(private_dir(DATA_DIR / "config-history") / instance_name(iid))


def _save_file_version(iid, path, previous):
    root = _config_history_root(iid)
    version = f"{time.time_ns()}-{uuid.uuid4().hex[:8]}.json"
    atomic_json(root / version, {"path": path, "content": previous["content"], "etag": previous["etag"],
                                 "created_at": time.time()})
    for item in sorted(root.glob("*.json"), reverse=True)[50:]:
        item.unlink()


@app.get("/api/instances/{instance_id}/config-file-history", dependencies=[Depends(require_token)])
def api_config_file_history(instance_id: str, path: str):
    _installed_record(instance_id)
    rows = []
    for item in sorted(_config_history_root(instance_id).glob("*.json"), reverse=True):
        if item.is_symlink():
            continue
        data = json.loads(item.read_text())
        if data.get("path") == path:
            rows.append({"id": item.stem, "created_at": data["created_at"], "etag": data["etag"]})
    return _integration_setup_response({"versions": rows})


@app.get("/api/instances/{instance_id}/config-file-history/{version_id}", dependencies=[Depends(require_token)])
def api_config_file_version(instance_id: str, version_id: str):
    _installed_record(instance_id)
    if not re.fullmatch(r"\d+-[a-f0-9]{8}", version_id):
        raise HTTPException(400, "Invalid file version")
    path = _config_history_root(instance_id) / (version_id + ".json")
    if not path.is_file() or path.is_symlink():
        raise HTTPException(404, "File version not found")
    return _integration_setup_response(json.loads(path.read_text()))


@app.put("/api/instances/{instance_id}/config-file", dependencies=[Depends(require_token)])
@serialize_allocation
def api_write_config_file(instance_id: str, body: ConfigFileBody):
    _ensure_instance_idle(instance_id)
    rec = _installed_record(instance_id)
    root = _config_root(instance_id)
    try:
        previous = read_config(root, body.path)
        if previous["etag"] != body.etag:
            raise HTTPException(409, "Configuration changed; reload before saving")
        validate_text(body.path, body.content)
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc))
    if not docker_available():
        raise HTTPException(503, "Docker is not available")
    def prepare():
        old = read_config(root, body.path)
        if old["etag"] != body.etag:
            raise RuntimeError("Configuration changed before the container stopped")
        _save_file_version(instance_id, body.path, old)
        write_config(root, body.path, body.content, body.etag)
    job = new_job("config-file-edit", instance_id, int(rec["port"]))
    threading.Thread(target=_reconfigure_extended, args=(rec, job, None, prepare), daemon=True).start()
    return {"job_id": job.id}


@app.get("/api/storage", dependencies=[Depends(require_token)])
def api_storage():
    rows = []
    records = load_state()["integrations"]
    for iid, rec in records.items():
        image_size = None
        try:
            image = get_docker().images.get(rec.get("image_id") or rec.get("image"))
            image_size = image.attrs.get("Size")
        except Exception:
            pass
        rows.append({"id": iid, "name": rec.get("label") or iid, "image_bytes": image_size,
                     "image_id": rec.get("image_id"),
                     "source_bytes": tree_size(APPS_DIR / (rec.get("integration_id") or iid)),
                     "config_bytes": tree_size(CONFIG_DIR / iid),
                     "runtime_bytes": tree_size(RUNTIME_DATA_DIR / iid),
                     "file_history_bytes": tree_size(DATA_DIR / "config-history" / iid),
                     "snapshot_bytes": tree_size(SNAPSHOT_DIR / iid)})
    disk = shutil.disk_usage(DATA_DIR)
    return _integration_setup_response({"instances": rows, "backup_bytes": sum(p.stat().st_size for p in backup_files(BACKUP_DIR)),
                                       "monitoring_bytes": sum(p.stat().st_size for p in DATA_DIR.glob("monitoring.sqlite3*") if p.is_file()),
                                       "disk": {"total": disk.total, "free": disk.free}})


class RepositoryCredentialBody(BaseModel):
    repository: str
    token: str = ""


@app.get("/api/repository-credentials", dependencies=[Depends(require_token)])
def api_repository_credentials():
    return _integration_setup_response({"repositories": sorted(REPO_CREDENTIALS.load())})


@app.put("/api/repository-credentials", dependencies=[Depends(require_token)])
@serialize_allocation
def api_save_repository_credentials(body: RepositoryCredentialBody):
    _ensure_maintenance_idle()
    key = repo_key(normalize_repository_url(body.repository))
    if not key:
        raise HTTPException(400, "A GitHub HTTPS repository is required")
    try:
        REPO_CREDENTIALS.save(key, body.token)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"repository": key, "configured": bool(body.token)}


@app.get("/api/metrics/history", dependencies=[Depends(require_token)])
def api_metrics_history(hours: int = Query(24, ge=1, le=720), ids: str = ""):
    records = load_state()["integrations"]
    wanted = list(dict.fromkeys(ids.split(","))) if ids else list(records)[:20]
    wanted = [iid for iid in wanted if iid in records]
    if len(wanted) > 40:
        raise HTTPException(400, "Select at most 40 integrations")
    result = HISTORY.query(wanted, hours)
    result["instances"] = [{"id": iid, "name": records[iid].get("label") or iid} for iid in wanted]
    return _integration_setup_response(result)


class RecoveryPolicyBody(BaseModel):
    policy: dict[str, Any]
    reset: bool = False


@app.get("/api/instances/{instance_id}/recovery-policy", dependencies=[Depends(require_token)])
def api_recovery_policy(instance_id: str):
    _installed_record(instance_id)
    return _integration_setup_response(HISTORY.recovery(instance_id))


@app.put("/api/instances/{instance_id}/recovery-policy", dependencies=[Depends(require_token)])
@serialize_allocation
def api_save_recovery_policy(instance_id: str, body: RecoveryPolicyBody):
    _ensure_instance_idle(instance_id)
    _installed_record(instance_id)
    try:
        policy = normalize_policy(body.policy)
        container = _owned_container(instance_id, required=False) if policy["enabled"] else None
        row = HISTORY.set_policy(instance_id, policy, body.reset)
        if policy["enabled"] and not row["suspended"] and not row["attempts"]:
            if container is None or container.status not in ("running", "restarting"):
                HISTORY.suspend(instance_id, True)
        return HISTORY.recovery(instance_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


def _recovery_reason(rec):
    """Distinguish verified failures from auth-required, idle, setup and unreachable Remotes."""
    c = _owned_container(rec["id"], required=False)
    if c is None:
        return None, []
    if c.status in ("dead", "restarting") or (c.status == "exited" and c.attrs.get("State", {}).get("ExitCode") not in (0, None)):
        return "container", []
    if c.status != "running":
        return None, []
    if (c.attrs.get("State", {}).get("Health") or {}).get("Status") == "unhealthy":
        return "container", []
    if tcp_probe(rec["port"])["status"] != "ok":
        return "protocol", []
    probe = websocket_probe(rec["port"], _runtime_ws_path(entry_from_record(rec)), timeout=4)
    if probe["status"] == "error":
        return "protocol", []
    bad = []
    for row in _connectivity_service().inspect(rec):
        if row["registration"]["status"] != "ok" or row["connection"]["status"] != "error":
            continue
        try:
            core, _, driver, _ = _management_core(row["remote_id"], rec["id"])
            if driver.get("enabled") is not False and any(i.get("enabled") is not False for i in core.instances(rec["driver_id"])):
                bad.append(row["remote_id"])
        except Exception:
            continue
    return ("remote" if bad else None), bad


def _recovery_setup_idle(rec):
    for remote in load_remotes().get("remotes", {}).values():
        core = CoreRead(remote_request, remote)
        try:
            driver = core.driver(rec["driver_id"])
            if not driver or driver.get("driver_url") != _expected_driver_url(remote, rec):
                continue
            session = core.get("/intg/setup/" + quote(rec["driver_id"]), missing=True)
            if isinstance(session, dict) and session.get("state") in ("NEW", "SETUP", "WAIT_USER_ACTION"):
                return False
        except Exception:
            # Unknown or offline Remotes are not grounds for an automatic recovery action.
            continue
    return True


def _recovery_worker(rec, job, action, bad_remotes):
    iid = rec["id"]
    try:
        if not _recovery_setup_idle(rec):
            raise RuntimeError("Native setup is in progress")
        probe = None
        if action == "restart":
            c = _owned_container(iid)
            job.stage(30, "Restarting unhealthy container")
            c.restart(timeout=15)
            _verify_container_started(c, job, int(rec["port"]))
            probe = _verify_application(int(rec["port"]), entry_from_record(rec), job)
        else:
            job.stage(30, "Reconnecting matching Remote registrations")
            for rid in bad_remotes:
                core, _, driver, _ = _management_core(rid, iid)
                if driver.get("enabled") is False:
                    continue
                for instance in core.instances(rec["driver_id"]):
                    if instance.get("enabled") is not False:
                        response = remote_request(core.remote, "PUT", "/intg/instances/" +
                            quote(instance["integration_id"]) + "?cmd=CONNECT", timeout=15)
                        response.raise_for_status()
        if bad_remotes:
            deadline = time.monotonic() + 30
            while True:
                live = {r["remote_id"]: r for r in _connectivity_service().inspect(rec)}
                if all(live.get(rid, {}).get("registration", {}).get("status") == "ok"
                       and live[rid]["connection"]["status"] in ("ok", "idle") for rid in bad_remotes):
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError("Remote reconnection could not be verified")
                time.sleep(2)
        reason, _ = _recovery_reason(rec)
        if reason:
            raise RuntimeError("Recovery action completed but failure is still present")
        message = ("Restart completed; authenticated driver request remains unverified"
                   if probe and probe.get("status") == "auth_required" else "Recovery checks passed")
        HISTORY.outcome(iid, message)
        record_event("state", iid, message)
        job.finish("success", message)
    except Exception as exc:
        HISTORY.outcome(iid, f"Recovery incomplete ({type(exc).__name__})")
        record_event("error", iid, f"Automatic recovery incomplete ({type(exc).__name__})")
        job.finish("error", f"Automatic recovery incomplete: {exc}")


def _check_recovery(iid, rec):
    row = HISTORY.recovery(iid)
    if not row["policy"]["enabled"] or row["suspended"] or row["latched"]:
        return
    try:
        _ensure_instance_idle(iid)
        reason, bad = _recovery_reason(rec)
        if reason and not _recovery_setup_idle(rec):
            return
        with _allocation_lock:
            _ensure_instance_idle(iid)
            current = load_state()["integrations"].get(iid)
            if not current or current.get("updated_at") != rec.get("updated_at"):
                return
            action = HISTORY.observe(iid, reason)
            if not action:
                return
            job = new_job("automatic-recovery", iid, int(rec["port"]))
        threading.Thread(target=_recovery_worker, args=(rec, job, action, bad), daemon=True).start()
    except Exception:
        return


# ---- scheduled encrypted backup and disaster recovery -----------------------

_backup_schedule_lock = threading.Lock()
_backup_tickets = {}
_backup_tickets_lock = threading.Lock()


def _backup_schedule():
    try:
        return vault_read(BACKUP_SCHEDULE_FILE)
    except FileNotFoundError:
        return schedule_settings({})


def _backup_metadata(records):
    return {"settings.json": load_settings(), "remotes.json": load_remotes(),
            "alerts.json": load_alert_settings(), "repository-credentials.json": REPO_CREDENTIALS.load(),
            "backup-destination.json": _backup_destination(),
            "build-profiles.json": _build_profiles(),
            "recovery-policies.json": HISTORY.export_policies(records)}


def _backup_destination():
    try:
        return vault_read(BACKUP_DESTINATION_FILE)
    except FileNotFoundError:
        return {"kind": "none"}


def _backup_job(job, password, scheduled):
    try:
        records = load_state()["integrations"]
        filename = create_backup(BACKUP_DIR, BACKUP_FREEZE_FILE, records, _backup_metadata(records),
                                 {"config": CONFIG_DIR, "integration-data": RUNTIME_DATA_DIR, "apps": APPS_DIR},
                                 get_docker(), _container_for, password, job)
        with _backup_schedule_lock:
            schedule = _backup_schedule()
            if scheduled:
                schedule.update({"last_success": time.time(), "last_error": ""})
                vault_write(BACKUP_SCHEDULE_FILE, schedule)
            if schedule.get("enabled"):
                prune_backups(BACKUP_DIR, schedule["retain"])
        destination = _backup_destination()
        if destination.get("kind") != "none":
            try:
                job.stage(95, "Copying encrypted backup to configured destination")
                copy_backup(BACKUP_DIR / filename, destination)
                job.log("Encrypted backup copied to configured destination")
            except Exception as exc:
                message = f"Local archive {filename} saved; destination copy failed ({type(exc).__name__})"
                if scheduled:
                    with _backup_schedule_lock:
                        schedule = _backup_schedule()
                        schedule["last_error"] = message
                        vault_write(BACKUP_SCHEDULE_FILE, schedule)
                record_event("error", None, "Backup destination copy failed; local archive retained")
                job.finish("error", message)
                return
        record_event("state", None, "Encrypted disaster backup created")
        job.finish("success", filename)
    except Exception as exc:
        if scheduled:
            with _backup_schedule_lock:
                schedule = _backup_schedule()
                schedule["last_error"] = f"Backup failed ({type(exc).__name__})"
                vault_write(BACKUP_SCHEDULE_FILE, schedule)
        record_event("error", None, f"Encrypted backup failed ({type(exc).__name__})")
        job.finish("error", f"Backup failed: {type(exc).__name__}; check available disk and Docker state")


def _queue_backup(password, scheduled=False):
    if not isinstance(password, str) or not 12 <= len(password) <= 1024:
        raise HTTPException(400, "Passphrase must contain 12–1024 characters")
    _ensure_maintenance_idle()
    if not docker_available():
        raise HTTPException(503, "Docker is not available")
    job = new_job("system-backup", "backup")
    if scheduled:
        with _backup_schedule_lock:
            schedule = _backup_schedule()
            schedule["last_attempt"] = time.time()
            vault_write(BACKUP_SCHEDULE_FILE, schedule)
    threading.Thread(target=_backup_job, args=(job, password, scheduled), daemon=True).start()
    return {"job_id": job.id}


class BackupScheduleBody(BaseModel):
    enabled: bool = False
    interval_hours: int = 24
    retain: int = 7
    passphrase: str = ""


class PortableBackupBody(BaseModel):
    passphrase: str


from installer_services.backup_viewer import BackupViews, ViewerBusy, ViewerExpired, MAX_PREVIEW, MAX_DOWNLOAD

_backup_views = BackupViews()


@app.get("/api/backups", dependencies=[Depends(require_token)])
def api_portable_backups():
    return _integration_setup_response({"schedule": public_schedule(_backup_schedule()),
        "destination": public_destination(_backup_destination()),
        "files": [{"name": p.name, "size": p.stat().st_size, "created_at": p.stat().st_mtime}
                  for p in backup_files(BACKUP_DIR)],
        "recovery_required": BACKUP_FREEZE_FILE.exists() or (DATA_DIR / ".disaster-import").exists(),
        "restored_instances": _restore_manifest_data().get("instances", {})})


@app.put("/api/backups/schedule", dependencies=[Depends(require_token)])
@serialize_allocation
def api_backup_schedule(body: BackupScheduleBody):
    _ensure_system_idle()
    with _backup_schedule_lock:
        try:
            schedule = schedule_settings(body.model_dump(), _backup_schedule())
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        vault_write(BACKUP_SCHEDULE_FILE, schedule)
    return public_schedule(schedule)


@app.post("/api/backups/create", dependencies=[Depends(require_token)])
@serialize_allocation
def api_create_portable_backup(body: PortableBackupBody):
    return _queue_backup(body.passphrase)



class BackupViewQuery(BaseModel):
    folder: str = ""
    offset: int = 0
    query: str = ""
    path: str = ""


def _viewer_error(exc):
    if isinstance(exc, ViewerExpired):
        return HTTPException(410, "Backup viewer is locked or expired; unlock it again")
    if isinstance(exc, ViewerBusy):
        return HTTPException(429, "Two backup viewers are already open; close one first")
    if isinstance(exc, FileNotFoundError):
        return HTTPException(404, "Backup or archive entry not found")
    if isinstance(exc, ValueError):
        return HTTPException(400, str(exc))
    return HTTPException(400, "Could not authenticate or read the backup. Check the passphrase and archive.")


@app.post("/api/backups/view/open", dependencies=[Depends(require_token)])
def api_open_backup_view(request: Request, passphrase: str = Form(...),
                         filename: str = Form(""), file: UploadFile | None = File(None)):
    if not 12 <= len(passphrase) <= 1024 or bool(filename) == bool(file):
        raise HTTPException(400, "Select one backup and enter its passphrase")
    auth = request.headers.get("authorization", "")
    try:
        if file is not None:
            name = Path(file.filename or "backup.ucbackup").name
            if not name.lower().endswith(".ucbackup"):
                raise ValueError("Select an encrypted .ucbackup file")
            ticket, view = _backup_views.open(file.file, passphrase, DATA_DIR, name, auth)
        else:
            source = backup_path(BACKUP_DIR, filename)
            with source.open("rb") as stream:
                ticket, view = _backup_views.open(stream, passphrase, DATA_DIR, source.name, auth)
        return _integration_setup_response({"ticket": ticket, "name": view.name,
                                            "expires_in": 900, **view.listing("", 0, "")})
    except Exception as exc:
        raise _viewer_error(exc) from None
    finally:
        if file is not None:
            file.file.close()


@app.post("/api/backups/view/list", dependencies=[Depends(require_token)])
def api_list_backup_view(body: BackupViewQuery, request: Request):
    try:
        view = _backup_views.get(request.headers.get("x-backup-view", ""), request.headers.get("authorization", ""))
        if not 0 <= body.offset <= 500000 or len(body.query) > 256:
            raise ValueError("Invalid viewer filter")
        return _integration_setup_response(view.listing(body.folder, body.offset, body.query))
    except Exception as exc:
        raise _viewer_error(exc) from None


@app.post("/api/backups/view/preview", dependencies=[Depends(require_token)])
def api_preview_backup_view(body: BackupViewQuery, request: Request):
    try:
        view = _backup_views.get(request.headers.get("x-backup-view", ""), request.headers.get("authorization", ""))
        data = view.read(body.path, MAX_PREVIEW)
        if b"\0" in data:
            raise ValueError("Binary files cannot be previewed; download the file instead")
        try:
            content = data.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("Only UTF-8 text files can be previewed") from None
        return _integration_setup_response({"path": body.path, "content": content})
    except Exception as exc:
        raise _viewer_error(exc) from None


@app.post("/api/backups/view/download", dependencies=[Depends(require_token)])
def api_download_backup_view(body: BackupViewQuery, request: Request):
    try:
        view = _backup_views.get(request.headers.get("x-backup-view", ""), request.headers.get("authorization", ""))
        data = view.read(body.path, MAX_DOWNLOAD)
        name = urllib.parse.quote(body.path.rsplit("/", 1)[-1], safe="")
        return Response(data, media_type="application/octet-stream",
                        headers={"Content-Disposition": "attachment; filename*=UTF-8''" + name,
                                 "Cache-Control": "no-store"})
    except Exception as exc:
        raise _viewer_error(exc) from None


@app.post("/api/backups/view/close", dependencies=[Depends(require_token)])
def api_close_backup_view(request: Request):
    try:
        _backup_views.close(request.headers.get("x-backup-view", ""), request.headers.get("authorization", ""))
    except ViewerExpired:
        pass
    return {"closed": True}


@app.post("/api/backups/{filename}/download-ticket", dependencies=[Depends(require_token)])
def api_backup_download_ticket(filename: str):
    try:
        backup_path(BACKUP_DIR, filename)
    except (ValueError, FileNotFoundError):
        raise HTTPException(404, "Backup not found")
    ticket = secrets.token_urlsafe(32)
    with _backup_tickets_lock:
        now = time.time()
        for key, row in list(_backup_tickets.items()):
            if row[1] < now:
                _backup_tickets.pop(key)
        if len(_backup_tickets) >= 100:
            raise HTTPException(429, "Too many pending download tickets")
        _backup_tickets[ticket] = (filename, now+60)
    return {"url": "/api/backup-download/" + ticket}


@app.get("/api/backup-download/{ticket}")
def api_backup_download(ticket: str):
    # Single-use short-lived capability only for an already encrypted backup.
    with _backup_tickets_lock:
        row = _backup_tickets.pop(ticket, None)
    if not row or row[1] < time.time():
        raise HTTPException(404, "Download expired")
    try:
        path = backup_path(BACKUP_DIR, row[0])
    except (ValueError, FileNotFoundError):
        raise HTTPException(404, "Backup not found")
    return FileResponse(path, filename=path.name, media_type="application/octet-stream",
                        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


@app.delete("/api/backups/{filename}", dependencies=[Depends(require_token)])
@serialize_allocation
def api_delete_portable_backup(filename: str):
    _ensure_system_idle()
    try:
        backup_path(BACKUP_DIR, filename).unlink()
    except (ValueError, FileNotFoundError):
        raise HTTPException(404, "Backup not found")
    return {"deleted": True}


def _assert_fresh_restore():
    if load_state()["integrations"]:
        raise HTTPException(409, "Disaster recovery requires an empty installer; use a fresh host/data directory")
    if not docker_available():
        raise HTTPException(503, "Docker is not available")
    if get_docker().containers.list(all=True, filters={"label": f"{LABEL_MANAGED}=managed"}):
        raise HTTPException(409, "Managed containers already exist; use a fresh host")
    for directory in (CONFIG_DIR, RUNTIME_DATA_DIR, APPS_DIR):
        if directory.is_symlink() or (directory.exists() and any(directory.iterdir())):
            raise HTTPException(409, "Existing persistent data found; use a fresh data directory")


def _recreate_missing(rec, desired, job):
    iid = rec["id"]
    image = rec.get("image_id")
    if not image:
        raise RuntimeError("Exact recovery image missing")
    get_docker().images.get(image)
    resolve_port(int(rec["port"]), iid)
    runtime = _validated_runtime(entry_from_record(rec), rec["port"], rec.get("advanced_runtime"), check_devices=True)
    _reserve_mappings(iid, runtime, {})
    _run_container(entry_from_record(rec), iid, rec.get("instance", 1), image,
                   rec.get("source", "image"), rec["port"], rec.get("env") or {}, rec.get("entrypoint") or None,
                   job, rec.get("version") or "latest", rec.get("stack"), selection=version_selection(rec),
                   restore_state=desired)
    HISTORY.suspend(iid, desired not in ("running", "restarting"))


def _disaster_restore_job(upload, password, job):
    global _settings_cache, _alerts_cache
    imported = False
    try:
        with tempfile.TemporaryDirectory(prefix=".restore-", dir=DATA_DIR) as work:
            work = Path(work)
            archive = work / "authenticated.tar.gz"
            stage = work / "staging"
            stage.mkdir(mode=0o700)
            job.stage(5, "Authenticating encrypted backup")
            decrypt_archive(upload, archive, password)
            job.stage(15, "Validating portable archive")
            manifest, state = extract_portable(archive, stage)
            # Do not overwrite the destination's access token or service unit.
            settings = json.loads((stage / "settings.json").read_text()) if (stage / "settings.json").exists() else {}
            destination = load_settings()
            for key in ("token", "update_service"):
                settings[key] = destination.get(key, "")
            settings["setup_complete"] = True
            atomic_json(stage / "settings.json", settings)
            if (stage / "remotes.json").exists():
                remotes = json.loads((stage / "remotes.json").read_text())
                for remote in remotes.get("remotes", {}).values():
                    remote["advertise_ip"] = ""  # must be redetected on the new host
                atomic_json(stage / "remotes.json", remotes)
            job.stage(25, "Loading exact Docker images")
            client = get_docker()
            for image in manifest["images"]:
                with (stage / "images" / (image[7:] + ".tar")).open("rb") as stream:
                    client.images.load(stream)
                client.images.get(image)
            _assert_fresh_restore()
            for iid, rec in state["integrations"].items():
                if _container_for(iid) is not None:
                    raise RuntimeError("Unmanaged container name conflict")
                _validated_runtime(entry_from_record(rec), rec["port"], rec.get("advanced_runtime"))
            job.stage(50, "Importing verified deployment data")
            import_fresh(DATA_DIR, stage, BACKUP_FILES | BACKUP_TREES, manifest)
            imported = True
            _settings_cache = None
            _alerts_cache = None
            policies_path = DATA_DIR / "recovery-policies.json"
            policies = json.loads(policies_path.read_text()) if policies_path.exists() else {}
            failed = []
            for index, (iid, rec) in enumerate(load_state()["integrations"].items()):
                job.stage(55 + int(40 * index / max(1, len(state["integrations"]))), f"Recreating {iid}")
                child = Job("disaster-recreate", iid)
                try:
                    desired = _desired_restore_state(iid)
                    _recreate_missing(rec, desired, child)
                    if iid in policies:
                        HISTORY.set_policy(iid, policies[iid], reset=True)
                    job.log(f"Restored {iid} ({desired})")
                except Exception as exc:
                    failed.append(iid)
                    job.log(f"Could not recreate {iid}: {type(exc).__name__}")
                    for line in child.lines[-5:]:
                        job.log(line)
            if failed:
                job.finish("error", "Data restored; retry missing containers from Backups: " + ", ".join(failed))
            else:
                job.finish("success", "Data and containers restored. Review Remote endpoints in Registrations.")
    except Exception as exc:
        job.finish("error", ("Data imported; review missing containers. " if imported else "No deployment data committed. ") +
                   f"Disaster recovery failed ({type(exc).__name__})")
    finally:
        Path(upload).unlink(missing_ok=True)
        _request_snapshots("runtime", "stats", "registry", "remotes", "overview")


@app.post("/api/backups/restore", dependencies=[Depends(require_token)])
@serialize_allocation
def api_restore_portable_backup(file: UploadFile = File(...), passphrase: str = Form(...)):
    _ensure_maintenance_idle()
    _assert_fresh_restore()
    if not 12 <= len(passphrase) <= 1024:
        raise HTTPException(400, "Passphrase must contain 12–1024 characters")
    job = new_job("system-restore", "backup")
    fd, filename = tempfile.mkstemp(prefix=".encrypted-upload-", dir=DATA_DIR)
    try:
        with os.fdopen(fd, "wb") as stream:
            shutil.copyfileobj(file.file, stream, length=1024*1024)
        threading.Thread(target=_disaster_restore_job, args=(filename, passphrase, job), daemon=True).start()
    except Exception:
        Path(filename).unlink(missing_ok=True)
        job.finish("error", "Could not stage encrypted upload")
        raise HTTPException(500, "Could not stage encrypted upload")
    return {"job_id": job.id}


def _retry_recreate_job(rec, desired, job):
    try:
        _recreate_missing(rec, desired, job)
        policy_path = DATA_DIR / "recovery-policies.json"
        if policy_path.exists():
            policy = json.loads(policy_path.read_text()).get(rec["id"])
            if policy:
                HISTORY.set_policy(rec["id"], policy, reset=True)
        job.finish("success")
    except Exception as exc:
        job.finish("error", f"Recreation failed: {exc}")


@app.post("/api/backups/recreate/{instance_id}", dependencies=[Depends(require_token)])
@serialize_allocation
def api_retry_recreate(instance_id: str):
    _ensure_instance_idle(instance_id)
    rec = _installed_record(instance_id)
    desired = _desired_restore_state(instance_id)
    if desired is None or _container_for(instance_id) is not None:
        raise HTTPException(409, "Only missing restored containers can be recreated")
    runtime = _validated_runtime(entry_from_record(rec), rec["port"], rec.get("advanced_runtime"))
    mappings = _reserve_mappings(instance_id, runtime, {})
    job = new_job("disaster-recreate", instance_id, rec["port"])
    job.extra_ports = mappings
    threading.Thread(target=_retry_recreate_job, args=(rec, desired, job), daemon=True).start()
    return {"job_id": job.id}


@app.post("/api/backups/recover", dependencies=[Depends(require_token)])
@serialize_allocation
def api_recover_backup():
    global _settings_cache, _alerts_cache
    if not _startup_ready.is_set() or any(j.status == "running" for j in list(JOBS.values())):
        raise HTTPException(409, "Another operation is running")
    try:
        recover_import(DATA_DIR)
        _settings_cache = None
        _alerts_cache = None
        resume_frozen(BACKUP_FREEZE_FILE, _container_for)
        _cleanup_backup_work()
    except Exception as exc:
        raise HTTPException(409, f"Backup recovery remains incomplete ({type(exc).__name__})")
    return {"recovered": True}


def _cleanup_backup_work():
    # An interrupted backup may leave unencrypted work files, always in a
    # private directory. Only clean them after interrupted state has recovered.
    for root, patterns in ((BACKUP_DIR, (".work-*",)), (DATA_DIR, (".restore-*", ".encrypted-upload-*"))):
        if not root.exists() or root.is_symlink():
            continue
        for pattern in patterns:
            for path in root.glob(pattern):
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                else:
                    path.unlink(missing_ok=True)


class DestinationBody(BaseModel):
    settings: dict[str, Any]


@app.put("/api/backups/destination", dependencies=[Depends(require_token)])
@serialize_allocation
def api_save_backup_destination(body: DestinationBody):
    _ensure_system_idle()
    try:
        settings = destination_settings(body.settings, _backup_destination())
        if settings["kind"] == "local":
            directory = Path(settings["directory"])
            if directory == DATA_DIR.resolve() or DATA_DIR.resolve() in directory.parents:
                raise ValueError("Choose a destination outside the installer data directory")
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc))
    vault_write(BACKUP_DESTINATION_FILE, settings)
    return public_destination(settings)


@app.get("/api/instances/{instance_id}/snapshots", dependencies=[Depends(require_token)])
def api_instance_snapshots(instance_id: str):
    _installed_record(instance_id)
    return _integration_setup_response({"snapshots": [{"name": p.name, "size": p.stat().st_size,
        "created_at": p.stat().st_mtime} for p in list_snapshots(SNAPSHOT_DIR, instance_id)]})


@app.get("/api/instances/{instance_id}/snapshots/{filename}", dependencies=[Depends(require_token)])
def api_download_snapshot(instance_id: str, filename: str):
    _installed_record(instance_id)
    try:
        file = snapshot_path(SNAPSHOT_DIR, instance_id, filename)
    except (ValueError, FileNotFoundError):
        raise HTTPException(404, "Snapshot not found")
    return FileResponse(file, filename=f"{instance_id}-{filename}", media_type="application/gzip",
                        headers={"Cache-Control": "no-store"})


class SnapshotRestoreBody(BaseModel):
    config: bool = True
    runtime: bool = True


@app.post("/api/instances/{instance_id}/snapshots/{filename}/restore", dependencies=[Depends(require_token)])
@serialize_allocation
def api_restore_snapshot(instance_id: str, filename: str, body: SnapshotRestoreBody):
    _ensure_instance_idle(instance_id)
    rec = _installed_record(instance_id)
    if not body.config and not body.runtime:
        raise HTTPException(400, "Select configuration and/or runtime data")
    try:
        file = snapshot_path(SNAPSHOT_DIR, instance_id, filename)
    except (ValueError, FileNotFoundError):
        raise HTTPException(404, "Snapshot not found")
    destinations = _deployment_paths(instance_id)
    destinations = {k:v for k,v in destinations.items() if (body.config if k == "config" else body.runtime)}
    # Retention may prune this snapshot during the transaction. Preserve it as
    # an open stream before the new pre-deployment snapshot is generated.
    stream = file.open("rb")
    def worker(job):
        try:
            _reconfigure_extended(rec, job, None, lambda: restore_instance_backup(stream, destinations, replace=True))
        finally:
            stream.close()
    try:
        job = new_job("snapshot-restore", instance_id, int(rec["port"]))
    except Exception:
        stream.close()
        raise
    threading.Thread(target=worker, args=(job,), daemon=True).start()
    return {"job_id": job.id}


@app.get("/api/deployment-manifest", dependencies=[Depends(require_token)])
def api_deployment_manifest():
    records = load_state()["integrations"]
    fields = ("id", "integration_id", "instance", "name", "label", "driver_id", "repository",
              "image", "image_id", "source", "port", "version", "version_selection", "update_policy",
              "advanced_runtime")
    rows = []
    registrations = api_registrations()
    for iid, rec in records.items():
        row = {key:rec.get(key) for key in fields}
        # Environment values and credentials are available only in the
        # encrypted disaster backup, never the portable redacted manifest.
        row["environment_keys"] = sorted((rec.get("env") or {}).keys())
        row["registrations"] = [{"remote_id": r.get("remote_id"), "remote_name": r.get("remote_name"),
                                 "version": r.get("version"), "stale": r.get("stale")}
                                for r in registrations.get(iid, [])]
        rows.append(row)
    result = {"format": 1, "created_at": datetime.now(timezone.utc).isoformat(),
              "integrations": rows, "remotes": [_mask(r) for r in load_remotes().get("remotes", {}).values()]}
    return JSONResponse(result, headers={"Cache-Control": "no-store",
                        "Content-Disposition": 'attachment; filename="uc-deployment-manifest.json"'})


def _p2_monitor():
    from concurrent.futures import ThreadPoolExecutor
    while True:
        try:
            _ensure_system_idle()
            records = load_state()["integrations"]
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(lambda row: _check_recovery(*row), records.items()))
            with _allocation_lock:
                schedule = _backup_schedule()
                if schedule_due(schedule):
                    _queue_backup(schedule["passphrase"], scheduled=True)
        except Exception:
            pass
        time.sleep(60)


# ---- remaining roadmap: build profiles, update channels and deployment history ----

def _profiles_path():
    return DATA_DIR / "build-profiles.json"


def _build_profiles():
    p = _profiles_path()
    return json.loads(p.read_text()) if p.exists() else {}


def _apply_saved_build_profile(entry, iid, runtime=None):
    entry = dict(entry)
    saved = _build_profiles().get(entry["id"], entry.get("build_profile") or {})
    if not saved:
        return entry, runtime
    profile = build_profile(saved)
    entry["build_profile"] = profile
    ext = dict(entry.get("external_runtime") or {})
    for key in ("dockerfile", "source_subdir", "command"):
        if key in profile:
            ext[key] = profile[key]
    if profile.get("force_source"):
        ext["force_source_build"] = True
    entry["external_runtime"] = ext
    if profile.get("mounts"):
        rec = load_state()["integrations"].get(iid, {})
        settings = dict(runtime if runtime is not None else rec.get("advanced_runtime") or {})
        mounts = {m["name"]:m for m in settings.get("mounts",[])}
        mounts.update({m["name"]:m for m in profile["mounts"]})
        settings["mounts"] = list(mounts.values())
        runtime = settings
    return entry, runtime


def _assert_install_resources():
    if not docker_available():
        raise RuntimeError("Docker is not available")
    if shutil.disk_usage(DATA_DIR).free < 128 * 1024 * 1024:
        raise RuntimeError("Less than 128 MiB of free installer storage")


class BuildProfileBody(BaseModel):
    settings: dict[str, Any]


@app.get("/api/integrations/{integration_id}/build-profile", dependencies=[Depends(require_token)])
def api_build_profile(integration_id: str):
    return _integration_setup_response({"settings":_build_profiles().get(integration_id,{})})


@app.put("/api/integrations/{integration_id}/build-profile", dependencies=[Depends(require_token)])
@serialize_allocation
def api_save_build_profile(integration_id: str, body: BuildProfileBody):
    _ensure_maintenance_idle()
    instance_name(integration_id)
    entry = resolve_integration_entry(integration_id)
    if entry is None:
        raise HTTPException(404, "Unknown integration")
    try:
        profile = build_profile(body.settings)
        _validated_runtime(entry, 8000, {"mounts":profile.get("mounts",[])})
    except (ValueError,TypeError) as exc:
        raise HTTPException(400,str(exc))
    rows = _build_profiles()
    rows[integration_id] = profile
    atomic_json(_profiles_path(),rows)
    record_event("state",integration_id,"Build profile updated")
    return {"settings":profile}


def _channel_update(rec):
    controls = rec.get("update_controls") or {}
    mode = controls.get("channel")
    target = None
    try:
        if mode in ("branch","commit"):
            owner, name = owner_repo(rec.get("repository") or "")
            if not owner or not name:
                raise ValueError("GitHub repository required")
            data = _gh(f"https://api.github.com/repos/{owner}/{name}/commits/{quote(controls['ref'])}")
            target = data["sha"]
            if not re.fullmatch(r"[a-fA-F0-9]{40}",target):
                raise ValueError("Invalid source commit")
            published = data.get("commit",{}).get("committer",{}).get("date")
            installed = rec.get("source_commit")
        elif mode == "image":
            target = get_docker().images.get_registry_data(controls["image"]).id
            if not re.fullmatch(r"sha256:[a-f0-9]{64}",target):
                raise ValueError("Invalid registry digest")
            published = None
            installed = rec.get("channel_digest")
        else:
            raise ValueError("Unknown channel")
        return {"installed_version":rec.get("version") or "latest","latest_version":target,
                "update_available":target != installed,"published_at":published,"channel":mode}
    except Exception as exc:
        return {"installed_version":rec.get("version") or "latest","latest_version":None,
                "update_available":False,"channel":mode,"error":f"Channel lookup failed ({type(exc).__name__})"}


def _rebuild_channel(rec, job, entry, controls, expected=None):
    try:
        update = _channel_update(rec)
        target = update.get("latest_version")
        if not target or (expected and target != expected):
            raise RuntimeError("Channel target unavailable or changed; refresh updates")
        if controls["channel"] in ("branch","commit"):
            do_install(entry,rec["id"],rec.get("instance",1),rec["port"],rec.get("env") or {},job,target,
                       selection="pinned",force_source=True)
        else:
            _assert_install_resources()
            entry, runtime = _apply_saved_build_profile(entry,rec["id"])
            if external_runtime_profile(entry).get("patch_driver_metadata"):
                raise RuntimeError("Custom image channel cannot bypass required driver metadata patching")
            repository = controls["image"].rsplit(":",1)[0]
            image = repository+"@"+target
            job.stage(25,"Pulling exact channel image")
            if not _pull_image(image,job):
                raise RuntimeError("Channel image unavailable")
            job.channel_digest = target
            _run_container(entry,rec["id"],rec.get("instance",1),image,"image",rec["port"],
                           rec.get("env") or {},None,job,controls["image"],selection="pinned",advanced_runtime=runtime)
            job.finish("success")
    except Exception as exc:
        job.finish("error",f"Channel update failed: {exc}")


class UpdateControlsBody(BaseModel):
    settings: dict[str, Any]
    policy: UpdatePolicyBody | None = None


@app.get("/api/instances/{instance_id}/update-controls", dependencies=[Depends(require_token)])
def api_update_controls(instance_id: str):
    return _integration_setup_response({"settings":update_controls(_installed_record(instance_id).get("update_controls") or {})})


@app.put("/api/instances/{instance_id}/update-controls", dependencies=[Depends(require_token)])
@serialize_allocation
def api_save_update_controls(instance_id: str, body: UpdateControlsBody):
    _ensure_instance_idle(instance_id)
    try:
        value = update_controls(body.settings)
    except (ValueError,TypeError,AttributeError) as exc:
        raise HTTPException(400,str(exc))
    with _state_lock:
        state = load_state()
        rec = state["integrations"].get(instance_id)
        if not rec:
            raise HTTPException(404,"Unknown instance")
        if value["channel"] in ("branch","commit") and not all(owner_repo(rec.get("repository") or "")):
            raise HTTPException(400,"GitHub source required for Git channels")
        if value["channel"] == "image" and external_runtime_profile(entry_from_record(rec)).get("patch_driver_metadata"):
            raise HTTPException(400,"This integration requires source driver metadata patching")
        if body.policy is not None:
            policy = body.policy
            if policy.mode not in {"off","notify","stable","prerelease","scheduled"}:
                raise HTTPException(400,"Invalid update policy")
            window = policy.maintenance_window.strip()
            if policy.mode == "scheduled" and not re.fullmatch(r"([01]\\d|2[0-3]):[0-5]\\d-([01]\\d|2[0-3]):[0-5]\\d", window):
                raise HTTPException(400,"Maintenance window must be HH:MM-HH:MM")
            rec["update_policy"] = {"mode":policy.mode,"delay_days":max(0,int(policy.delay_days)),"maintenance_window":window}
            rec["auto_update"] = policy.mode in {"stable","prerelease","scheduled"}
        rec["update_controls"] = value
        save_state(state)
    record_event("state",instance_id,"Update controls changed")
    return {"settings":value}


def _archive_deployment(iid, journal, previous, existing):
    if not previous:
        return
    rec = dict(previous)
    if existing is not None:
        rec["image_id"] = existing.image.id
    file = retain_snapshot(SNAPSHOT_DIR,iid,journal,rec)
    if rec.get("image_id"):
        try:
            image = get_docker().images.get(rec["image_id"])
            if not image.tag("uc-history/"+iid, tag=file.name.removesuffix(".tar.gz").lower()):
                raise RuntimeError("Unable to retain previous image")
        except Exception:
            if existing is not None:
                raise
    _operations().archive(iid,file.name,rec)
    retained = {p.name.removesuffix(".tar.gz").lower() for p in list_snapshots(SNAPSHOT_DIR,iid)}
    # Drop only our own old retention tags, not images used by other deployments.
    try:
        for image in get_docker().images.list(name="uc-history/"+iid):
            for tag in image.tags:
                if tag.startswith("uc-history/"+iid+":") and tag.rsplit(":",1)[1] not in retained:
                    get_docker().images.remove(tag,force=False)
    except Exception:
        pass


@app.get("/api/instances/{instance_id}/deployment-history", dependencies=[Depends(require_token)])
def api_deployment_history(instance_id: str):
    rec = _installed_record(instance_id)
    snapshots = {p.name for p in list_snapshots(SNAPSHOT_DIR,instance_id)}
    rows = _operations().deployments(instance_id)
    for row in rows:
        row["snapshot_available"] = row["snapshot"] in snapshots
        try:
            row["image_available"] = bool(row["image_id"] and get_docker().images.get(row["image_id"]))
        except Exception:
            row["image_available"] = False
        row["rollback_available"] = row["snapshot_available"] and row["image_available"]
    return _integration_setup_response({"active":{k:rec.get(k) for k in ("version","image_id","source_commit","source","updated_at")},"history":rows})


def _read_snapshot_record(file, iid):
    import tarfile
    with tarfile.open(file,"r:gz") as archive:
        member = archive.getmember(iid+"/instance.json")
        if not member.isfile() or member.size > 2*1024*1024:
            raise ValueError("Invalid historical deployment record")
        rec = json.load(archive.extractfile(member))
    if rec.get("id") != iid:
        raise ValueError("Historical deployment identity mismatch")
    return rec


def _rollback_worker(current, previous, stream, job):
    try:
        iid = current["id"]
        job.redact = tuple((previous.get("env") or {}).values())
        job.source_commit = previous.get("source_commit")
        job.channel_digest = previous.get("channel_digest")
        _run_container(entry_from_record(previous),iid,current.get("instance",1),previous["image_id"],
                       previous.get("source","image"),current["port"],previous.get("env") or {},
                       previous.get("entrypoint") or None,job,previous.get("version") or "latest",
                       previous.get("stack"),selection=version_selection(previous),
                       advanced_runtime=previous.get("advanced_runtime") or {},
                       prepare_change=lambda:restore_instance_backup(stream,_deployment_paths(iid),replace=True))
        job.finish("success")
    except Exception as exc:
        job.finish("error",f"Historical rollback failed: {exc}")
    finally:
        stream.close()


@app.post("/api/instances/{instance_id}/deployment-history/{snapshot}/rollback", dependencies=[Depends(require_token)])
@serialize_allocation
def api_historical_rollback(instance_id: str, snapshot: str):
    _ensure_instance_idle(instance_id)
    current = _installed_record(instance_id)
    try:
        file = snapshot_path(SNAPSHOT_DIR,instance_id,snapshot)
        previous = _read_snapshot_record(file,instance_id)
        if previous.get("driver_id") != current.get("driver_id"):
            raise ValueError("Historical driver identity differs")
        get_docker().images.get(previous["image_id"])
        runtime = _validated_runtime(entry_from_record(previous),current["port"],previous.get("advanced_runtime"),check_devices=True)
        ports = _reserve_mappings(instance_id,runtime,current)
    except Exception as exc:
        raise HTTPException(409,f"Historical deployment unavailable ({type(exc).__name__})")
    stream = file.open("rb")
    try:
        job = new_job("historical-rollback",instance_id,current["port"])
        job.extra_ports = ports
    except Exception:
        stream.close()
        raise
    threading.Thread(target=_rollback_worker,args=(current,previous,stream,job),daemon=True).start()
    return {"job_id":job.id}


class PresentationBody(BaseModel):
    settings: dict[str, Any]


@app.put("/api/instances/{instance_id}/presentation", dependencies=[Depends(require_token)])
@serialize_allocation
def api_instance_presentation(instance_id: str, body: PresentationBody):
    _ensure_instance_idle(instance_id)
    try:
        value = presentation(body.settings)
    except ValueError as exc:
        raise HTTPException(400,str(exc))
    with _state_lock:
        state = load_state()
        rec = state["integrations"].get(instance_id)
        if not rec:
            raise HTTPException(404,"Unknown instance")
        rec["presentation"] = value
        rec["label"] = value["label"] or instance_label(rec.get("name") or instance_id,rec.get("instance",1))
        save_state(state)
    return {"settings":value,"label":rec["label"]}


# ---- compatibility, duplication, repair, diagnostics and stream -----------------

_setup_leases = {}
_setup_leases_lock = threading.RLock()


def _setup_lease_active(iid):
    with _setup_leases_lock:
        row = _setup_leases.get(iid)
        if row and row["expires"] > time.monotonic():
            return True
        _setup_leases.pop(iid,None)
        return False


def _assert_setup_owner(iid,rid):
    with _setup_leases_lock:
        if _setup_lease_active(iid) and _setup_leases[iid]["remote"] != rid:
            raise HTTPException(409,"Setup is active on another Remote")


def _touch_setup_lease(iid,rid,data):
    if not isinstance(data,dict):
        return
    with _setup_leases_lock:
        state = data.get("state")
        if state in ("NEW","SETUP","WAIT_USER_ACTION"):
            _assert_setup_owner(iid,rid)
            _setup_leases[iid]={"remote":rid,"expires":time.monotonic()+180}
        elif state in ("OK","ERROR","ABORTED","CANCELLED") and _setup_leases.get(iid,{}).get("remote")==rid:
            _setup_leases.pop(iid,None)


class CompatibilityBody(BaseModel):
    integration_id: str | None = None
    repository: str | None = None
    version: str = "latest"
    port: int | None = None
    additional: bool = False
    archive_bytes: int | None = None


@app.post("/api/install/preflight", dependencies=[Depends(require_token)])
def api_install_compatibility(body: CompatibilityBody):
    checks = []
    def add(key,status,message):
        checks.append({"key":key,"status":status,"message":message})
    host = _host_platform()
    add("architecture","ok",f"Host architecture: {host}")
    free = shutil.disk_usage(DATA_DIR).free
    add("storage","error" if free < 128*1024*1024 or body.archive_bytes and free < body.archive_bytes*3 else "warning" if free < 2*1024**3 else "ok",
        f"Installer data filesystem: {free//(1024**2)} MiB free; build/image extraction may require more space")
    available = docker_available()
    add("docker","ok" if available else "error","Docker daemon available" if available else "Docker daemon unavailable")
    if available:
        try:
            root = get_docker().info().get("DockerRootDir")
            if root and Path(root).is_dir():
                disk = shutil.disk_usage(root).free
                add("docker_storage","error" if disk < 128*1024**2 else "warning" if disk < 2*1024**3 else "ok",f"Docker filesystem: {disk//(1024**2)} MiB free")
        except Exception:
            add("docker_storage","unknown","Docker storage capacity could not be verified")
    try:
        port = resolve_port(body.port, None if body.additional else body.integration_id)
        add("port","ok",f"Port {port} is currently available or reserved by the target instance")
    except HTTPException as exc:
        add("port","error",str(exc.detail))
    if body.archive_bytes is not None:
        add("archive","unknown","Archive executable architecture and package compatibility are checked during extraction; the archive has not yet been uploaded")
    else:
        entry = resolve_integration_entry(body.integration_id) if body.integration_id else None
        if entry is None and body.repository:
            entry={"id":"preflight","repository":normalize_repository_url(body.repository),"custom":True,"external_runtime":{"force_source_build":True}}
        if entry is None:
            add("source","error","Integration source could not be resolved")
        else:
            entry,_ = _apply_saved_build_profile(entry,body.integration_id or entry["id"])
            version = validate_git_ref(body.version)
            profile = external_runtime_profile(entry)
            image = image_candidate_for_entry(entry,version)
            usable = False
            if image and available:
                try:
                    manifest = get_docker().images.get_registry_data(image)
                    usable = bool(manifest.has_platform(host))
                    add("image","ok" if usable else "warning",f"{image}: "+("compatible platform available" if usable else "host platform not advertised; source build may be required"))
                except Exception:
                    add("image","warning","Prebuilt image could not be verified; source build fallback may be required")
            if not image:
                add("image","warning","No matching prebuilt image configured; building from source")
            if not usable:
                git = shutil.which("git")
                add("git","ok" if git else "error","Git available" if git else "Git is required for source builds")
                add("build","ok" if shutil.which("nixpacks") else "warning","Nixpacks available for automatic builds" if shutil.which("nixpacks") else "Nixpacks unavailable; repository Dockerfile or supported built-in recipe required")
                if git:
                    try:
                        import tempfile
                        with tempfile.TemporaryDirectory(prefix="uc-preflight-",dir=DATA_DIR) as tmp:
                            root=Path(tmp)/"source"
                            repo=normalize_repository_url(entry["repository"])
                            git_env=REPO_CREDENTIALS.git_environment(repo) or os.environ.copy()
                            git_env["GIT_TERMINAL_PROMPT"]="0"
                            args=["git","-c","protocol.file.allow=never","clone","--depth","1","--no-recurse-submodules"]
                            exact_commit=bool(re.fullmatch(r"[a-fA-F0-9]{40}",version))
                            if version != "latest" and not exact_commit:
                                args.extend(["--branch",version])
                            subprocess.run(args+["--",repo,str(root)],env=git_env,check=True,capture_output=True,timeout=25)
                            if exact_commit:
                                subprocess.run(["git","-C",str(root),"fetch","--depth","1","origin",version],env=git_env,check=True,capture_output=True,timeout=20)
                                subprocess.run(["git","-C",str(root),"checkout","--detach","FETCH_HEAD"],env=git_env,check=True,capture_output=True,timeout=10)
                            sub=profile.get("source_subdir") or ""
                            source=(root/sub).resolve()
                            if not source.is_relative_to(root.resolve()) or not source.is_dir():
                                add("source","error","Configured source directory is absent or escapes repository")
                            else:
                                dockerfile=profile.get("dockerfile")
                                if dockerfile and (not (source/dockerfile).resolve().is_relative_to(source) or not (source/dockerfile).is_file()):
                                    add("build","error","Configured Dockerfile is absent or outside build context")
                                issues=local_dependency_checks(source)
                                for issue in issues:
                                    add("dependencies","warning",issue)
                                if not issues:
                                    add("dependencies","ok","Referenced local Python/Node package paths exist in inspected checkout")
                                add("dependencies","unknown","Remote packages, generated paths, submodules and actual build compatibility require build validation")
                    except Exception as exc:
                        add("dependencies","unknown",f"Source inspection unavailable ({type(exc).__name__}); dependencies will be checked during the build")
            wanted = (entry.get("build_profile") or {}).get("platform")
            if wanted and wanted != host:
                add("platform","warning",f"Build requests {wanted}; emulation/runtime compatibility must be verified")
    return {"ok":not any(x["status"]=="error" for x in checks),"checks":checks,"port":locals().get("port")}


class DuplicateBody(BaseModel):
    port: int | None = None
    copy_config: bool = False
    copy_environment: bool = False
    copy_version: bool = True
    copy_policy: bool = False


def _duplicate_worker(rec,entry,iid,ordinal,port,body,job,source_job):
    try:
        # Config copying is permitted only from a stopped instance. New
        # instances have their own storage and driver identifier.
        original = CONFIG_DIR / rec["id"]
        def prepare():
            if body.copy_config and original.exists():
                if original.is_symlink():
                    raise RuntimeError("Source configuration root is a symlink")
                target=CONFIG_DIR/iid
                if target.is_symlink():
                    raise RuntimeError("Destination configuration root is a symlink")
                shutil.copytree(original,target,dirs_exist_ok=True,symlinks=True)
        version = rec.get("version") or "latest" if body.copy_version else "latest"
        env = dict(rec.get("env") or {}) if body.copy_environment else {}
        job.redact = tuple(env.values())
        policy={k:rec.get(k) for k in ("update_policy","auto_update","update_controls")} if body.copy_policy else None
        do_install(entry,iid,ordinal,port,env,job,version,reuse=False,
                   selection=version_selection(rec) if body.copy_version else "latest",
                   prepare_change=prepare if body.copy_config else None,record_patch=policy)
    except Exception as exc:
        job.finish("error",f"Duplication failed: {exc}")
    finally:
        source_job.finish("success" if job.status=="success" else "error","Duplication completed" if job.status=="success" else "Duplication failed")


@app.post("/api/instances/{instance_id}/duplicate", dependencies=[Depends(require_token)])
@serialize_allocation
def api_duplicate_instance(instance_id: str,body: DuplicateBody):
    _ensure_instance_idle(instance_id)
    rec=_installed_record(instance_id)
    entry=entry_from_record(rec)
    if not is_installable(entry):
        raise HTTPException(409,"This instance has no rebuildable source repository")
    if body.copy_config:
        container=_owned_container(instance_id,required=False)
        if container and container.status not in ("created","exited"):
            raise HTTPException(409,"Stop the source integration before copying its configuration")
    integration_id=rec.get("integration_id") or instance_id
    iid,ordinal=next_instance_id(integration_id)
    used={r.get("driver_id") for r in load_state()["integrations"].values()}
    reserved = set(load_state()["integrations"]) | {j.integration_id for j in JOBS.values() if j.status=="running"}
    while instance_driver_id(entry_base_driver_id(entry),ordinal) in used or iid in reserved:
        ordinal+=1
        iid=f"{integration_id}-i{ordinal}"
    port=resolve_port(body.port,iid)
    source_job=new_job("duplicate-source",instance_id,rec.get("port"))
    try:
        job=new_job("duplicate",iid,port)
    except Exception:
        source_job.finish("error","Duplicate reservation failed")
        raise
    threading.Thread(target=_duplicate_worker,args=(rec,entry,iid,ordinal,port,body,job,source_job),daemon=True).start()
    return {"job_id":job.id,"instance_id":iid}


@app.get("/api/registration-repair", dependencies=[Depends(require_token)])
def api_registration_repair():
    records=load_state()["integrations"]
    known={r.get("driver_id") for r in records.values()}
    remotes=load_remotes().get("remotes",{})
    snapshot=_snapshot_value("remotes",{}) or {}
    rows=[]
    for rid,remote in remotes.items():
        state=snapshot.get(rid,{})
        if state.get("identity")!=_remote_identity(remote):
            continue
        for driver in state.get("drivers",[]):
            if not isinstance(driver,dict) or str(driver.get("driver_type") or "").upper()!="EXTERNAL" or driver.get("driver_id") in known:
                continue
            # External driver not matched to installed inventory may legitimately
            # be hosted elsewhere. It is an unmatched registration, not proof
            # of ownership by this installer.
            rows.append({"remote_id":rid,"remote_name":remote.get("name") or rid,
                         "driver_id":driver.get("driver_id"),"name":driver.get("name"),
                         "driver_url":public_driver_url(driver.get("driver_url")),"driver_state":driver.get("driver_state"),
                         "stale":not state.get("reachable"),"registration_etag":registration_etag(driver)})
    return _integration_setup_response({"unmatched":rows})


class OrphanRepairBody(BaseModel):
    registration_etag: str
    acknowledge_dependencies: bool=False


@app.post("/api/remotes/{rid}/drivers/{driver_id}/remove-unmatched", dependencies=[Depends(require_token)])
@serialize_allocation
def api_remove_unmatched(rid: str,driver_id: str,body: OrphanRepairBody):
    _ensure_system_idle()
    if not body.acknowledge_dependencies:
        raise HTTPException(400,"Explicit dependency acknowledgement required")
    if any(r.get("driver_id")==driver_id for r in load_state()["integrations"].values()):
        raise HTTPException(409,"Driver now matches an installed instance; refresh")
    remote=_get_remote_or_404(rid)
    driver=CoreRead(remote_request,remote).driver(driver_id)
    if not driver or str(driver.get("driver_type") or "").upper()!="EXTERNAL" or registration_etag(driver)!=body.registration_etag:
        raise HTTPException(409,"External registration changed; refresh")
    return api_remotes_unregister(rid,driver_id,body.acknowledge_dependencies)


def _known_secrets():
    values=[]
    def visit(data):
        if isinstance(data,dict):
            for k,v in data.items():
                if isinstance(v,str) and re.search(r"password|secret|token|key|pin|webhook|credential",str(k),re.I):
                    values.append(v)
                elif isinstance(v,(dict,list)):
                    visit(v)
        elif isinstance(data,list):
            for v in data: visit(v)
    for data in (load_settings(),load_remotes(),load_alert_settings(),_backup_destination(),_backup_schedule()):
        visit(data)
    values.extend(REPO_CREDENTIALS.load().values())
    for rec in load_state()["integrations"].values():
        values.extend((rec.get("env") or {}).values())
    return values


@app.get("/api/support-bundle", dependencies=[Depends(require_token)])
def api_support_bundle(instance_id: str | None=None, include_logs: bool=False):
    records=load_state()["integrations"]
    if instance_id:
        _installed_record(instance_id)
        records={instance_id:records[instance_id]}
    if len(records)>100:
        raise HTTPException(400,"Select an integration to bound bundle size")
    fields=("id","integration_id","name","label","version","image","image_id","source_commit","source","port","driver_id","advanced_runtime","update_policy","update_controls")
    sections={"host":{"installer_version":APP_VERSION,"python":platform.python_version(),"architecture":platform.machine(),
                       "disk_free":shutil.disk_usage(DATA_DIR).free},
              "integrations":[{k:r.get(k) for k in fields} for r in records.values()],
              "registrations":{iid:rs for iid,rs in api_registrations().items() if iid in records},
              "runtime":{iid:r for iid,r in _snapshot_value("runtime",{}).items() if iid in records},
              "operations":[{k:v for k,v in j.items() if k!="lines"} | ({"lines":j.get("lines",[])[-50:]} if include_logs else {})
                            for j in api_jobs()[-100:] if not instance_id or j["integration_id"]==instance_id]}
    if include_logs:
        sections["logs"]={}
    sections["containers"]={}
    for iid in records:
        try:
            container=_owned_container(iid,required=False)
            if container:
                sections["containers"][iid]=inspection(container,False)
                if include_logs:
                    sections["logs"][iid]=container.logs(tail=200,timestamps=True).decode("utf-8","replace")[-128*1024:]
        except Exception as exc:
            sections["containers"][iid]={"error":type(exc).__name__}
    if include_logs:
        sections["activity"]=load_events(200)
    data=support_zip(sections,_known_secrets())
    return Response(data,media_type="application/zip",headers={"Content-Disposition":'attachment; filename="uc-support.zip"',"Cache-Control":"no-store"})


@app.get("/api/stream", dependencies=[Depends(require_token)])
async def api_dashboard_stream(request: Request):
    async def stream():
        old={}
        while not _shutdown_requested.is_set() and not await request.is_disconnected():
            try:
                require_token(request.headers.get("authorization"), request.query_params.get("token"))
            except HTTPException:
                break
            try:
                # Read cached dashboard data and persisted job progress, never
                # query a Remote or Docker from a browser event stream.
                data=await asyncio.to_thread(api_dashboard)
                jobs=await asyncio.to_thread(api_jobs)
                if _shutdown_requested.is_set():
                    break
                for key,value in (("dashboard",data),("jobs",jobs)):
                    payload=json.dumps(value,separators=(",",":"),default=str)
                    signature=hashlib.sha256(payload.encode()).digest()
                    if old.get(key)!=signature:
                        old[key]=signature
                        yield "event: "+key+"\ndata: "+payload+"\n\n"
                yield ": heartbeat\n\n"
            except asyncio.CancelledError:
                raise
            except Exception:
                yield "event: unavailable\ndata: {}\n\n"
            await asyncio.sleep(2)
    return StreamingResponse(stream(),media_type="text/event-stream",
        headers={"Cache-Control":"no-store","X-Accel-Buffering":"no"})


@app.post("/api/session", dependencies=[Depends(require_token)])
def api_session_create():
    return _sessions.issue(token_val())


@app.delete("/api/session", dependencies=[Depends(require_token)])
def api_session_end(authorization: str | None = Header(default=None)):
    _sessions.revoke(authorization[7:].strip() if authorization and authorization.lower().startswith("bearer ") else None)
    return {"ok": True}


@app.middleware("http")
async def protect_api_mutations(request: Request, call_next):
    path=request.url.path
    unsafe=path.startswith("/api/") and request.method not in ("GET","HEAD","OPTIONS")
    if unsafe:
        origin=request.headers.get("origin")
        # Browser same-origin writes only; command-line Bearer clients do not
        # supply Origin. Query-string tokens are read-only legacy compatibility.
        if request.headers.get("sec-fetch-site")=="cross-site" or (origin and (urllib.parse.urlsplit(origin).scheme not in ("http","https") or urllib.parse.urlsplit(origin).netloc.lower()!=request.headers.get("host","").lower())):
            return JSONResponse({"detail":"Cross-origin mutation rejected"},status_code=403)
        if token_val() and not request.headers.get("authorization"):
            return JSONResponse({"detail":"Mutations require Bearer authentication"},status_code=401)
    response=await call_next(request)
    if path.startswith("/api/"):
        response.headers["Cache-Control"]="no-store"
        response.headers["X-Content-Type-Options"]="nosniff"
        response.headers["Referrer-Policy"]="no-referrer"
    if unsafe:
        # Store only route pattern, outcome and time, never request bodies,
        # authorization headers or query strings.
        route=request.scope.get("route")
        template=getattr(route,"path",None) or "/api/unknown"
        try:
            with _events_lock:
                path=DATA_DIR/"audit.jsonl"
                fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_APPEND|os.O_NOFOLLOW,0o600)
                with os.fdopen(fd,"a") as out:
                    out.write(json.dumps({"ts":datetime.now(timezone.utc).isoformat(),"method":request.method,"route":template,"status":response.status_code})+"\n")
                if path.stat().st_size>2*1024*1024:
                    path.write_text("\n".join(path.read_text().splitlines()[-2000:])+"\n")
        except Exception:
            pass
    return response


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
    cached = api_stats()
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
    snapshot, _ = _snapshots["remotes"].read()
    result = []
    for rid, remote in remote_data["remotes"].items():
        data = (snapshot or {}).get(rid, {})
        if data.get("identity") != _remote_identity(remote):
            data = {}
        result.append({"id": rid, "name": remote.get("name") or rid,
                       "address": f"{remote.get('scheme', 'http')}://{remote.get('host')}:{remote.get('port')}",
                       "reachable": data.get("reachable"), "latency_ms": data.get("latency_ms"),
                       "status_code": 200 if data.get("reachable") else None,
                       "drivers": len(data.get("drivers", [])), "active": rid == remote_data.get("active"),
                       "auth": "API key" if remote.get("api_key") else "PIN", "error": data.get("error")})
    return result


def _collect_health_overview() -> dict[str, Any]:
    disk = shutil.disk_usage(DATA_DIR)
    try:
        load1, load5, load15 = os.getloadavg()
    except (AttributeError, OSError):
        load1 = load5 = load15 = None
    registry_ok = True
    registry_version = None
    try:
        registry = api_registry()
        registry_version = registry.get("version")
        registry_ok = bool(registry["cache"]["updated_at"]) and not registry.get("stale")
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
    entry = entry_from_record(rec)
    advertise = remote.get("advertise_ip") or detect_host_ip(remote["host"])
    payload = build_driver_payload(entry, rec, advertise or "0.0.0.0", int(rec.get("port") or 0))
    issues: list[dict[str, Any]] = []
    reachable = True
    drivers: list[dict[str, Any]] = []
    try:
        drivers = remote_all_drivers(remote, strict=True)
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
        if str(same_id.get("driver_type") or "").upper() not in ("", "EXTERNAL"):
            issues.append({"code": "driver_id_conflict", "severity": "error",
                           "message": "Driver ID belongs to a non-external driver"})
        elif same_id_url != payload["driver_url"]:
            issues.append({
                "code": "driver_url_stale",
                "severity": "error",
                "message": "Driver ID is registered with a different URL; use Repair URL in the Registration matrix",
                "driver": same_id,
            })
        else:
            issues.append({"code": "driver_id_exists", "severity": "warning", "message": "Driver ID is already registered", "driver": same_id})
    if same_url and not same_id:
        issues.append({"code": "driver_url_exists", "severity": "warning", "message": "The same driver URL is already registered", "driver": same_url})
    return {"ok": reachable and not any(i["severity"] == "error" for i in issues), "reachable": reachable,
            "driver_id": payload["driver_id"], "driver_url": payload["driver_url"], "issues": issues}


def _collect_diagnostics() -> dict[str, Any]:
    docker_version = None
    disk = shutil.disk_usage(DATA_DIR)
    try:
        docker_version = get_docker().version().get("Version")
    except Exception:
        pass
    remotes = load_remotes()
    remote_summary = [{"id":r["id"], "name":r["name"], "reachable":r["reachable"]} for r in _remote_health_overview()]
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
@serialize_allocation
def api_settings_import(body: SettingsImportBody) -> dict[str, Any]:
    _ensure_system_idle()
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
@serialize_allocation
def api_service_restart() -> dict[str, Any]:
    _ensure_maintenance_idle()
    if not _can_restart_service():
        raise HTTPException(409, f"Service restart is not available; restart {service_unit_val()} manually")
    record_event("state", None, f"installer service restart requested: {service_unit_val()}")
    subprocess.Popen(["systemd-run", "--no-block", "--collect", "systemctl", "restart", service_unit_val()],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return {"ok": True, "service": service_unit_val()}


@app.put("/api/instances/{instance_id}/update-policy", dependencies=[Depends(require_token)])
@serialize_allocation
def api_update_policy(instance_id: str, body: UpdatePolicyBody) -> dict[str, Any]:
    _ensure_instance_idle(instance_id)
    if body.mode not in {"off", "notify", "stable", "prerelease", "scheduled"}:
        raise HTTPException(400, "Invalid update policy")
    if body.mode == "scheduled" and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d-([01]\d|2[0-3]):[0-5]\d", body.maintenance_window.strip()):
        raise HTTPException(400, "Maintenance window must be HH:MM-HH:MM")
    with _state_lock:
        state = load_state(); rec = state.get("integrations", {}).get(instance_id)
        if not rec: raise HTTPException(404, "Instance is not installed")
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
    buf = backup_archive({"state.json": STATE_FILE, "config": CONFIG_DIR,
                          "integration-data": RUNTIME_DATA_DIR})
    fn = "uc-installer-backup-" + datetime.now().strftime("%Y%m%d-%H%M%S") + ".tar.gz"
    return StreamingResponse(
        buf, media_type="application/gzip",
        headers={"Content-Disposition": f'attachment; filename="{fn}"'},
    )


@app.post("/api/restore", dependencies=[Depends(require_token)])
async def api_restore(file: UploadFile = File(...)) -> dict[str, Any]:
    data = await file.read()
    with _allocation_lock:
        _ensure_maintenance_idle()
        _assert_fresh_restore()
        try:
            restore_backup(data, DATA_DIR)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(400, f"Invalid backup archive: {exc}")
        record_event("state", None, "restored config, integration data, and state from backup")
        return {"status": "restored", "note": "Rebuild instances to recreate their containers."}


@app.get("/api/instances/{instance_id}/backup", dependencies=[Depends(require_token)])
def api_instance_backup(instance_id: str):
    rec = load_state()["integrations"].get(instance_id)
    if rec is None:
        raise HTTPException(404, "Instance is not installed")
    buf = backup_archive({
        f"{instance_id}/config": CONFIG_DIR / instance_id,
        f"{instance_id}/integration-data": RUNTIME_DATA_DIR / instance_id,
    }, {f"{instance_id}/instance.json": json.dumps(rec, indent=2).encode()})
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
    with _allocation_lock:
        _ensure_instance_idle(instance_id)
        destinations = {
            "config": CONFIG_DIR / instance_id,
            "integration-data": RUNTIME_DATA_DIR / instance_id,
        }
        rec = _installed_record(instance_id)
        if not docker_available():
            raise HTTPException(503, "Docker is not available")
        job = new_job("instance-restore", instance_id, int(rec["port"]))
        threading.Thread(target=_reconfigure_extended, args=(rec, job, None, lambda: restore_instance_backup(data, destinations, replace=True)), daemon=True).start()
        return {"job_id": job.id, "status": "queued"}


class ReconcileOptions(BaseModel):
    adopt: bool = True
    remove_stale: bool = False
    restart_stopped: bool = False


class PruneOptions(BaseModel):
    unused_local: bool = True
    dangling: bool = True
    build_cache: bool = False

@app.post("/api/maintenance/prune", dependencies=[Depends(require_token)])
@serialize_allocation
def api_prune(options: PruneOptions | None = None) -> dict[str, Any]:
    _ensure_maintenance_idle()
    options = options or PruneOptions()
    if not docker_available():
        raise HTTPException(503, "Docker is not available")
    client = get_docker()
    in_use = {rec.get("image") for rec in load_state()["integrations"].values()}
    protected_ids = {rec.get("image_id") for rec in load_state()["integrations"].values()} | {d.get("image_id") for d in _operations().deployments() if (SNAPSHOT_DIR / d["instance_id"] / d["snapshot"]).is_file()}
    removed: list[str] = []
    reclaimed = 0
    if options.unused_local:
        try:
            for img in client.images.list():
                tags = img.tags or []
                local = [t for t in tags if t.startswith("uc-local/")]
                if local and img.id not in protected_ids and not any(t in in_use or t.startswith("uc-history/") for t in tags):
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
@serialize_allocation
def api_reconcile(options: ReconcileOptions | None = None) -> dict[str, Any]:
    _ensure_maintenance_idle()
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
    try:
        with _allocation_lock:
            rec = load_state()["integrations"].get(iid)
            if not rec:
                return
            upd = compute_update(rec)
            if upd.get("auto_blocked") or not update_due(update_policy(rec), upd) or upd.get("latest_version") != target:
                return
            container = _container_for(iid)
            if container is None or container.status != "running":
                return
            job = new_job("auto-update", iid, int(rec["port"]))
        record_event("update", iid, f"auto-updating {rec.get('label', iid)} to {target}")
        do_rebuild(rec, job, version=target, preserve_selection=True)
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
        "token": "",
        "token_configured": bool(token_val()),
        "webhook": a["webhook"],
        "events": a["events"],
        "categories": NOTIFY_CATEGORIES,
        # read-only, set at install time (env / systemd unit)
        "bind_host": os.environ.get("UC_INSTALLER_HOST", "0.0.0.0"),
        "bind_port": int(os.environ.get("UC_INSTALLER_PORT", "8900")),
        "data_dir": str(DATA_DIR),
    }


@app.post("/api/setup", dependencies=[Depends(require_token)])
@serialize_allocation
def api_post_setup(body: SetupBody) -> dict[str, Any]:
    _ensure_system_idle()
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
        _registry_service.invalidate()
        _version_service.invalidate()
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
@serialize_allocation
def api_put_alerts(body: AlertSettingsBody) -> dict[str, Any]:
    _ensure_system_idle()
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
            _ensure_system_idle()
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
                for iid, rec in state.items():
                    try:
                        upd = compute_update(rec)
                    except Exception:  # noqa: BLE001
                        continue
                    if upd.get("update_available"):
                        target = upd.get("latest_version")
                        policy = update_policy(rec)
                        if not upd.get("auto_blocked") and update_due(policy, upd) and target and iid not in _autoupdate_inflight and time.monotonic() >= _autoupdate_retry_after.get(iid, 0):
                            container = _container_for(iid)
                            if container is None or container.status != "running":
                                continue
                            _autoupdate_inflight.add(iid)
                            threading.Thread(target=_auto_update_instance,
                                             args=(iid, target), daemon=True).start()
                        elif not upd.get("blocked") and policy.get("mode") == "notify" and (iid, target) not in _notified_updates:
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



# ---- Backend-owned dashboard snapshots ------------------------------------
# Data reads are local only. Live network checks remain in explicit mutations,
# connection tests, logs and installer/build operations.
_snapshots = {}
_version_requests = set()
_version_requests_lock = threading.Lock()


def _request_snapshots(*names):
    for name in names:
        slot = _snapshots.get(name)
        if slot is not None:
            slot.request()


def _cached_registry_seed():
    try:
        if REGISTRY_CACHE.exists():
            return {**_registry_view(json.loads(REGISTRY_CACHE.read_text())), "stale": True}
    except Exception:
        pass
    return {"integrations": [], "categories": [], "developers": {}, "stale": True}


def _collect_registry_snapshot():
    source = registry_url_val()
    result = _collect_registry(refresh=True)
    if source != registry_url_val():
        raise RuntimeError("Registry source changed during refresh")
    return {**result, "source": source}


def _collect_web_ui_snapshot():
    from concurrent.futures import ThreadPoolExecutor

    def inspect(row):
        iid, rec = row
        candidates = []
        try:
            container = _container_for(iid)
            if container is not None and (container.attrs.get("Config", {}).get("Labels") or {}).get(LABEL_MANAGED) == "managed":
                candidates = discover_web_ui(container, rec.get("port"))["candidates"]
        except Exception:
            pass
        return iid, {"updated_at": rec.get("updated_at"), "candidates": candidates}

    with ThreadPoolExecutor(max_workers=4) as pool:
        return dict(pool.map(inspect, load_state()["integrations"].items()))


def _web_ui_candidates(iid, rec):
    slot = _snapshots.get("web_ui")
    if slot is None:
        return []
    value, _ = slot.read()
    row = (value or {}).get(iid, {})
    return row.get("candidates", []) if row.get("updated_at") == rec.get("updated_at") else []


def _collect_runtime_snapshot():
    return {r["id"]: {k:r.get(k) for k in ("status", "health", "restart_count", "last_error", "exit_code")}
            | {"updated_at":r.get("updated_at")} for r in _collect_installed()}


def _collect_stats_snapshot():
    _refresh_stats()
    data = _stats_cache["data"]
    try:
        HISTORY.sample(load_state()["integrations"], data)
    except Exception:
        pass  # History failure must not make live metrics unavailable.
    return data


def _collect_version_snapshot():
    # The complete unfolded.tools catalog supplies release metadata in bulk.
    # Only installed/custom or explicitly requested missing repositories use
    # GitHub fallback; do not query hundreds of repos on startup.
    registry = _registry_service.cache or {}
    if not registry:
        try:
            registry = json.loads(REGISTRY_CACHE.read_text())
        except Exception:
            pass
    entries = {e["id"]: e for e in registry.get("integrations", []) if e.get("id")}
    state = load_state()["integrations"]
    for rec in state.values():
        iid = rec.get("integration_id", rec["id"])
        entries.setdefault(iid, entry_from_record(rec))
    with _version_requests_lock:
        requested = set(_version_requests)
    previous, _ = _snapshots["versions"].read()
    result = {}
    installed = {rec.get("integration_id", rec["id"]) for rec in state.values()}
    for iid, entry in entries.items():
        rows = registry_versions(entry)
        if rows or (registry.get("versions_complete") is True and isinstance(entry.get("versions"), dict)):
            result[iid] = {"versions": rows, "repository":entry.get("repository")}
        elif iid in installed or iid in requested:
            rows = repo_versions(entry.get("repository") or "")
            old = (previous or {}).get(iid, {})
            if not rows and old.get("repository") == entry.get("repository"):
                rows = old.get("versions", [])
            result[iid] = {"versions": rows, "repository":entry.get("repository")}
        elif iid in (previous or {}):
            old = previous[iid]
            if old.get("repository") == entry.get("repository"):
                result[iid] = old
    return result


def _cached_meta(name):
    return _snapshots[name].read()[1]


def _snapshot_value(name, default):
    value, _ = _snapshots[name].read()
    return default if value is None else value


def _health_local():
    return {"token_required": bool(token_val()), "setup_complete": load_settings()["setup_complete"],
            "port_start": get_port_start(), "data_dir": str(DATA_DIR),
            "host_arch": platform.machine(), "archive_supported": platform.machine().lower() in ("aarch64","arm64"),
            "bind_host": os.environ.get("UC_INSTALLER_HOST","0.0.0.0"),
            "bind_port": int(os.environ.get("UC_INSTALLER_PORT","8900"))}


@app.get("/api/health")
def health():
    return {**_snapshot_value("health", {}), **_health_local(), "cache":_cached_meta("health")}


@app.get("/api/registry", dependencies=[Depends(require_token)])
def api_registry(refresh: bool = False):
    if refresh:
        ticket = _snapshots["registry"].request()
    else:
        ticket = None
    data = _snapshot_value("registry", {"integrations":[], "categories":[], "developers":{}})
    meta = _cached_meta("registry")
    if data.get("source") not in (None, registry_url_val()):
        data = {"integrations":[], "categories":[], "developers":{}, "stale":True}
    installed = _installed_ids()
    return {**data, "integrations":[{**i,"installed":i["id"] in installed} for i in data.get("integrations",[])],
            "stale":bool(data.get("stale") or meta["error"]), "cache":meta, "refresh_ticket":ticket}


@app.get("/api/installed", dependencies=[Depends(require_token)])
def api_installed():
    runtime = _snapshot_value("runtime", {})
    result = []
    for iid, rec in load_state()["integrations"].items():
        cached = runtime.get(iid, {})
        if cached.get("updated_at") != rec.get("updated_at"):
            cached = {}
        result.append({**rec, "web_ui_candidates": _web_ui_candidates(iid, rec),
                       "status":cached.get("status","unknown"), "health":cached.get("health"),
                       "restart_count":cached.get("restart_count",0), "exit_code":cached.get("exit_code"),
                       "last_error":cached.get("last_error","")})
    return sorted(result,key=lambda r:r.get("name","").lower())


@app.get("/api/updates", dependencies=[Depends(require_token)])
def api_updates():
    data = _snapshot_value("updates", {})
    return {iid:row for iid,rec in load_state()["integrations"].items()
            if (row:=data.get(iid)) and row.get("installed_version")== (rec.get("version") or "latest")
            and row.get("policy_mode")==update_policy(rec).get("mode")
            and (row.get("controls") or {})==(rec.get("update_controls") or {})}


@app.get("/api/registrations", dependencies=[Depends(require_token)])
def api_registrations_endpoint():
    return api_registrations()


@app.get("/api/remotes/{rid}/drivers", dependencies=[Depends(require_token)])
def api_remotes_drivers(rid: str):
    remote = _get_remote_or_404(rid)
    data = _snapshot_value("remotes", {}).get(rid,{})
    if data.get("identity") != _remote_identity(remote) or "drivers" not in data:
        _snapshots["remotes"].request()
        raise HTTPException(503,"Remote driver information not yet available; retry shortly")
    return data["drivers"]


@app.get("/api/integrations/{integration_id}/versions", dependencies=[Depends(require_token)])
def api_versions(integration_id: str):
    data = _snapshot_value("versions", {}).get(integration_id)
    if data is None:
        # Registry data is already cached locally, including releases. Read it
        # directly while the fallback collector works on other integrations.
        raw = _registry_service.cache or {}
        entry = next((e for e in raw.get("integrations",[]) if e.get("id")==integration_id),None)
        if entry:
            rows = registry_versions(entry)
            if rows or (raw.get("versions_complete") is True and isinstance(entry.get("versions"),dict)):
                data = {"versions":rows,"repository":entry.get("repository")}
    if data is None:
        # Keep the select responsive; a first lookup for an uncached custom
        # integration is populated by the worker, not by the HTTP request.
        with _version_requests_lock:
            new_request = integration_id not in _version_requests
            _version_requests.add(integration_id)
        if new_request or not _cached_meta("versions")["refreshing"]:
            _snapshots["versions"].request()
    rec = next((r for r in load_state()["integrations"].values()
                if r.get("integration_id",r["id"])==integration_id),None)
    return {"current":(rec or {}).get("version"),"installed":rec is not None,
            "versions":[{"tag":"latest","published_at":None,"prerelease":False}]+(data or {}).get("versions",[]),
            "pending":data is None and _cached_meta("versions")["refreshing"]}


@app.get("/api/update/status", dependencies=[Depends(require_token)])
def api_update_status(refresh: bool = False):
    ticket = _snapshots["self_update"].request() if refresh else None
    data = _snapshot_value("self_update", {})
    meta = _cached_meta("self_update")
    if not data or data.get("repo") != update_repo() or data.get("branch") != update_branch() or data.get("dev_builds") != bool(load_settings().get("dev_builds")):
        data = {"repo":update_repo(),"branch":update_branch(),"current":{},"update_available":False,
                "warning":"Installer update status is being collected"}
    return {**data,"cache":meta,"refresh_ticket":ticket}


@app.get("/api/update/builds", dependencies=[Depends(require_token)])
def api_update_builds():
    data = _snapshot_value("builds", {})
    if not data or data.get("repo") != update_repo() or data.get("dev_builds") != bool(load_settings().get("dev_builds")):
        data = {"repo":update_repo(),"configured_branch":update_branch(),"current":{},"refs":[],
                "dev_builds":bool(load_settings().get("dev_builds")),"error":"Build information is being collected"}
    return {**data,"cache":_cached_meta("builds")}


@app.get("/api/health/overview", dependencies=[Depends(require_token)])
def api_health_overview():
    data = _snapshot_value("overview", None)
    if data is None:
        raise HTTPException(503,"Host health snapshot is being collected")
    return {**data,"cache":_cached_meta("overview")}


@app.get("/api/diagnostics", dependencies=[Depends(require_token)])
def api_diagnostics():
    data = _snapshot_value("diagnostics", None)
    if data is None:
        raise HTTPException(503,"Diagnostics snapshot is being collected")
    return {**data,"cache":_cached_meta("diagnostics")}


@app.post("/api/dashboard/refresh", dependencies=[Depends(require_token)])
def api_dashboard_refresh(domain: str = "runtime"):
    if domain not in ("runtime", "stats", "remotes", "registry", "versions", "updates", "self_update", "builds", "overview", "diagnostics"):
        raise HTTPException(400,"Unknown refresh domain")
    return {"ticket":_snapshots[domain].request()}


@app.get("/api/dashboard", dependencies=[Depends(require_token)])
def api_dashboard():
    # One coherent response assembled from local state and published snapshots.
    # No HTTP, Docker or Git command is executed here.
    return {"installed":api_installed(), "registry":api_registry(),
            "registrations":api_registrations(), "stats":api_stats(),
            "updates":api_updates(), "remotes":api_remotes_list(),
            "remote_health":_remote_health_overview(),
            "deployment_recovery":_recovery_summary(),
            "health":health(), "installer_update":api_update_status(),
            "cache":{name:slot.read()[1] for name,slot in _snapshots.items()}}


_runtime_cache_dir = DATA_DIR / "dashboard-cache"
_persisted_at = {}


def _restore_local_snapshot(name):
    try:
        path = _runtime_cache_dir / (name + ".json")
        if time.time() - path.stat().st_mtime > 86400:
            return {}
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _persist_local_snapshot(name):
    now = time.monotonic()
    if now - _persisted_at.get(name, -1000) < 30:
        return
    value, _ = _snapshots[name].read()
    _runtime_cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(_runtime_cache_dir, 0o700)
    path = _runtime_cache_dir / (name + ".json")
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(value, stream, separators=(",", ":"))
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    _persisted_at[name] = now


def _start_snapshot_workers():
    runtime = _restore_local_snapshot("runtime")
    stats = _restore_local_snapshot("stats")
    # Persist runtime measurements only, not credentials, raw driver lists or
    # installed environment variables. Registry already has its own disk cache.
    _stats_cache["data"] = stats
    _snapshots.update({
        "runtime":Snapshot(_collect_runtime_snapshot,3,runtime,
                           lambda:_persist_local_snapshot("runtime"),restored=bool(runtime)),
        "web_ui":Snapshot(_collect_web_ui_snapshot,60,{}),
        "stats":Snapshot(_collect_stats_snapshot,5,stats,
                         lambda:_persist_local_snapshot("stats"),restored=bool(stats)),
        "remotes":Snapshot(_collect_remote_snapshot,15,{}),
        "registry":Snapshot(_collect_registry_snapshot,300,_cached_registry_seed(),
                            lambda:_request_snapshots("versions","health")),
        "versions":Snapshot(_collect_version_snapshot,300,{},lambda:_request_snapshots("updates")),
        "updates":Snapshot(_collect_updates,60,{}),
        "health":Snapshot(_collect_health,15,{}),
        "self_update":Snapshot(_collect_update_status,120,{}),
        "builds":Snapshot(_collect_update_builds,300,{}),
        "overview":Snapshot(_collect_health_overview,10),
        "diagnostics":Snapshot(_collect_diagnostics,30),
    })
    for slot in _snapshots.values():
        slot.start()



# ---- static frontend -------------------------------------------------------

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
def index():
    index_file = STATIC_DIR / "index.html"
    if index_file.exists():
        return FileResponse(str(index_file))
    return JSONResponse({"detail": "UI not found"}, status_code=404)


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------



# Adopt any orphaned managed containers into state on startup.
def _startup_reconcile():
    global _settings_cache, _alerts_cache
    try:
        with _allocation_lock:
            recover_import(DATA_DIR)
            _settings_cache = None
            _alerts_cache = None
            resume_frozen(BACKUP_FREEZE_FILE, _container_for)
            _cleanup_backup_work()
            for journal in journals(DEPLOYMENT_DIR):
                iid = journal.data["instance_id"]
                try:
                    _recover_deployment(journal, Job("deployment-recovery", iid))
                    record_event("state", iid, "Recovered interrupted deployment at startup")
                except Exception as exc:
                    record_event("error", iid, f"Deployment recovery incomplete ({type(exc).__name__}); retry from diagnostics")
            reconcile_state()
            _recover_queued_jobs()
            _recover_update_batches()
    except Exception as exc:
        record_event("error", None, f"Startup recovery failed ({type(exc).__name__})")
    finally:
        _startup_ready.set()

if os.environ.get("UC_INSTALLER_DISABLE_BACKGROUND") != "1":
    registry_commit()
    threading.Thread(target=_startup_reconcile, daemon=True).start()
    _start_snapshot_workers()
    threading.Thread(target=_alert_monitor, daemon=True).start()
    threading.Thread(target=_p2_monitor, daemon=True).start()
    threading.Thread(target=_queue_worker, daemon=True).start()

if __name__ == "__main__":
    import uvicorn

    host = os.environ.get("UC_INSTALLER_HOST", "0.0.0.0")
    port = int(os.environ.get("UC_INSTALLER_PORT", "8900"))
    if not token_val():
        print("WARNING: no access token is set — the web UI and Docker "
              "control are open to anyone who can reach this port.")
    print(f"UC External Integration Installer -> http://{host}:{port}  (data: {DATA_DIR})")
    # Uvicorn waits for active responses before running ASGI shutdown hooks.
    # Notify long-lived dashboard streams at signal receipt, not in lifespan
    # shutdown, and bound the wait for any other outstanding connections.
    class InstallerServer(uvicorn.Server):
        def handle_exit(self, sig, frame):
            _shutdown_requested.set()
            super().handle_exit(sig, frame)

    InstallerServer(uvicorn.Config(app, host=host, port=port,
                                   timeout_graceful_shutdown=10)).run()
