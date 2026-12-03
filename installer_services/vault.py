"""Host-local authenticated encryption and expiring bearer sessions."""
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import threading
import time
from pathlib import Path
from cryptography.fernet import Fernet
from .deployment import atomic_json

class VaultError(RuntimeError):
    pass

_lock = threading.RLock()

def cipher(path):
    path = Path(path)
    with _lock:
        if not path.exists():
            fd, tmp = tempfile.mkstemp(prefix=".key-", dir=path.parent)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(Fernet.generate_key())
                    stream.flush()
                    os.fsync(stream.fileno())
                try:
                    os.link(tmp, path)
                except FileExistsError:
                    pass
            finally:
                os.unlink(tmp)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            return Fernet(stream.read())

def write(path, data):
    with _lock:
        key = cipher(path.parent / "credentials.key")
        atomic_json(path, {"_encrypted_v1": key.encrypt(json.dumps(data).encode()).decode()})

def read(path):
    with _lock:
        try:
            data = json.loads(path.read_text())
            if not isinstance(data, dict):
                raise ValueError("Invalid metadata")
            if "_encrypted_v1" in data:
                keyfile = path.parent / "credentials.key"
                if not keyfile.exists():
                    raise ValueError("Credential key missing")
                return json.loads(cipher(keyfile).decrypt(data["_encrypted_v1"].encode()))
            write(path, data)
            return data
        except FileNotFoundError:
            raise
        except Exception as exc:
            raise VaultError(f"Unable to read protected metadata: {path.name}") from exc

class Sessions:
    def __init__(self, ttl=43200):
        self.ttl = ttl
        self.lock = threading.Lock()
        self.rows = {}

    @staticmethod
    def digest(value):
        return hashlib.sha256(value.encode()).digest()

    def valid(self, supplied, master):
        if not master:
            return True
        if not supplied:
            return False
        if hmac.compare_digest(supplied.encode(), master.encode()):
            return True
        with self.lock:
            row = self.rows.get(self.digest(supplied))
            return bool(row and row[0] > time.time() and hmac.compare_digest(row[1], self.digest(master)))

    def issue(self, master):
        if not master:
            return {"token": "", "expires_at": 0}
        token = secrets.token_urlsafe(32)
        now = time.time()
        expiry = now + self.ttl
        with self.lock:
            self.rows = {k:v for k,v in self.rows.items() if v[0] > now and v[1] == self.digest(master)}
            if len(self.rows) >= 256:
                self.rows.pop(next(iter(self.rows)))
            self.rows[self.digest(token)] = (expiry, self.digest(master))
        return {"token": token, "expires_at": expiry}

    def revoke(self, token):
        if token:
            with self.lock:
                self.rows.pop(self.digest(token), None)
