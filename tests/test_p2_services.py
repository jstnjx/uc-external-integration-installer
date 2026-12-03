"""P2 regression tests: real persistence, encryption, safe restore, runtime validation."""
import hashlib
import io
import json
import os
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from cryptography.exceptions import InvalidTag

from installer_services.advanced import normalize_runtime, docker_options, read_config, write_config, config_files
from installer_services.backup import backup_archive, restore_instance_backup
from installer_services.backup_destinations import destination_settings, public_destination, copy_backup
from installer_services.deployment import atomic_json
from installer_services.disaster import (create_backup, decrypt_archive, extract_portable, import_fresh,
    recover_import, resume_frozen, schedule_settings, public_schedule, schedule_due, prune_backups, backup_files)
from installer_services.monitoring import History, DEFAULT_POLICY
from installer_services.repository_auth import RepositoryCredentials
from installer_services.snapshots import retain_snapshot, list_snapshots


class TempTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)


class MonitoringTests(TempTest):
    def test_persistent_history_and_missing_network_counters(self):
        path = self.root / "metrics.sqlite3"
        history = History(path, retention_days=1)
        records = {"a": {"updated_at": "one"}, "b": {"updated_at": "two"}}
        stats = {"a": {"record_updated_at": "one", "status": "running", "cpu_pct": 12,
                       "mem_used": 512, "net_rx": 0, "net_tx": None, "restart_count": 1,
                       "health": "healthy", "started_at": "1970-01-01T00:00:00Z"},
                 "b": {"record_updated_at": "old", "cpu_pct": 99}}
        history.sample(records, stats, now=3600)
        history.sample(records, stats, now=3605)
        fresh = History(path, retention_days=1)
        result = fresh.query(["a", "b"], 1, now=3605)
        self.assertEqual(len(result["series"]["a"]), 1)
        self.assertEqual(result["series"]["a"][0]["samples"], 1)
        self.assertEqual(result["series"]["a"][0]["mem_used"], 512)
        self.assertEqual(result["series"]["a"][0]["net_rx"], 0)
        self.assertIsNone(result["series"]["a"][0]["net_tx"])
        self.assertEqual(result["series"]["b"], [])
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        fresh.sample(records, stats, now=90000)
        with fresh.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM metrics").fetchone()[0], 1)

    def test_crash_loop_budget_persists_and_manual_stop_suspends(self):
        path = self.root / "metrics.sqlite3"
        history = History(path)
        p = {**DEFAULT_POLICY, "enabled": True, "failure_threshold": 2, "max_attempts": 2,
             "base_delay": 30, "max_delay": 120, "window_seconds": 600}
        history.set_policy("a", p)
        self.assertIsNone(history.observe("a", "protocol", now=1000))
        self.assertEqual(history.observe("a", "protocol", now=1001), "restart")
        self.assertEqual(history.recovery("a")["next_attempt"], 1031)
        self.assertIsNone(history.observe("a", "protocol", now=1002))
        self.assertIsNone(history.observe("a", "protocol", now=1020))
        self.assertEqual(history.observe("a", "protocol", now=1031), "restart")
        # A transient success does not erase the retry budget.
        history.observe("a", None, now=1040)
        fresh = History(path)
        self.assertEqual(fresh.recovery("a")["next_attempt"], 1091)
        fresh.observe("a", "protocol", now=1091)
        self.assertIsNone(fresh.observe("a", "protocol", now=1092))
        self.assertTrue(fresh.recovery("a")["latched"])
        fresh.set_policy("a", p, reset=True)
        fresh.suspend("a", True)
        for t in range(1200, 1300, 10):
            self.assertIsNone(fresh.observe("a", "container", now=t))
        self.assertEqual(fresh.recovery("a")["attempts"], [])
        fresh.suspend("a", False)
        self.assertIsNone(fresh.observe("a", "remote", now=1400))
        self.assertEqual(fresh.observe("a", "remote", now=1401), "reconnect")

    def test_default_policy_never_recovers_without_opt_in(self):
        h = History(self.root / "history.sqlite3")
        for t in range(1000, 2000, 60):
            self.assertIsNone(h.observe("a", "container", now=t))


