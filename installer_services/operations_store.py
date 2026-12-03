"""Private SQLite operation/deployment history and recoverable queued recipes."""
from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from cryptography.fernet import Fernet


class OperationsStore:
    def __init__(self, root):
        self.root = Path(root)
        self.path = self.root / "operations.sqlite3"

    @contextmanager
    def connect(self):
        self.root.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        os.close(fd)
        os.chmod(self.path, 0o600)
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS operations (
                id TEXT PRIMARY KEY, created REAL NOT NULL, updated REAL NOT NULL,
                status TEXT NOT NULL, data TEXT NOT NULL, recipe BLOB, queued INTEGER NOT NULL DEFAULT 0)""")
            db.execute("""CREATE TABLE IF NOT EXISTS deployments (
                id TEXT PRIMARY KEY, instance_id TEXT NOT NULL, created REAL NOT NULL,
                snapshot TEXT NOT NULL, data TEXT NOT NULL)""")
            db.execute("CREATE INDEX IF NOT EXISTS deployments_instance ON deployments(instance_id, created)")
            db.execute("CREATE TABLE IF NOT EXISTS batches (id TEXT PRIMARY KEY, updated REAL, data TEXT NOT NULL)")
            with db:
                yield db
        finally:
            db.close()

    def cipher(self):
        from .vault import cipher
        return cipher(self.root / "operation-queue.key")

    def save_job(self, data, recipe=None):
        with self.connect() as db:
            if recipe is not None:
                encrypted = self.cipher().encrypt(json.dumps(recipe).encode())
                db.execute("""INSERT INTO operations VALUES (?,?,?,?,?,?,1)
                    ON CONFLICT(id) DO UPDATE SET data=excluded.data,updated=excluded.updated,
                    status=excluded.status,recipe=excluded.recipe,queued=1""",
                    (data["id"],data["created"],data["updated"],data["status"],json.dumps(data),encrypted))
            else:
                db.execute("""INSERT INTO operations VALUES (?,?,?,?,?,NULL,0)
                    ON CONFLICT(id) DO UPDATE SET data=excluded.data,updated=excluded.updated,
                    status=excluded.status,recipe=CASE WHEN excluded.status='running' THEN operations.recipe ELSE NULL END,
                    queued=CASE WHEN excluded.status='running' THEN operations.queued ELSE 0 END""",
                    (data["id"],data["created"],data["updated"],data["status"],json.dumps(data)))
            db.execute("""DELETE FROM operations WHERE status!='running' AND id NOT IN
                (SELECT id FROM operations WHERE status!='running' ORDER BY updated DESC LIMIT 1000)""")

    def claim(self, identity):
        with self.connect() as db:
            row = db.execute("SELECT recipe FROM operations WHERE id=? AND queued=1 AND status='running'", (identity,)).fetchone()
            if row is None:
                return None
            recipe = json.loads(self.cipher().decrypt(row["recipe"]))
            updated = db.execute("UPDATE operations SET queued=0,recipe=NULL WHERE id=? AND queued=1", (identity,))
            return recipe if updated.rowcount else None

    def jobs(self):
        with self.connect() as db:
            return [json.loads(row[0]) for row in db.execute("SELECT data FROM operations ORDER BY created")]

    def get_job(self, identity):
        with self.connect() as db:
            row = db.execute("SELECT data FROM operations WHERE id=?", (identity,)).fetchone()
            return json.loads(row[0]) if row else None

    def recover(self):
        """Only unstarted recipes may replay; ambiguous active work is interrupted."""
        with self.connect() as db:
            rows = db.execute("SELECT * FROM operations WHERE status='running' ORDER BY created").fetchall()
            queued = []
            for row in rows:
                data = json.loads(row["data"])
                if row["queued"] and row["recipe"]:
                    queued.append(data)
                else:
                    data.update(status="error", phase="Interrupted", updated=time.time())
                    data["lines"] = (data.get("lines", []) + ["Installer restarted; inspect deployment recovery before retrying."])[-500:]
                    db.execute("UPDATE operations SET status='error',updated=?,data=?,recipe=NULL,queued=0 WHERE id=?",
                               (data["updated"],json.dumps(data),data["id"]))
            return queued

    def archive(self, iid, snapshot, record):
        data = {"version": record.get("version"), "image_id": record.get("image_id"),
                "image": record.get("image"), "source_commit": record.get("source_commit"),
                "source": record.get("source"), "port": record.get("port")}
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO deployments VALUES (?,?,?,?,?)",
                       (snapshot, iid, time.time(), snapshot, json.dumps(data)))

    def deployments(self, iid=None):
        with self.connect() as db:
            rows = db.execute("SELECT * FROM deployments WHERE instance_id=? ORDER BY created DESC", (iid,)) if iid else db.execute("SELECT * FROM deployments ORDER BY created DESC")
            return [{"id":r["id"],"instance_id":r["instance_id"],"created_at":r["created"],
                     "snapshot":r["snapshot"],**json.loads(r["data"])} for r in rows]

    def remove_deployments(self, iid):
        with self.connect() as db:
            db.execute("DELETE FROM deployments WHERE instance_id=?", (iid,))

    def save_batch(self, data):
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO batches VALUES (?,?,?)", (data["id"], time.time(), json.dumps(data)))

    def batches(self):
        with self.connect() as db:
            return [json.loads(row[0]) for row in db.execute("SELECT data FROM batches ORDER BY updated")]
