"""Registration matrix, safe HTTP UI discovery and GitHub release information."""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import urllib.parse
from pathlib import Path

import httpx


def registration_etag(driver):
    data = [driver.get("driver_id"), driver.get("driver_type"), driver.get("driver_url")]
    return hashlib.sha256(json.dumps(data, separators=(",", ":")).encode()).hexdigest()


def public_driver_url(url):
    if not url:
        return None
    try:
        parsed = urllib.parse.urlsplit(str(url))
        host = parsed.hostname
        if not host:
            return "(invalid endpoint)"
        if ":" in host:
            host = "[" + host + "]"
        port = ":" + str(parsed.port) if parsed.port else ""
        return urllib.parse.urlunsplit((parsed.scheme, host + port, parsed.path, "", ""))
    except ValueError:
        return "(invalid endpoint)"


def matrix(records, remotes, snapshot, identity, expected_url):
    result = []
    for iid, rec in sorted(records.items(), key=lambda row: str(row[1].get("label") or row[0]).lower()):
        cells = []
        for rid, remote in remotes.items():
            cached = snapshot.get(rid, {})
            valid = cached.get("identity") == identity(remote)
            reachable = valid and cached.get("reachable") is True
            expected = expected_url(rec, cached.get("advertise")) if valid else None
            driver = next((d for d in cached.get("drivers", [])
                           if isinstance(d, dict) and d.get("driver_id") == rec.get("driver_id")), None) if valid else None
            cell = {"remote_id": rid, "reachable": bool(reachable), "stale": not reachable,
                    "registered": bool(driver) if reachable or driver else None,
                    "status": "unknown", "driver_state": None, "version": None, "expected_url": expected}
            if driver:
                actual = driver.get("driver_url")
                external = str(driver.get("driver_type") or "").upper() == "EXTERNAL"
                cell.update({"driver_state": driver.get("driver_state"), "version": driver.get("version"),
                             "driver_url": public_driver_url(actual), "registration_etag": registration_etag(driver), "external": external,
                             "url_mismatch": bool(expected and actual != expected),
                             "version_mismatch": bool(driver.get("version") and rec.get("version") not in (None, "", "latest")
                                                      and str(driver["version"]).lstrip("v") != str(rec["version"]).lstrip("v")),
                             "instance_count": driver.get("instance_count")})
                state = str(driver.get("driver_state") or "UNKNOWN").upper()
                if not external or cell["url_mismatch"]:
                    cell["status"] = "conflict"
                elif state == "ACTIVE":
                    cell["status"] = "connected"
                elif state == "NOT_CONFIGURED" or driver.get("instance_count") == 0:
                    cell["status"] = "setup_required"
                else:
                    cell["status"] = {"IDLE": "idle", "CONNECTING": "connecting",
                                      "RECONNECTING": "connecting", "ERROR": "error"}.get(state, "unknown")
                if not reachable or not expected:
                    cell["status"] = "unknown"
            elif reachable:
                cell["status"] = "unregistered"
                cell["registered"] = False
            cells.append(cell)
        result.append({"instance_id": iid, "name": rec.get("label") or rec.get("name") or iid,
                       "driver_id": rec.get("driver_id"), "cells": cells})
    return {"remotes": [{"id": rid, "name": remote.get("name") or rid} for rid, remote in remotes.items()],
            "integrations": result}


def validate_web_ui(url, port, path, scheme, embed):
    if scheme not in ("http", "https"):
        raise ValueError("Web UI scheme must be HTTP or HTTPS")
    url = (url or "").strip()
    if url:
        u = urllib.parse.urlsplit(url)
        if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or any(ord(c) < 32 for c in url):
            raise ValueError("Enter an HTTP(S) URL without embedded credentials")
        _ = u.port
        if "\\" in url:
            raise ValueError("Invalid URL")
    if port is not None and not 1 <= int(port) <= 65535:
        raise ValueError("Invalid Web UI port")
    path = (path or "/").strip()
    if not path.startswith("/") or path.startswith("//") or "\\" in path or any(ord(c) < 32 for c in path):
        raise ValueError("Web UI path must be a local absolute path")
    if len(url) > 2048 or len(path) > 1024:
        raise ValueError("Web UI address too long")
    return {"url": url, "port": port, "path": path, "scheme": scheme, "embed": bool(embed)}


def owned_tcp_ports(container, proc=Path("/proc")):
    """Only detect listening sockets owned by this container's processes.

    Host-network /proc/net/tcp alone includes unrelated host services.
    """
    top = container.top(ps_args="-eo pid")
    titles = top.get("Titles", [])
    pid_index = next(i for i, value in enumerate(titles) if str(value).upper() == "PID")
    pids = {int(row[pid_index]) for row in top.get("Processes", [])}
    inodes = set()
    for pid in pids:
        try:
            for fd in (proc / str(pid) / "fd").iterdir():
                try:
                    match = re.fullmatch(r"socket:\[(\d+)\]", os.readlink(fd))
                    if match:
                        inodes.add(match[1])
                except OSError:
                    continue
        except OSError:
            continue
    ports = set()
    for pid in pids:
        for family in ("tcp", "tcp6"):
            try:
                lines = (proc / str(pid) / "net" / family).read_text().splitlines()[1:]
            except OSError:
                continue
            for line in lines:
                fields = line.split()
                if len(fields) > 9 and fields[3] == "0A" and fields[9] in inodes:
                    try:
                        ports.add(int(fields[1].rsplit(":", 1)[1], 16))
                    except ValueError:
                        continue
        break
    return ports


