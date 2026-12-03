"""Read-only entity discovery, exact command metadata and dependency analysis."""
from __future__ import annotations

import base64
import json
import ssl
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

import httpx
from websockets.sync.client import connect


def quote(value):
    return urllib.parse.quote(str(value), safe="")


def label(value):
    if isinstance(value, dict):
        return str(value.get("en") or next(iter(value.values()), ""))
    return str(value or "")


def safe_value(value):
    """Do not return credential-like fields in entity metadata or attributes."""
    if isinstance(value, dict):
        return {k: safe_value(v) for k, v in value.items()
                if not any(term in str(k).lower() for term in
                           ("password", "token", "secret", "credential", "cookie", "authorization", "api_key", "apikey"))
                and str(k).lower() != "pin"}
    if isinstance(value, list):
        return [safe_value(v) for v in value]
    return value


class CoreRead:
    def __init__(self, request, remote):
        self.request = request
        self.remote = remote

    def get(self, path, missing=False):
        r = self.request(self.remote, "GET", path, timeout=6)
        if missing and r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

    def pages(self, path, params=None):
        rows = []
        params = dict(params or {})
        for page in range(1, 101):
            query = urllib.parse.urlencode({**params, "page": page, "limit": 100}, doseq=True)
            response = self.request(self.remote, "GET", path + "?" + query, timeout=6)
            response.raise_for_status()
            batch = response.json()
            if not isinstance(batch, list) or not all(isinstance(x, dict) for x in batch):
                raise ValueError("Invalid Core API collection")
            rows.extend(batch)
            total = response.headers.get("Pagination-Count")
            if total is not None:
                if len(rows) >= int(total):
                    return rows
                if not batch:
                    raise RuntimeError("Incomplete Core API pagination")
            elif len(batch) < 100:
                return rows
        raise RuntimeError("Core API pagination limit reached")

    def driver(self, driver_id):
        return self.get("/intg/drivers/" + quote(driver_id), missing=True)

    def instances(self, driver_id):
        return [i for i in self.pages("/intg/instances") if i.get("driver_id") == driver_id]

    def configured(self, instances):
        ids = {i["integration_id"] for i in instances}
        if not ids:
            return []
        # Filter locally as well: older firmware may ignore query filters.
        return [e for e in self.pages("/entities") if e.get("integration_id") in ids]

    def entities(self, driver_id):
        instances = self.instances(driver_id)
        configured = self.configured(instances)
        rows = {(e["integration_id"], e["entity_id"]): {**entity_view(e), "configured": True}
                for e in configured}
        issues = []
        for instance in instances:
            iid = instance["integration_id"]
            try:
                for e in self.pages("/intg/instances/" + quote(iid) + "/entities", {"filter": "NEW"}):
                    key = (iid, e["entity_id"])
                    if key not in rows:
                        rows[key] = {**entity_view(e), "integration_id": iid, "configured": False}
            except Exception as exc:
                issues.append({"section": "available entities", "id": iid, "error": type(exc).__name__})
        return {"entities": sorted(rows.values(), key=lambda e: (label(e.get("name")).lower(), e["entity_id"])),
                "instances": [{k: i.get(k) for k in ("integration_id", "name", "device_state", "enabled")} for i in instances],
                "issues": issues}

    def owned_entity(self, driver_id, entity_id):
        e = self.get("/entities/" + quote(entity_id))
        if not isinstance(e, dict) or e.get("entity_id") != entity_id:
            raise ValueError("Entity unavailable")
        ids = {i["integration_id"] for i in self.instances(driver_id)}
        if e.get("integration_id") not in ids:
            raise PermissionError("Entity does not belong to this integration")
        return e


def entity_view(e):
    return safe_value({k: e[k] for k in ("entity_id", "entity_type", "integration_id", "device_class",
                                         "name", "features", "attributes", "area", "icon") if k in e})


def entity_commands(remote, entity_id, connector=connect):
    """Use Core WebSocket's entity-specific command list, never guess from type."""
    host = str(remote["host"])
    if ":" in host and not host.startswith("["):
        host = "[" + host + "]"
    secure = remote.get("scheme") == "https"
    url = f"{'wss' if secure else 'ws'}://{host}:{remote['port']}/ws"
    headers = {}
    if remote.get("api_key"):
        headers["API-KEY"] = remote["api_key"]
    else:
        raw = f"{remote.get('username') or 'web-configurator'}:{remote.get('pin', '')}"
        basic = "Basic " + base64.b64encode(raw.encode()).decode()
        headers["Authorization"] = basic
        headers["Authentication"] = basic
    kwargs = {"additional_headers": headers, "open_timeout": 5, "close_timeout": 1,
              "max_size": 2 * 1024 * 1024, "proxy": None}
    if secure:
        context = ssl.create_default_context()
        if not remote.get("verify_tls"):
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        kwargs["ssl"] = context
    deadline = time.monotonic() + 10
    with connector(url, **kwargs) as ws:
        sent = False
        while time.monotonic() < deadline:
            msg = json.loads(ws.recv(timeout=max(0.01, deadline - time.monotonic())))
            if not isinstance(msg, dict):
                continue
            if msg.get("msg") == "auth_required":
                if not remote.get("api_key"):
                    raise PermissionError("Core WebSocket authentication required")
                ws.send(json.dumps({"kind": "req", "id": 0, "msg": "auth",
                                    "msg_data": {"token": remote["api_key"]}}))
            elif msg.get("msg") == "authentication":
                if msg.get("code") != 200:
                    raise PermissionError("Core WebSocket authentication failed")
                if not sent:
                    ws.send(json.dumps({"kind": "req", "id": 1, "msg": "get_entity_commands",
                                        "msg_data": {"entity_id": entity_id}}))
                    sent = True
            elif msg.get("req_id") == 1:
                if msg.get("code") != 200 or msg.get("msg") != "entity_commands":
                    raise RuntimeError("Core API rejected command discovery")
                data = msg.get("msg_data") or {}
                if data.get("entity_id") not in (None, entity_id):
                    raise ValueError("Unexpected entity command response")
                commands = data.get("commands")
                if not isinstance(commands, list) or not all(isinstance(c, str) for c in commands):
                    raise ValueError("Invalid entity command list")
                return commands
    raise TimeoutError("Core API did not return entity commands")


