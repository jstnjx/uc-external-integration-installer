"""Authenticated P2 API and orchestration regression tests."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

os.environ["UC_INSTALLER_DISABLE_BACKGROUND"] = "1"
if "UC_INSTALLER_DATA" not in os.environ:
    _test_data = tempfile.TemporaryDirectory()
    os.environ["UC_INSTALLER_DATA"] = _test_data.name

import uc_installer as app
from installer_services.monitoring import History
from installer_services.repository_auth import RepositoryCredentials


class P2ApiTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        cfg = root / "config" / "a"; cfg.mkdir(parents=True)
        (cfg / "settings.json").write_text("{}")
        self.record = {"id": "a", "instance_id": "a", "integration_id": "a", "driver_id": "a",
                       "port": 8000, "name": "A", "env": {"SECRET": "not-public"},
                       "repository": "https://github.com/owner/repo"}
        p = patch.multiple(app, token_val=Mock(return_value="test-token"),
                           DATA_DIR=root, CONFIG_DIR=root/"config", RUNTIME_DATA_DIR=root/"runtime",
                           APPS_DIR=root/"apps", BACKUP_DIR=root/"backups", SNAPSHOT_DIR=root/"snapshots",
                           BACKUP_FREEZE_FILE=root/"freeze.json", RESTORE_MANIFEST=root/"restore-manifest.json",
                           BACKUP_SCHEDULE_FILE=root/"schedule.json", BACKUP_DESTINATION_FILE=root/"destination.json",
                           HISTORY=History(root/"history.sqlite3"), REPO_CREDENTIALS=RepositoryCredentials(root/"credentials.json"),
                           load_state=Mock(return_value={"integrations": {"a": self.record}}),
                           load_remotes=Mock(return_value={"remotes": {}, "active": None}),
                           _deployment_pending=Mock(return_value=[]), _request_snapshots=Mock(),
                           JOBS={}, docker_available=Mock(return_value=True), _host_port_bound=Mock(return_value=False))
        p.start()
        self.addCleanup(p.stop)
        self.client = TestClient(app.app)
        self.addCleanup(self.client.close)
        self.auth = {"Authorization": "Bearer test-token"}

    def test_routes_require_authentication(self):
        for path in ("/api/metrics/history", "/api/backups", "/api/instances/a/recovery-policy",
                     "/api/instances/a/config-files", "/api/instances/a/advanced-runtime", "/api/repository-credentials"):
            self.assertEqual(self.client.get(path).status_code, 401, path)

    def test_runtime_rejects_conflict_before_creating_job(self):
        self.record["advanced_runtime"] = {}
        app.load_state.return_value["integrations"]["b"] = {"id": "b", "port": 9999}
        response = self.client.put("/api/instances/a/advanced-runtime", headers=self.auth,
                                   json={"settings": {"network": "bridge", "ports": [{"host": 9999, "container": 8080}]}})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(app.JOBS, {})

    def test_combined_container_settings_queue_one_transaction(self):
        with patch.object(app,"resolve_port",return_value=8001), patch.object(app,"_enqueue") as enqueue:
            response = self.client.post("/api/instances/a/config",headers=self.auth,json={
                "port":8001,"env":{"EXAMPLE":"value"},"advanced_runtime":{"network":"bridge","cpu":0.5}})
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(enqueue.call_count,1)
        recipe=enqueue.call_args.args[1]
        self.assertEqual(recipe["port"],8001)
        self.assertEqual(recipe["env"],{"EXAMPLE":"value"})
        self.assertEqual(recipe["runtime"]["network"],"bridge")
        self.assertEqual(recipe["runtime"]["cpu"],0.5)

    def test_combined_update_settings_save_atomically(self):
        with patch.object(app,"save_state") as save:
            response=self.client.put("/api/instances/a/update-controls",headers=self.auth,json={
                "settings":{"channel":"release","skip":["v2"]},"policy":{"mode":"stable"}})
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(save.call_count,1)
        self.assertEqual(self.record["update_policy"]["mode"],"stable")
        self.assertEqual(self.record["update_controls"]["skip"],["v2"])

    def test_config_file_etag_rejected_before_operation(self):
        response = self.client.put("/api/instances/a/config-file", headers=self.auth,
                                   json={"path": "settings.json", "content": "{}", "etag": "stale"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(app.JOBS, {})

    def test_schedule_and_destination_secrets_are_never_returned(self):
        s = self.client.put("/api/backups/schedule", headers=self.auth,
                            json={"enabled": True, "interval_hours": 24, "retain": 3, "passphrase": "test-backup-secret"})
        self.assertEqual(s.status_code, 200, s.text)
        d = self.client.put("/api/backups/destination", headers=self.auth,
                            json={"settings": {"kind": "webdav", "url": "https://backup.example/dav",
                                               "username": "user", "password": "offsite-secret"}})
        self.assertEqual(d.status_code, 200, d.text)
        data = self.client.get("/api/backups", headers=self.auth)
        self.assertEqual(data.status_code, 200, data.text)
        self.assertNotIn("test-backup-secret", data.text)
        self.assertNotIn("offsite-secret", data.text)

    def test_repository_token_not_returned_and_manifest_redacted(self):
        r = self.client.put("/api/repository-credentials", headers=self.auth,
                            json={"repository": "owner/repo", "token": "my-scoped-secret"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.client.get("/api/repository-credentials", headers=self.auth).json(),
                         {"repositories": ["owner/repo"]})
        with patch.object(app, "api_registrations", return_value={"a": []}):
            manifest = self.client.get("/api/deployment-manifest", headers=self.auth)
        self.assertEqual(manifest.status_code, 200)
        self.assertIn("SECRET", manifest.text)
        self.assertNotIn("not-public", manifest.text)

    def test_fresh_restore_does_not_replace_existing_deployment(self):
        result = self.client.post("/api/backups/restore", headers=self.auth,
                                  files={"file": ("backup.ucbackup", b"invalid")},
                                  data={"passphrase": "test-backup-secret"})
        self.assertEqual(result.status_code, 409)
        self.assertEqual(app.JOBS, {})

    def test_backup_viewer_is_read_only_and_authenticates(self):
        import io
        import tarfile
        from installer_services.disaster import encrypt_archive
        from installer_services.backup_viewer import BackupViews

        root = app.DATA_DIR
        source = root / "payload.tar.gz"
        archive = root / "backup.ucbackup"
        with tarfile.open(source, "w:gz") as tar:
            for name, value in [("manifest.json", b'{"format":1}'),
                                ("state.json", b'{"integrations":{}}'),
                                ("config/a/settings.json", b'{"secret":"value"}')]:
                member = tarfile.TarInfo(name)
                member.size = len(value)
                tar.addfile(member, io.BytesIO(value))
            link = tarfile.TarInfo("config/a/link")
            link.type = tarfile.SYMTYPE
            link.linkname = "/etc/passwd"
            tar.addfile(link)
        encrypt_archive(source, archive, "test-backup-secret")
        encrypted = archive.read_bytes()
        views = BackupViews()
        self.addCleanup(lambda: [views.expire(ticket) for ticket in list(views.rows)])
        with patch.object(app, "_backup_views", views):
            def unlock(password, auth):
                return self.client.post("/api/backups/view/open", headers=auth,
                    files={"file": ("backup.ucbackup", encrypted)},
                    data={"passphrase": password})
            self.assertEqual(unlock("test-backup-secret", {}).status_code, 401)
            self.assertEqual(unlock("wrong-password-123", self.auth).status_code, 400)
            self.assertFalse(views.rows)
            result = unlock("test-backup-secret", self.auth)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.headers["cache-control"], "no-store")
            ticket = result.json()["ticket"]
            auth = self.auth | {"X-Backup-View": ticket}
            self.assertNotIn("secret", result.text)
            self.assertEqual(self.client.post("/api/backups/view/list", headers=self.auth,
                                             json={}).status_code, 410)
            listing = self.client.post("/api/backups/view/list", headers=auth,
                                       json={"folder": "config/a"}).json()
            self.assertEqual({row["name"] for row in listing["entries"]}, {"settings.json", "link"})
            preview = self.client.post("/api/backups/view/preview", headers=auth,
                                       json={"path": "config/a/settings.json"})
            self.assertEqual(preview.json()["content"], '{"secret":"value"}')
            self.assertEqual(self.client.post("/api/backups/view/download", headers=auth,
                             json={"path": "config/a/settings.json"}).content, b'{"secret":"value"}')
            for path in ("config/a/link", "../../etc/passwd"):
                self.assertEqual(self.client.post("/api/backups/view/preview", headers=auth,
                                                 json={"path": path}).status_code, 404)
            self.assertEqual(self.client.post("/api/backups/view/close", headers=auth).status_code, 200)
            self.assertFalse(views.rows)
            self.assertEqual(self.client.post("/api/backups/view/list", headers=auth,
                                             json={}).status_code, 410)
            self.assertEqual((app.CONFIG_DIR / "a" / "settings.json").read_text(), "{}")
            self.assertEqual(app.JOBS, {})

    def test_backup_freeze_blocks_mutating_operations(self):
        app.BACKUP_FREEZE_FILE.write_text("[]")
        r = self.client.put("/api/backups/schedule", headers=self.auth,
                            json={"enabled": False})
        self.assertEqual(r.status_code, 409)
