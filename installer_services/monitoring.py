"""Bounded historical metrics and persistent, opt-in recovery policy state."""
from __future__ import annotations

import json
import math
import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path


DEFAULT_POLICY = {"enabled": False, "container": "restart", "protocol": "restart",
                  "remote": "reconnect", "failure_threshold": 3, "max_attempts": 3,
                  "base_delay": 60, "max_delay": 1800, "window_seconds": 3600}


def normalize_policy(value):
    policy = {**DEFAULT_POLICY, **(value or {})}
    for key, allowed in (("container", {"off", "restart"}), ("protocol", {"off", "restart"}),
                         ("remote", {"off", "reconnect", "restart"})):
        if policy[key] not in allowed:
            raise ValueError(f"Invalid {key} recovery action")
    for key, low, high in (("failure_threshold", 2, 20), ("max_attempts", 1, 10),
                           ("base_delay", 30, 3600), ("max_delay", 60, 86400),
                           ("window_seconds", 300, 604800)):
        val = policy[key]
        if isinstance(val, bool) or not isinstance(val, int) or not low <= val <= high:
            raise ValueError(f"{key} must be between {low} and {high}")
    if policy["base_delay"] > policy["max_delay"]:
        raise ValueError("Maximum delay must be at least the initial delay")
    return {"enabled": bool(policy["enabled"]), **{k: policy[k] for k in DEFAULT_POLICY if k != "enabled"}}


def finite(value):
    if isinstance(value, (int, float)) and math.isfinite(value):
        return max(0, value)
    return None


def uptime(started_at, now):
    if not started_at:
        return None
    try:
        # Docker can return 9 fractional digits; datetime handles them on supported Python.
        parsed = datetime.fromisoformat(str(started_at).replace("Z", "+00:00"))
        return max(0, now - parsed.timestamp())
    except (ValueError, OverflowError, OSError):
        return None