def command_definitions(core, entity_id, lookup=entity_commands):
    ids = lookup(core.remote, entity_id)
    try:
        definitions = core.get("/cfg/entity/commands")
        by_id = {d["id"]: d for d in definitions if isinstance(d, dict) and "id" in d}
    except Exception:
        by_id = {}
    return [{"id": cid, "name": label(by_id.get(cid, {}).get("name")) or cid,
             "params": safe_value(by_id.get(cid, {}).get("params") or [])} for cid in ids]


def find_references(value, wanted, path=""):
    """Match exact entity IDs in nested command, mapping and UI objects."""
    if isinstance(value, str):
        return [(value, path)] if value in wanted else []
    if isinstance(value, list):
        return [hit for i, item in enumerate(value)
                for hit in find_references(item, wanted, f"{path}[{i}]")]
    if isinstance(value, dict):
        hits = []
        for key, item in value.items():
            field = f"{path}.{key}" if path else str(key)
            if key in wanted:
                hits.append((key, field))
            # Root entity ID identifies the object, not a reference to it.
            if not path and key in ("entity_id", "integration_id"):
                continue
            hits.extend(find_references(item, wanted, field))
        return hits
    return []


def dependency_report(core, driver_id):
    """Scan all exposed references, reporting every unavailable section."""
    issues, references = [], []
    try:
        driver = core.driver(driver_id)
        if driver is None:
            return {"registered": False, "complete": True, "entity_count": 0, "references": [], "issues": []}
        instances = core.instances(driver_id)
        entities = core.configured(instances)
    except Exception as exc:
        return {"registered": None, "complete": False, "entity_count": None,
                "references": [], "issues": [{"section": "registration and configured entities", "error": type(exc).__name__}]}
    wanted = {e["entity_id"] for e in entities}
    if not wanted:
        return {"registered": True, "complete": True, "entity_count": 0, "references": [], "issues": []}

    def scan(section, oid, name, data):
        if not isinstance(data, (dict, list)):
            raise ValueError("Invalid configuration object")
        for entity, path in set(find_references(data, wanted)):
            references.append({"entity_id": entity, "section": section, "object_id": oid,
                               "name": label(name) or oid, "path": path})

    def collection(path, section, params=None):
        try:
            return core.pages(path, params)
        except Exception as exc:
            issues.append({"section": section, "error": type(exc).__name__})
            return []

    def object_details(path, section, oid, name):
        try:
            scan(section, oid, name, core.get(path))
        except Exception as exc:
            issues.append({"section": section, "id": oid, "error": type(exc).__name__})

    for path, section in (("/activities", "Activity"), ("/macros", "Macro")):
        for obj in collection(path, section):
            oid = obj.get("entity_id")
            if not oid:
                issues.append({"section": section, "error": "Missing entity ID"})
                continue
            object_details(path + "/" + quote(oid), section, oid, obj.get("name"))

    # Remote entities have physical button mappings and their own UI pages.
    for kind in ("IR", "BT", "EXTERNAL"):
        for obj in collection("/remotes", f"Remote entity ({kind})", {"kind": kind}):
            oid = obj.get("entity_id")
            if oid:
                object_details("/remotes/" + quote(oid), "Remote entity / button mapping", oid, obj.get("name"))

    try:
        profiles = core.get("/profiles")
        if not isinstance(profiles, list):
            raise ValueError("Invalid profile collection")
    except Exception as exc:
        issues.append({"section": "Profile", "error": type(exc).__name__})
        profiles = []
    for profile in profiles:
        pid = profile.get("profile_id")
        if not pid:
            issues.append({"section": "Profile", "error": "Missing profile ID"})
            continue
        for suffix, section, key in (("pages", "Profile / Home page", "page_id"),
                                     ("groups", "Profile group", "group_id")):
            try:
                rows = core.get("/profiles/" + quote(pid) + "/" + suffix)
                if not isinstance(rows, list):
                    raise ValueError("Invalid profile collection")
                for row in rows:
                    oid = row.get(key)
                    if not oid:
                        raise ValueError("Missing profile item ID")
                    scan(section, oid, f"{label(profile.get('name'))} / {label(row.get('name'))}", row)
            except Exception as exc:
                issues.append({"section": section, "id": pid, "error": type(exc).__name__})

    return {"registered": True, "complete": not issues, "entity_count": len(wanted),
            "references": sorted(references, key=lambda x: (x["section"], x["object_id"], x["entity_id"], x["path"])),
            "issues": issues}


def dependencies(request, remotes, driver_id):
    def one(item):
        rid, remote = item
        return {"remote_id": rid, "name": remote.get("name") or rid,
                **dependency_report(CoreRead(request, remote), driver_id)}
    if not remotes:
        return {"complete": True, "remotes": [], "reference_count": 0}
    with ThreadPoolExecutor(max_workers=min(6, len(remotes))) as pool:
        rows = list(pool.map(one, remotes.items()))
    return {"complete": all(r["complete"] for r in rows), "remotes": rows,
            "reference_count": sum(len(r["references"]) for r in rows)}