class RuntimeTests(TempTest):
    def test_bridge_mapping_limits_mounts_and_devices(self):
        settings = normalize_runtime({"network": "bridge", "cpu": 0.5, "memory_mb": 128,
                                      "restart": "on-failure", "restart_retries": 2,
                                      "ports": [{"host": 9999, "container": 8080, "protocol": "tcp"}],
                                      "mounts": [{"name": "media", "target": "/media", "read_only": True}],
                                      "devices": [{"host": "/dev/ttyUSB0", "target": "/dev/ttyUSB1", "permissions": "rw"}]}, 8000)
        opts = docker_options(settings, 8000)
        self.assertEqual(opts["ports"], {"8000/tcp": 8000, "8080/tcp": 9999})
        self.assertEqual(opts["nano_cpus"], 500000000)
        self.assertEqual(opts["mem_limit"], 128*1024*1024)
        self.assertEqual(opts["restart_policy"], {"Name": "on-failure", "MaximumRetryCount": 2})
        self.assertEqual(opts["devices"], ["/dev/ttyUSB0:/dev/ttyUSB1:rw"])

    def test_invalid_runtime_options_rejected(self):
        invalid = [
            {"network": "host", "ports": [{"host": 9000, "container": 9000}]},
            {"network": "bridge", "ports": [{"host": 8000, "container": 9000}]},
            {"mounts": [{"name": "escape", "target": "/config/sub"}]},
            {"mounts": [{"name": "escape", "target": "/proc/x"}]},
            {"mounts": [{"name": "..", "target": "/data"}]},
            {"devices": [{"host": "/etc/passwd"}]},
            {"devices": [{"host": "/dev/mem"}]},
            {"memory_mb": -1},
            {"cpu": True},
        ]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalize_runtime(value, 8000)
        with self.assertRaises(ValueError):
            normalize_runtime({"mounts": [{"name": "data", "target": "/runtime/sub"}]}, 8000, ["/runtime"])

    def test_config_editor_validates_syntax_and_etags(self):
        root = self.root / "config"
        root.mkdir()
        file = root / "settings.json"
        file.write_text('{"old": true}')
        file.chmod(0o640)
        old = read_config(root, "settings.json")
        with self.assertRaises(ValueError):
            write_config(root, "settings.json", "{bad", old["etag"])
        with self.assertRaises(ValueError):
            write_config(root, "settings.json", "{}", "stale")
        result = write_config(root, "settings.json", '{"new":true}', old["etag"])
        self.assertEqual(result, hashlib.sha256(b'{"new":true}').hexdigest())
        self.assertEqual(file.stat().st_mode & 0o777, 0o640)
        self.assertEqual(file.read_text(), '{"new":true}')
        self.assertEqual(config_files(root)["files"][0]["path"], "settings.json")

    def test_config_editor_rejects_symlink_components_and_traversal(self):
        root = self.root / "config"
        root.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "secret").write_text("never read")
        (root / "link").symlink_to(outside, target_is_directory=True)
        for name in ("../outside/secret", "link/secret"):
            with self.assertRaises((ValueError, OSError)):
                read_config(root, name)
        self.assertFalse(config_files(root)["files"])


class FakeContainer:
    def __init__(self, image):
        self.id = "original-id"
        self.status = "running"
        self.image = image
        self.attrs = {"Config": {"Labels": {"uc.installer": "managed"}}}
    def reload(self):
        pass
    def stop(self, timeout=15):
        self.status = "exited"
    def start(self):
        self.status = "running"
    def pause(self):
        self.status = "paused"
    def unpause(self):
        self.status = "running"


