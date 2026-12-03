"""Version ordering, release selection, scheduling and cached version lookup."""
from __future__ import annotations

import re
import threading
import time
from datetime import datetime
from typing import Any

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
                                "prerelease": pre})
    return sorted(out, key=lambda x: (_vkey(x["tag"]), x.get("published_at") or ""), reverse=True)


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
    return rec.get("update_policy") or {"mode": "stable" if rec.get("auto_update") else "notify",
                                        "delay_days": 0, "maintenance_window": ""}


def version_selection(rec: dict[str, Any]) -> str:
    """Distinguish a user's selection from the resolved installed release."""
    mode = rec.get("version_selection")
    if mode in ("latest", "pinned", "unknown"):
        return mode
    # Old records do not distinguish explicitly selected tags from Latest.
    return "latest" if rec.get("version") == "latest" else "unknown"


def compute_update(rec: dict[str, Any], versions) -> dict[str, Any]:
    installed = rec.get("version") or "latest"
    policy = update_policy(rec)
    candidates = [v for v in versions if policy.get("mode") == "prerelease" or not v.get("prerelease")]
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
            "update_available": available, "published_at": latest.get("published_at") if latest else None}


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


class VersionService:
    def __init__(self, owner_repo, fetch_registry, registry_error, fetch_versions, ttl=300):
        self.owner_repo = owner_repo
        self.fetch_registry = fetch_registry
        self.registry_error = registry_error
        self.fetch_versions = fetch_versions
        self.ttl = ttl
        self.cache = {}
        self.lock = threading.Lock()

    def invalidate(self):
        with self.lock:
            self.cache.clear()

    def versions(self, repo: str) -> list[dict[str, Any]]:
        owner, name = self.owner_repo(repo)
        if not owner or not name:
            return []
        key = f"{owner}/{name}".lower()
        try:
            data = self.fetch_registry()
            for entry in data.get("integrations", []):
                eo, en = self.owner_repo(entry.get("repository") or "")
                if f"{eo}/{en}".lower() == key:
                    rows = registry_versions(entry)
                    if (rows or data.get("versions_complete") is True) and not self.registry_error():
                        return rows
                    if rows:
                        # Keep registry results as a fallback if GitHub is rate limited.
                        with self.lock:
                            if key not in self.cache:
                                self.cache[key] = {"ts": 0, "items": rows}
                    break
        except Exception:
            pass
        now = time.monotonic()
        with self.lock:
            cached = self.cache.get(key)
            if cached and now - cached["ts"] < self.ttl:
                return cached["items"]
            try:
                items = self.fetch_versions(owner, name)
            except Exception:
                return cached["items"] if cached else []
            self.cache[key] = {"ts": now, "items": items}
            return items
