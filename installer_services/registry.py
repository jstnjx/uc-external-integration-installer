"""Registry fetching and caching, independent of HTTP routes."""
from __future__ import annotations

import json
import threading
import time
import urllib.parse
from typing import Any
import httpx
from fastapi import HTTPException


class RegistryService:
    def __init__(self, cache_path, url, settings, ttl=300):
        self.cache_path = cache_path
        self.url = url
        self.settings = settings
        self.ttl = ttl
        self.cache = None
        self.source = ""
        self.error = None
        self.fetched = 0.0
        self.lock = threading.Lock()

    def invalidate(self):
        with self.lock:
            self.fetched = 0.0

    def fetch(self, force: bool = False) -> dict[str, Any]:
        with self.lock:
            url = self.url()
            now = time.monotonic()
            if self.cache is not None and self.source == url and not force and now - self.fetched < self.ttl:
                return self.cache
            headers = {"Accept": "application/json", "Cache-Control": "no-cache"}
            key = self.settings().get("registry_api_key")
            parsed = urllib.parse.urlparse(url)
            if key and parsed.scheme == "https" and parsed.hostname == "unfolded.tools":
                headers["X-API-Key"] = key
            try:
                resp = httpx.get(url, headers=headers, timeout=20.0, follow_redirects=False)
                resp.raise_for_status()
                data = resp.json()
                if not isinstance(data, dict) or not isinstance(data.get("integrations"), list):
                    raise ValueError("Invalid integration registry response")
                tmp = self.cache_path.with_suffix(".tmp")
                tmp.write_text(json.dumps(data))
                tmp.replace(self.cache_path)
                self.cache, self.source = data, url
                self.error = None
            except Exception as exc:
                self.error = type(exc).__name__
                if force:
                    raise HTTPException(502, "Registry refresh failed; retained last known registry") from exc
                if self.cache is None and self.cache_path.exists():
                    self.cache = json.loads(self.cache_path.read_text())
                    self.source = url
                if self.cache is None or self.source != url:
                    raise
                # Retry a failed refresh in one minute, not once per request.
                self.fetched = now - self.ttl + 60
                return self.cache
            self.fetched = now
            return self.cache