class BackupTests(TempTest):
    def setUp(self):
        super().setUp()
        self.password = "a-long-backup-passphrase"
        self.image_id = "sha256:" + "a"*64
        self.image = Mock(id=self.image_id)
        self.image.save.return_value = iter([b"immutable image content"])
        self.container = FakeContainer(self.image)
        self.client = Mock()
        self.client.images.get.return_value = self.image
        self.cfg = self.root / "config"
        self.cfg.mkdir()
        (self.cfg / "a").mkdir()
        (self.cfg / "a" / "secret.txt").write_text("sensitive settings")
        self.record = {"id": "a", "instance_id": "a", "integration_id": "a", "port": 8000,
                       "image_id": self.image_id, "image": "fixture:1", "env": {"TOKEN": "secret"}}
        self.freeze = self.root / "freeze.json"
        self.backups = self.root / "backups"
        self.job = Mock()

    def lookup(self, identity):
        return self.container if identity in ("a", "original-id") else None

    def make_backup(self):
        filename = create_backup(self.backups, self.freeze, {"a": self.record},
                                 {"settings.json": {"token": "private"}},
                                 {"config": self.cfg}, self.client, self.lookup, self.password, self.job)
        return self.backups / filename

    def test_authenticated_backup_round_trip_and_resume(self):
        backup = self.make_backup()
        self.assertEqual(self.container.status, "running")
        self.assertFalse(self.freeze.exists())
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(b"sensitive settings", backup.read_bytes())
        payload = self.root / "payload.tar.gz"
        decrypt_archive(backup, payload, self.password)
        stage = self.root / "stage"
        stage.mkdir()
        manifest, state = extract_portable(payload, stage)
        self.assertEqual(manifest["instances"]["a"]["state"], "running")
        self.assertEqual(state["integrations"]["a"]["image_id"], self.image_id)
        self.assertEqual((stage / "config/a/secret.txt").read_text(), "sensitive settings")
        self.assertEqual((stage / "images" / ("a"*64 + ".tar")).read_bytes(), b"immutable image content")

    def test_wrong_password_and_tamper_leave_no_plaintext(self):
        backup = self.make_backup()
        payload = self.root / "payload.tar.gz"
        with self.assertRaises(InvalidTag):
            decrypt_archive(backup, payload, "wrong-password-123")
        self.assertFalse(payload.exists())
        data = bytearray(backup.read_bytes()); data[-20] ^= 1
        backup.write_bytes(data)
        with self.assertRaises(InvalidTag):
            decrypt_archive(backup, payload, self.password)
        self.assertFalse(payload.exists())

    def test_interrupted_freeze_restores_paused_original(self):
        self.container.status = "exited"
        atomic_json(self.freeze, [{"container_id": self.container.id, "state": "paused"}])
        resume_frozen(self.freeze, self.lookup)
        self.assertEqual(self.container.status, "paused")
        self.assertFalse(self.freeze.exists())

    def test_capture_failure_resumes_container(self):
        (self.cfg / "escape").symlink_to("/etc")
        with self.assertRaises(ValueError):
            self.make_backup()
        self.assertEqual(self.container.status, "running")
        self.assertFalse(self.freeze.exists())
        self.assertFalse(backup_files(self.backups))

    def test_extraction_rejects_escape_and_special_files(self):
        for name in ("../escape", "config/../../escape", "unexpected/file"):
            archive = self.root / "bad.tar.gz"
            with tarfile.open(archive, "w:gz") as tar:
                info = tarfile.TarInfo(name); info.size = 3
                tar.addfile(info, io.BytesIO(b"bad"))
            stage = self.root / "stage"
            stage.mkdir(exist_ok=True)
            with self.assertRaises(ValueError):
                extract_portable(archive, stage)

    def test_local_import_recovery_on_interruption(self):
        target = self.root / "target"
        target.mkdir()
        (target / "settings.json").write_text("old")
        journal = target / ".disaster-import"
        (journal / "old").mkdir(parents=True)
        (target / "settings.json").rename(journal / "old/settings.json")
        (target / "settings.json").write_text("new")
        (target / "state.json").write_text("new")
        atomic_json(journal / "journal.json", {"phase": "importing", "original": {"settings.json": True, "state.json": False}})
        recover_import(target)
        self.assertEqual((target / "settings.json").read_text(), "old")
        self.assertFalse((target / "state.json").exists())
        self.assertFalse(journal.exists())

    def test_import_commits_metadata_and_clears_journal(self):
        target = self.root / "target"; target.mkdir()
        stage = self.root / "stage"; stage.mkdir()
        (target / "settings.json").write_text("old")
        (stage / "settings.json").write_text("new")
        (stage / "state.json").write_text('{"integrations":{}}')
        import_fresh(target, stage, {"settings.json"}, {"instances":{}})
        self.assertEqual((target / "settings.json").read_text(), "new")
        self.assertTrue((target / "restore-manifest.json").exists())
        self.assertFalse((target / ".disaster-import").exists())

    def test_schedule_and_destination_secret_redaction(self):
        s = schedule_settings({"enabled": True, "interval_hours": 1, "retain": 2, "passphrase": self.password})
        self.assertNotIn("passphrase", public_schedule(s))
        self.assertTrue(schedule_due(s, now=100000))
        self.assertFalse(schedule_due({**s, "last_success": 99999}, now=100000))
        s2 = schedule_settings({"enabled": True, "interval_hours": 2, "retain": 3}, s)
        self.assertEqual(s2["passphrase"], self.password)
        d = destination_settings({"kind": "webdav", "url": "https://backup.example/dav", "username": "u", "password": "secret"})
        self.assertNotIn("password", public_destination(d))
        self.assertTrue(public_destination(d)["password_set"])
        with self.assertRaises(ValueError):
            destination_settings({"kind": "webdav", "url": "http://backup.example/dav"})
        with self.assertRaises(ValueError):
            destination_settings({"kind": "sftp", "host": "backup", "username": "u", "password": "p", "directory": "/data", "fingerprint": "bad"})

    def test_copy_and_retention_only_touch_managed_encrypted_files(self):
        backup = self.make_backup()
        destination = self.root / "offsite"; destination.mkdir()
        copy_backup(backup, destination_settings({"kind": "local", "directory": str(destination)}))
        self.assertEqual((destination / backup.name).read_bytes(), backup.read_bytes())
        (self.backups / "keep.txt").write_text("unrelated")
        prune_backups(self.backups, 0)
        self.assertTrue((self.backups / "keep.txt").exists())
        self.assertTrue((destination / backup.name).exists())

    def test_snapshot_retains_old_files_and_selectively_restores(self):
        journal = Mock()
        journal.directory = self.root / "journal"
        (journal.directory / "config").mkdir(parents=True)
        (journal.directory / "config" / "settings").write_text("old")
        (journal.directory / "integration-data").mkdir()
        (journal.directory / "integration-data" / "runtime").write_text("old-runtime")
        snapshots = self.root / "snapshots"
        file = retain_snapshot(snapshots, "a", journal, self.record)
        self.assertEqual(list_snapshots(snapshots, "a"), [file])
        dest = self.root / "dest"; dest.mkdir()
        (dest / "new").write_text("remove me")
        runtime = self.root / "runtime"; runtime.mkdir()
        (runtime / "keep").write_text("unchanged")
        with file.open("rb") as stream:
            restore_instance_backup(stream, {"config": dest}, replace=True)
        self.assertEqual((dest / "settings").read_text(), "old")
        self.assertFalse((dest / "new").exists())
        self.assertEqual((runtime / "keep").read_text(), "unchanged")


class RepositoryTests(TempTest):
    def test_scoped_helper_does_not_send_credentials_to_other_repo(self):
        creds = RepositoryCredentials(self.root / "credentials.json")
        creds.save("owner/repo", "test-token")
        self.assertEqual(creds.for_repo("https://github.com/owner/repo.git"), "test-token")
        self.assertIsNone(creds.for_repo("https://github.com/owner/other"))
        self.assertIsNone(creds.for_repo("https://example.com/owner/repo"))
        self.assertEqual(creds.path.stat().st_mode & 0o777, 0o600)
        env = creds.git_environment("https://github.com/owner/repo")
        # Invoke Git's actual credential machinery with the configured helper.
        ok = subprocess.run(["git", "credential", "fill"], input="protocol=https\nhost=github.com\npath=owner/repo.git\n\n",
                            text=True, capture_output=True, env=env)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("password=test-token", ok.stdout)
        denied = subprocess.run(["git", "credential", "fill"], input="protocol=https\nhost=github.com\npath=owner/other.git\n\n",
                                text=True, capture_output=True, env=env)
        self.assertNotIn("test-token", denied.stdout)
