"""Portable deployment templates. Definitions never contain environment values or Remote credentials."""
from __future__ import annotations

import copy
import hashlib
import json
import re
import threading
import time
import urllib.parse
import uuid
from pathlib import Path, PurePosixPath

from .advanced import normalize_runtime
from .deployment import atomic_json

KEY = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")
INTEGRATION = re.compile(r"[a-z0-9][a-z0-9_.-]{0,71}\Z")
ENV = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}\Z")
DRIVER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
RESERVED_ENV = {"UC_CONFIG_HOME", "UC_INTEGRATION_INTERFACE", "UC_INTEGRATION_HTTP_PORT",
                "UC_INTEGRATION_HTTP_HOST", "UC_ENTRYPOINT", "PYTHONPATH"}
MAX_MEMBERS = 30
MAX_TEMPLATES = 100
MAX_BYTES = 512 * 1024


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def obj(value, allowed, label):
    if not isinstance(value, dict) or set(value) - set(allowed):
        raise ValueError(f"{label} contains unknown fields or is not an object")
    return value


def string(value, label, maximum=120, required=True):
    if not isinstance(value, str) or len(value) > maximum or any(ord(c) < 32 for c in value):
        raise ValueError(f"Invalid {label}")
    value = value.strip()
    if required and not value:
        raise ValueError(f"{label} is required")
    return value


def key(value, label):
    if not isinstance(value, str) or not KEY.fullmatch(value):
        raise ValueError(f"Invalid {label}; use lowercase letters, digits, hyphens and underscores")
    return value


def repository(value):
    value = string(value, "repository URL", 500)
    p = urllib.parse.urlsplit(value)
    if p.scheme != "https" or not p.hostname or p.username or p.password or p.query or p.fragment:
        raise ValueError("Repository URLs must use HTTPS without embedded credentials, query or fragment")
    if not p.path.strip("/") or any(part in (".", "..") for part in p.path.split("/")) or "%" in p.path or "\\" in p.path:
        raise ValueError("Invalid repository path")
    # Reject malformed ports early.
    port = p.port
    return urllib.parse.urlunsplit(("https", p.hostname.lower() + (f":{port}" if port else ""), p.path.rstrip("/").removesuffix(".git"), "", ""))


def relative(value):
    value = string(value, "repository-relative path", 250, False)
    if not value:
        return ""
    p = PurePosixPath(value)
    if p.is_absolute() or ".." in p.parts or "\\" in value or str(p) != value:
        raise ValueError("Build paths must remain inside the repository")
    return value


def ref(value):
    value = string(value, "version/ref", 200)
    if value.startswith("-") or any(c.isspace() for c in value) or any(c in value for c in ("..", "@{", "\\", "~", "^", ":", "?", "*", "[")):
        raise ValueError("Invalid version/ref")
    return value


