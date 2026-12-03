"""Repository-scoped HTTPS credentials, never embedded in clone URLs."""
from __future__ import annotations

import json
import os
import re
import shlex
import sys
import urllib.parse
from pathlib import Path



def repo_key(url):
    p = urllib.parse.urlsplit(url)
    parts = p.path.strip("/").split("/")
    if p.scheme != "https" or p.hostname != "github.com" or p.username or p.password or len(parts) != 2:
        return None
    if not all(re.fullmatch(r"[A-Za-z0-9_.-]+", part) and part not in (".", "..") for part in parts):
        return None
    return (parts[0] + "/" + parts[1].removesuffix(".git")).lower()


class RepositoryCredentials:
    def __init__(self, path):
        self.path = Path(path)

    def load(self):
        if not self.path.exists():
            return {}
        return json.loads(self.path.read_text())

    def save(self, repo, token):
        from .deployment import atomic_json
        data = self.load()
        if token:
            if len(token) > 4096 or any(ord(c) < 33 for c in token):
                raise ValueError("Invalid GitHub token")
            data[repo] = token
        else:
            data.pop(repo, None)
        atomic_json(self.path, data)

    def for_repo(self, url):
        key = repo_key(url)
        return self.load().get(key) if key else None

    def git_environment(self, url):
        token = self.for_repo(url)
        if not token:
            return None
        env = os.environ.copy()
        env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_COUNT": "4",
                    "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": "",
                    "GIT_CONFIG_KEY_1": "credential.useHttpPath", "GIT_CONFIG_VALUE_1": "true",
                    "GIT_CONFIG_KEY_2": "credential.helper",
                    "GIT_CONFIG_VALUE_2": "!" + shlex.quote(sys.executable) + " " + shlex.quote(str(Path(__file__).resolve())),
                    "GIT_CONFIG_KEY_3": "http.followRedirects", "GIT_CONFIG_VALUE_3": "false",
                    "UC_GIT_AUTH_REPO": repo_key(url), "UC_GIT_AUTH_TOKEN": token})
        return env


def helper():
    # git appends "get", "store", or "erase"; only answer the exact HTTPS repo.
    if len(sys.argv) < 2 or sys.argv[1] != "get":
        return
    fields = dict(line.rstrip("\n").split("=", 1) for line in sys.stdin if "=" in line)
    if fields.get("protocol") != "https" or fields.get("host") != "github.com":
        return
    path = fields.get("path", "").strip("/").removesuffix(".git").lower()
    if path == os.environ.get("UC_GIT_AUTH_REPO") and os.environ.get("UC_GIT_AUTH_TOKEN"):
        print("username=x-access-token")
        print("password=" + os.environ["UC_GIT_AUTH_TOKEN"])


if __name__ == "__main__":
    helper()