class History:
    def __init__(self, path, retention_days=30, sample_seconds=60):
        self.path = Path(path)
        self.retention_days = retention_days
        self.sample_seconds = sample_seconds

    @contextmanager
    def connect(self):
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        os.chmod(self.path, 0o600)
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS metrics(
                instance_id TEXT NOT NULL, ts INTEGER NOT NULL,
                cpu_pct REAL, mem_used INTEGER, net_rx INTEGER, net_tx INTEGER,
                uptime REAL, restarts INTEGER, status TEXT, health TEXT,
                PRIMARY KEY(instance_id, ts))""")
            db.execute("CREATE INDEX IF NOT EXISTS metrics_time ON metrics(ts)")
            db.execute("""CREATE TABLE IF NOT EXISTS recovery(
                instance_id TEXT PRIMARY KEY, policy TEXT NOT NULL,
                suspended INTEGER NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0,
                reason TEXT, next_attempt REAL NOT NULL DEFAULT 0,
                attempts TEXT NOT NULL DEFAULT '[]', latched INTEGER NOT NULL DEFAULT 0,
                last_action TEXT, last_result TEXT)""")
            with db:
                yield db
        finally:
            db.close()

    def sample(self, records, stats, now=None):
        now = time.time() if now is None else now
        ts = int(now // self.sample_seconds * self.sample_seconds)
        values = []
        for iid, rec in records.items():
            row = stats.get(iid)
            if not isinstance(row, dict) or row.get("record_updated_at") != rec.get("updated_at"):
                continue
            status = str(row.get("status") or "unknown")[:40]
            values.append((iid, ts, finite(row.get("cpu_pct")), finite(row.get("mem_used")),
                           finite(row.get("net_rx")), finite(row.get("net_tx")),
                           uptime(row.get("started_at"), now) if status == "running" else None,
                           finite(row.get("restart_count")), status, str(row.get("health") or "unknown")[:40]))
        with self.connect() as db:
            db.executemany("INSERT OR IGNORE INTO metrics VALUES (?,?,?,?,?,?,?,?,?,?)", values)
            db.execute("DELETE FROM metrics WHERE ts < ?", (ts - self.retention_days * 86400,))

    def query(self, ids, hours=24, now=None):
        now = time.time() if now is None else now
        hours = max(1, min(self.retention_days * 24, int(hours)))
        # Bound chart payload to about 720 samples per instance.
        bucket = max(self.sample_seconds, int(math.ceil(hours * 3600 / 720 / self.sample_seconds)) * self.sample_seconds)
        output = {}
        with self.connect() as db:
            for iid in ids:
                rows = db.execute("""SELECT CAST(ts / ? AS INTEGER) * ? AS ts,
                    AVG(cpu_pct) cpu_pct, AVG(mem_used) mem_used,
                    MAX(net_rx) net_rx, MAX(net_tx) net_tx, MAX(uptime) uptime,
                    MAX(restarts) restarts, COUNT(*) samples,
                    SUM(CASE WHEN status != 'running' OR health IN ('unhealthy','unreachable')
                         THEN 1 ELSE 0 END) unhealthy_samples
                    FROM metrics WHERE instance_id=? AND ts>=? AND ts<=?
                    GROUP BY CAST(ts / ? AS INTEGER) ORDER BY ts""",
                    (bucket, bucket, iid, now-hours*3600, now, bucket)).fetchall()
                # State/health from most recent actual sample, not inferred from averages.
                output[iid] = []
                for row in rows:
                    data = dict(row)
                    last = db.execute("""SELECT status,health FROM metrics WHERE instance_id=?
                                         AND ts>=? AND ts<? ORDER BY ts DESC LIMIT 1""",
                                      (iid, row["ts"], row["ts"]+bucket)).fetchone()
                    if last:
                        data.update(dict(last))
                    output[iid].append(data)
        return {"hours": hours, "bucket_seconds": bucket, "retention_days": self.retention_days, "series": output}

    def _row(self, db, iid):
        db.execute("INSERT OR IGNORE INTO recovery(instance_id,policy) VALUES (?,?)",
                   (iid, json.dumps(DEFAULT_POLICY)))
        row = dict(db.execute("SELECT * FROM recovery WHERE instance_id=?", (iid,)).fetchone())
        row["policy"] = normalize_policy(json.loads(row["policy"]))
        row["attempts"] = json.loads(row["attempts"])
        row["suspended"] = bool(row["suspended"])
        row["latched"] = bool(row["latched"])
        return row

    def recovery(self, iid):
        with self.connect() as db:
            return self._row(db, iid)

    def set_policy(self, iid, policy, reset=False):
        policy = normalize_policy(policy)
        with self.connect() as db:
            row = self._row(db, iid)
            db.execute("UPDATE recovery SET policy=? WHERE instance_id=?", (json.dumps(policy), iid))
            if reset or not row["policy"]["enabled"]:
                db.execute("""UPDATE recovery SET failures=0,reason=NULL,next_attempt=0,
                              attempts='[]',latched=0,last_result=NULL WHERE instance_id=?""", (iid,))
            return self._row(db, iid)

    def suspend(self, iid, suspended):
        with self.connect() as db:
            self._row(db, iid)
            db.execute("UPDATE recovery SET suspended=?,failures=0,reason=NULL WHERE instance_id=?",
                       (int(suspended), iid))

    def observe(self, iid, reason, now=None):
        """Reserve an attempt atomically before action; never reset crash budget on a transient success."""
        now = time.time() if now is None else now
        with self.connect() as db:
            row = self._row(db, iid)
            p = row["policy"]
            if not p["enabled"] or row["suspended"] or row["latched"]:
                return None
            if reason not in ("container", "protocol", "remote") or p.get(reason) == "off":
                db.execute("UPDATE recovery SET failures=0,reason=NULL WHERE instance_id=?", (iid,))
                return None
            failures = row["failures"] + 1 if row["reason"] == reason else 1
            db.execute("UPDATE recovery SET failures=?,reason=? WHERE instance_id=?", (failures, reason, iid))
            if failures < p["failure_threshold"] or now < row["next_attempt"]:
                return None
            attempts = [t for t in row["attempts"] if t > now-p["window_seconds"]]
            if len(attempts) >= p["max_attempts"]:
                db.execute("UPDATE recovery SET latched=1,last_result=? WHERE instance_id=?",
                           ("Retry limit reached; manual reset required", iid))
                return None
            delay = min(p["max_delay"], p["base_delay"] * (2 ** len(attempts)))
            attempts.append(now)
            db.execute("""UPDATE recovery SET attempts=?,next_attempt=?,failures=0,last_action=?,
                          last_result=? WHERE instance_id=?""",
                       (json.dumps(attempts), now+delay, p[reason], "Attempt reserved", iid))
            return p[reason]

    def outcome(self, iid, message):
        with self.connect() as db:
            db.execute("UPDATE recovery SET last_result=? WHERE instance_id=?", (str(message)[:300], iid))

    def forget(self, iid):
        with self.connect() as db:
            db.execute("DELETE FROM recovery WHERE instance_id=?", (iid,))

    def export_policies(self, ids):
        return {iid: self.recovery(iid)["policy"] for iid in ids}