def policy(value):
    v = obj(value or {}, ("mode", "delay_days", "maintenance_window"), "Update policy")
    mode = v.get("mode", "notify")
    days = v.get("delay_days", 0)
    window = v.get("maintenance_window", "")
    if mode not in ("off", "notify", "stable", "prerelease", "scheduled"):
        raise ValueError("Invalid update policy mode")
    if type(days) is not int or not 0 <= days <= 365:
        raise ValueError("Update delay must be between 0 and 365 days")
    if not isinstance(window, str) or (window and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d-([01]\d|2[0-3]):[0-5]\d", window)) or (mode == "scheduled" and not window):
        raise ValueError("Maintenance window must be HH:MM-HH:MM")
    return {"mode": mode, "delay_days": days, "maintenance_window": window}


def normalize_member(value, roles):
    v = obj(value, ("key", "source", "integration_id", "repository", "name", "driver_id",
                    "build", "version", "port", "environment_keys", "runtime", "update_policy", "remote_roles"), "Member")
    member_key = key(v.get("key"), "member key")
    iid = v.get("integration_id")
    if not isinstance(iid, str) or not INTEGRATION.fullmatch(iid):
        raise ValueError("Invalid integration ID")
    source = v.get("source", "registry")
    if source not in ("registry", "custom"):
        raise ValueError("Template source must be registry or custom repository")
    repo = repository(v.get("repository"))
    name = string(v.get("name", iid), "integration name")
    driver = v.get("driver_id", "")
    build = obj(v.get("build") or {}, ("source_subdir", "dockerfile", "python_entrypoint", "ws_path"), "Build options")
    if source == "registry":
        if build or driver:
            raise ValueError("Registry members cannot override registry driver identity or build options")
        build = {}
    else:
        if not isinstance(driver, str) or not DRIVER.fullmatch(driver):
            raise ValueError("Custom repositories require an explicit driver ID")
        clean = {k: relative(build.get(k, "")) for k in ("source_subdir", "dockerfile", "python_entrypoint")}
        ws = string(build.get("ws_path", ""), "WebSocket path", 256, False)
        if ws and (not ws.startswith("/") or ws.startswith("//") or "?" in ws or "#" in ws or "\\" in ws or ".." in PurePosixPath(ws).parts):
            raise ValueError("Invalid WebSocket path")
        clean["ws_path"] = ws.rstrip("/")
        build = {k: val for k, val in clean.items() if val}
    port = v.get("port")
    if port is not None and (type(port) is not int or not 1 <= port <= 65535):
        raise ValueError("Port must be null (auto) or 1–65535")
    env = v.get("environment_keys", [])
    if not isinstance(env, list) or len(env) > 64 or not all(isinstance(k, str) and ENV.fullmatch(k) and k not in RESERVED_ENV for k in env) or len(set(env)) != len(env):
        raise ValueError("Environment keys must be unique valid variable names; installer-managed variables cannot be overridden")
    selected = v.get("remote_roles", [])
    if not isinstance(selected, list) or not all(isinstance(r, str) and r in roles for r in selected) or len(set(selected)) != len(selected):
        raise ValueError("Invalid or duplicate Remote role")
    runtime = obj(v.get("runtime") or {}, ("cpu", "memory_mb", "restart", "restart_retries",
                  "network", "ports", "mounts", "devices"), "Runtime")
    for field, allowed in (("ports", ("host", "container", "protocol")),
                           ("mounts", ("name", "target", "read_only")),
                           ("devices", ("host", "target", "permissions"))):
        values = runtime.get(field, [])
        if not isinstance(values, list):
            raise ValueError(f"{field} must be a list")
        for item in values:
            obj(item, allowed, field)
    # When auto-allocating choose a temporary port not among configured mappings.
    occupied = {p.get(k) for p in runtime.get("ports", []) for k in ("host", "container")
                if type(p.get(k)) is int and p.get("protocol", "tcp") == "tcp"}
    validation_port = port or next(p for p in range(1, 65536) if p not in occupied)
    runtime = normalize_runtime(runtime, validation_port)
    return {"key": member_key, "source": source, "integration_id": iid, "repository": repo,
            "name": name, "driver_id": driver, "build": build, "version": ref(v.get("version", "latest")),
            "port": port, "environment_keys": env, "runtime": runtime,
            "update_policy": policy(v.get("update_policy")), "remote_roles": selected}


def normalize_template(value):
    if len(json.dumps(value, ensure_ascii=False).encode()) > MAX_BYTES:
        raise ValueError("Template exceeds 512 KiB")
    v = obj(value, ("format", "name", "description", "roles", "members", "stop_on_error"), "Template")
    if type(v.get("format", 1)) is not int or v.get("format", 1) != 1:
        raise ValueError("Unsupported template format")
    roles = v.get("roles", [])
    if not isinstance(roles, list) or len(roles) > 30:
        raise ValueError("Expected at most 30 Remote roles")
    roles = [key(r, "Remote role") for r in roles]
    if len(roles) != len(set(roles)):
        raise ValueError("Duplicate Remote roles")
    members = v.get("members")
    if not isinstance(members, list) or not 1 <= len(members) <= MAX_MEMBERS:
        raise ValueError(f"Templates require 1–{MAX_MEMBERS} integrations")
    members = [normalize_member(m, roles) for m in members]
    if len({m["key"] for m in members}) != len(members):
        raise ValueError("Duplicate member keys")
    if set(roles) != {r for m in members for r in m["remote_roles"]}:
        raise ValueError("Every Remote role must be used by at least one member")
    stop = v.get("stop_on_error", True)
    if type(stop) is not bool:
        raise ValueError("stop_on_error must be a boolean")
    return {"format": 1, "name": string(v.get("name"), "template name"),
            "description": string(v.get("description", ""), "description", 2000, False),
            "roles": roles, "members": members, "stop_on_error": stop}


def deploy_values(template, mapping, environment, port_overrides=None):
    """Validate transient inputs without storing or returning their values."""
    roles = set(template["roles"])
    if not isinstance(mapping, dict) or set(mapping) != roles or not all(v is None or isinstance(v, str) and 1 <= len(v) <= 128 for v in mapping.values()):
        raise ValueError("Explicitly map or skip every Remote role")
    if not isinstance(environment, dict) or set(environment) - {m["key"] for m in template["members"]}:
        raise ValueError("Unknown environment member")
    result = {}
    for m in template["members"]:
        values = environment.get(m["key"], {})
        if not isinstance(values, dict) or set(values) != set(m["environment_keys"]):
            raise ValueError(f"Supply every requested environment value for {m['key']}")
        if not all(isinstance(v, str) and len(v) <= 16384 and "\x00" not in v for v in values.values()):
            raise ValueError("Environment values must be strings of at most 16384 characters")
        result[m["key"]] = dict(values)
    overrides = port_overrides or {}
    if not isinstance(overrides, dict) or set(overrides) - {m["key"] for m in template["members"]}:
        raise ValueError("Unknown port override member")
    if any(v is not None and (type(v) is not int or not 1 <= v <= 65535) for v in overrides.values()):
        raise ValueError("Port overrides must be null (auto) or 1–65535")
    return result, dict(overrides)


class TemplateStore:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.RLock()

    def load(self):
        if not self.path.exists():
            return {}
        data = json.loads(self.path.read_text())
        if not isinstance(data, dict):
            raise ValueError("Invalid template store")
        return data

    def list(self):
        with self.lock:
            return sorted(self.load().values(), key=lambda r: (r["template"]["name"].casefold(), r["id"]))

    def get(self, identity):
        with self.lock:
            return self.load().get(identity)

    def save(self, value, identity=None, revision=None):
        value = normalize_template(value)
        with self.lock:
            rows = self.load()
            if identity is not None:
                old = rows.get(identity)
                if old is None:
                    raise KeyError("Template not found")
                if old["revision"] != revision:
                    raise RuntimeError("Template changed; reload before saving")
            else:
                if len(rows) >= MAX_TEMPLATES:
                    raise ValueError("Template limit reached")
                identity = uuid.uuid4().hex
                old = None
            row = {"id": identity, "revision": uuid.uuid4().hex, "template": value,
                   "created_at": old["created_at"] if old else time.time(), "updated_at": time.time()}
            rows[identity] = row
            atomic_json(self.path, rows)
            return row

    def remove(self, identity, revision):
        with self.lock:
            rows = self.load()
            if identity not in rows:
                raise KeyError("Template not found")
            if rows[identity]["revision"] != revision:
                raise RuntimeError("Template changed; reload before deleting")
            del rows[identity]
            atomic_json(self.path, rows)


class TemplateDeployment:
    """Sequential member orchestration; each reserved job survives through registration."""
    def __init__(self, parent, template_name, items, stop_on_error):
        self.parent = parent
        self.name = template_name
        self.items = items
        self.stop_on_error = stop_on_error
        self.lock = threading.RLock()
        self.stopping = threading.Event()
        self.results = {row["key"]: {"outcome": "queued", "installation": "queued", "registrations": []}
                        for row in items}

    def stop(self):
        self.stopping.set()

    def change(self, key, **values):
        with self.lock:
            self.results[key].update(values)

    def registration(self, key, result):
        with self.lock:
            self.results[key]["registrations"].append(result)

    def view(self):
        with self.lock:
            return {"id": self.parent.id, "name": self.name, "status": self.parent.status,
                    "stop_requested": self.stopping.is_set(), "stop_on_error": self.stop_on_error,
                    "items": [{**{k: row[k] for k in ("key", "instance_id", "name", "version", "port", "driver_id")},
                               **copy.deepcopy(self.results[row["key"]]), "job_id": row["job"].id,
                               "progress": row["job"].to_dict()["progress"]} for row in self.items]}

    def run(self, execute):
        errors = completed = skipped = 0
        try:
            for index, row in enumerate(self.items):
                job, key = row["job"], row["key"]
                if self.stopping.is_set() or (errors and self.stop_on_error):
                    self.change(key, outcome="skipped", installation="skipped")
                    job.finish("error", "Skipped: deployment stopped or previous member failed")
                    skipped += 1
                    continue
                self.parent.stage(int(index / len(self.items) * 100), "Deploying " + row["name"])
                self.change(key, outcome="running", installation="running")
                try:
                    execute(self, row)
                except Exception as exc:
                    job.finish("error", f"Template member failed ({type(exc).__name__})")
                if job.status == "running":
                    job.finish("error", "Deployment worker returned without an outcome")
                if job.status == "success":
                    completed += 1
                    self.change(key, outcome="success")
                else:
                    errors += 1
                    current = self.results[key]["installation"]
                    self.change(key, outcome="partial" if current == "success" else "error",
                                installation="error" if current == "running" else current)
                self.parent.log(f"{key}: {self.results[key]['outcome']}")
        finally:
            # Drop transient environment values as soon as the batch ends.
            for row in self.items:
                row.pop("environment", None)
                if row["job"].status == "running":
                    row["job"].finish("error", "Deployment interrupted")
                    self.change(row["key"], outcome="error", installation="unknown")
            self.parent.finish("success" if completed == len(self.items) else "error",
                               f"{completed} completed, {errors} failed or partial, {skipped} skipped")
