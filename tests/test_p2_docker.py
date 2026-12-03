"""Real Docker P2 acceptance: bridge settings, retained snapshots and encrypted disaster restore."""
import os
import shutil
import socket
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from installer_services.monitoring import History
from installer_services.repository_auth import RepositoryCredentials


@unittest.skipUnless(os.environ.get("UC_INSTALLER_DOCKER_SMOKE") == "1", "requires live Docker fixture image")
class P2DockerTests(unittest.TestCase):
    @contextmanager
    def host(self, root):
        import uc_installer as app
        for path in (root, root/"config", root/"apps", root/"integration-data"):
            path.mkdir(parents=True, exist_ok=True)
        with patch.multiple(app, DATA_DIR=root, CONFIG_DIR=root/"config", APPS_DIR=root/"apps",
                RUNTIME_DATA_DIR=root/"integration-data", STATE_FILE=root/"state.json",
                DEPLOYMENT_DIR=root/"deployment-journal", SETTINGS_FILE=root/"settings.json",
                REMOTES_FILE=root/"remotes.json", ALERTS_FILE=root/"alerts.json",
                HISTORY=History(root/"monitoring.sqlite3"), REPO_CREDENTIALS=RepositoryCredentials(root/"repository-credentials.json"),
                BACKUP_DIR=root/"backups", BACKUP_FREEZE_FILE=root/"backup-freeze.json",
                BACKUP_SCHEDULE_FILE=root/"backup-schedule.json", BACKUP_DESTINATION_FILE=root/"backup-destination.json",
                SNAPSHOT_DIR=root/"snapshots", RESTORE_MANIFEST=root/"restore-manifest.json",
                _settings_cache=None, _alerts_cache=None, _snapshots={}, JOBS={}):
            yield app

    def free_port(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    def test_real_advanced_runtime_and_portable_backup_restore(self):
        import uc_installer as app
        client = app.get_docker()
        iid = "uc-ci-smoke-p2"
        image = "uc-installer-smoke:ci"
        def clean():
            for c in client.containers.list(all=True, filters={"label": f"uc.integration.id={iid}"}):
                c.remove(force=True)
        clean()
        self.addCleanup(clean)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        port, extra = self.free_port(), self.free_port()
        while port == extra:
            extra = self.free_port()
        entry = {"id": iid, "name": "P2 CI Driver", "driver_id": iid,
                 "external_runtime": {"persistent_mounts": [{"name": "runtime", "target": "/runtime-data"}]}}
        password = "test-portable-backup-123"
        with self.host(root/"old") as app:
            app._run_container(entry, iid, 1, image, "image", port, {"TEST_DRIVER_MODE": "good"}, None,
                               app.Job("install", iid), "v1.0")
            original = app._container_for(iid)
            exact_image = original.image.id
            runtime = {"network": "bridge", "cpu": 0.5, "memory_mb": 128, "restart": "on-failure", "restart_retries": 2,
                       "ports": [{"host": extra, "container": 9999, "protocol": "tcp"}],
                       "mounts": [{"name": "extra-data", "target": "/extra", "read_only": True}]}
            job = app.Job("advanced-config", iid)
            app._reconfigure_extended(app.load_state()["integrations"][iid], job, runtime)
            self.assertEqual(job.status, "success", job.lines)
            c = app._container_for(iid)
            c.reload()
            self.assertEqual(c.image.id, exact_image)
            self.assertEqual(c.attrs["HostConfig"]["NetworkMode"], "bridge")
            self.assertEqual(c.attrs["HostConfig"]["NanoCpus"], 500000000)
            self.assertEqual(c.attrs["HostConfig"]["Memory"], 128*1024*1024)
            self.assertEqual(c.attrs["HostConfig"]["RestartPolicy"]["MaximumRetryCount"], 2)
            self.assertEqual(c.attrs["NetworkSettings"]["Ports"]["9999/tcp"][0]["HostPort"], str(extra))
            self.assertTrue(any(m["Destination"] == "/extra" and not m["RW"] for m in c.attrs["Mounts"]))
            self.assertEqual(app.websocket_probe(port)["status"], "ok")
            self.assertEqual(len(app.list_snapshots(app.SNAPSHOT_DIR, iid)), 1)
            (app.CONFIG_DIR / iid / "note.txt").write_text("portable configuration")
            (app.RUNTIME_DATA_DIR / iid / "custom-mounts" / "extra-data" / "note").write_text("persistent extra mount")
            # A stopped instance must stay stopped after applying limits.
            c.stop()
            job = app.Job("advanced-config", iid)
            app._reconfigure_extended(app.load_state()["integrations"][iid], job, {**runtime, "memory_mb": 192})
            self.assertEqual(job.status, "success", job.lines)
            c = app._container_for(iid); c.reload()
            self.assertIn(c.status, ("created", "exited"))
            c.start()
            app._verify_container_started(c, app.Job("verify", iid), port)
            job = app.Job("system-backup", "backup")
            app._backup_job(job, password, False)
            self.assertEqual(job.status, "success", job.lines)
            c.reload()
            self.assertEqual(c.status, "running")
            archives = app.backup_files(app.BACKUP_DIR)
            self.assertEqual(len(archives), 1)
            uploaded = root/"uploaded.ucbackup"
            shutil.copyfile(archives[0], uploaded)
            c.remove(force=True)
        # Recreate from the authenticated archive in an otherwise empty data directory.
        with self.host(root/"new") as app:
            # The shared test daemon also contains no other managed containers.
            job = app.Job("system-restore", "backup")
            app._disaster_restore_job(uploaded, password, job)
            self.assertEqual(job.status, "success", job.lines)
            self.assertEqual(app.load_state()["integrations"][iid]["image_id"], exact_image)
            c = app._container_for(iid); c.reload()
            self.assertEqual(c.status, "running")
            self.assertEqual(c.attrs["HostConfig"]["Memory"], 192*1024*1024)
            self.assertEqual((app.CONFIG_DIR / iid / "note.txt").read_text(), "portable configuration")
            self.assertEqual((app.RUNTIME_DATA_DIR / iid / "custom-mounts" / "extra-data" / "note").read_text(), "persistent extra mount")
            self.assertEqual(app.websocket_probe(port)["status"], "ok")
            self.assertFalse(app.BACKUP_FREEZE_FILE.exists())
            self.assertFalse((app.DATA_DIR / ".disaster-import").exists())
            self.assertFalse(app._deployment_pending(iid))