def discover_web_ui(container, integration_port):
    container.reload()
    if container.status != "running":
        return {"candidates": [], "warning": "Container is not running"}
    try:
        ports = owned_tcp_ports(container)
    except Exception:
        return {"candidates": [], "warning": "Container socket ownership could not be determined; enter a port manually"}
    primary = int(integration_port or 0)
    attrs = container.attrs or {}
    network = (attrs.get("HostConfig") or {}).get("NetworkMode", "host")
    if network == "host":
        probe_ports = ports - {primary}
    else:
        # Only published TCP ports with a verified listener in this container.
        # Never probe a different host service sharing the container port number.
        probe_ports = set()
        for key, bindings in ((attrs.get("NetworkSettings") or {}).get("Ports") or {}).items():
            internal, protocol = key.split("/", 1)
            if protocol != "tcp" or int(internal) not in ports or int(internal) == primary:
                continue
            for binding in bindings or []:
                host_port = int(binding.get("HostPort") or 0)
                if host_port and host_port != primary and binding.get("HostIp") in ("", "0.0.0.0", "127.0.0.1"):
                    probe_ports.add(host_port)
    candidates = []
    # Only verified container-owned or published ports; no redirects, proxy,
    # credentials or response body downloads.
    with httpx.Client(timeout=1.5, follow_redirects=False, trust_env=False, verify=False) as client:
        for port in sorted(probe_ports)[:16]:
            for scheme in ("http", "https"):
                try:
                    response = client.head(f"{scheme}://127.0.0.1:{port}/")
                    if response.status_code == 405:
                        with client.stream("GET", f"{scheme}://127.0.0.1:{port}/") as response:
                            status = response.status_code
                    else:
                        status = response.status_code
                    if 200 <= status < 400 or status in (401, 403, 405):
                        candidates.append({"scheme": scheme, "port": port, "path": "/",
                                           "status": status, "requires_auth": status in (401, 403)})
                        break
                except httpx.HTTPError:
                    continue
    return {"candidates": candidates, "warning": "Detected HTTP endpoints are candidates, not verified management interfaces." if candidates else "No additional HTTP interface detected; enter a port or URL manually."}


class ReleaseNotes:
    def __init__(self, github_get, owner_repo, ttl=1800):
        self.github_get = github_get
        self.owner_repo = owner_repo
        self.ttl = ttl
        self.cache = {}
        self.lock = threading.Lock()

    def get(self, repository, tag, installed=None):
        owner, repo = self.owner_repo(repository)
        if not owner or not repo or not all(re.fullmatch(r"[A-Za-z0-9_.-]+", x) for x in (owner, repo)):
            return {"available": False, "reason": "No supported GitHub repository"}
        key = (owner.lower(), repo.lower(), tag)
        with self.lock:
            cached = self.cache.get(key)
            if cached and time.monotonic() - cached[0] < self.ttl:
                data = dict(cached[1])
            else:
                root = f"https://github.com/{owner}/{repo}"
                try:
                    release = self.github_get(f"https://api.github.com/repos/{owner}/{repo}/releases/tags/{urllib.parse.quote(tag, safe='')}")
                    if not isinstance(release, dict) or release.get("tag_name") != tag or release.get("draft"):
                        raise ValueError("Invalid release metadata")
                    body = str(release.get("body") or "")
                    data = {"available": True, "tag": tag, "name": str(release.get("name") or tag),
                            "body": body[:100000], "truncated": len(body) > 100000,
                            "published_at": release.get("published_at"), "prerelease": bool(release.get("prerelease")),
                            "release_url": root + "/releases/tag/" + urllib.parse.quote(tag, safe=""),
                            "breaking_changes": [line.strip()[:500] for line in body.splitlines()
                                                 if re.search(r"\bbreaking changes?\b|\bincompatible\b|\bmigration required\b", line, re.I)][:20]}
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code != 404:
                        return {"available": False, "reason": f"GitHub returned HTTP {exc.response.status_code}"}
                    data = {"available": False, "reason": "No GitHub release notes for this tag",
                            "release_url": root + "/tree/" + urllib.parse.quote(tag, safe="")}
                except Exception:
                    return {"available": False, "reason": "Release notes could not be retrieved"}
                if len(self.cache) >= 256:
                    self.cache.pop(next(iter(self.cache)), None)
                self.cache[key] = (time.monotonic(), data)
        if installed and installed != "latest":
            data["compare_url"] = f"https://github.com/{owner}/{repo}/compare/{urllib.parse.quote(installed, safe='')}...{urllib.parse.quote(tag, safe='')}"
        return data
