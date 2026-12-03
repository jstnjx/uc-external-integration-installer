"""Opt-in real Docker and UC WebSocket deployment smoke test for GitHub Actions."""
import os
import socket
import unittest
from unittest.mock import patch


@unittest.skipUnless(os.environ.get("UC_INSTALLER_DOCKER_SMOKE") == "1", "requires live Docker fixture image")
class DockerSmokeTests(unittest.TestCase):
    def test_failed_real_container_update_restores_files_and_original_container(self):
        import uc_installer as app

        iid = "uc-ci-smoke"
        image = "uc-installer-smoke:ci"
        self.assertTrue(app.docker_available())
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        entry = {
            "id": iid, "name": "CI Smoke Driver", "driver_id": iid,
            "external_runtime": {"persistent_mounts": [{"name": "runtime", "target": "/runtime-data"}]},
        }
        cfg = app.CONFIG_DIR / iid
        runtime = app.RUNTIME_DATA_DIR / iid / "runtime"
        client = app.get_docker()

        def cleanup():
            for container in client.containers.list(all=True, filters={"label": f"uc.integration.id={iid}"}):
                container.remove(force=True)
        self.addCleanup(cleanup)
        cleanup()

        with patch.object(app, "load_remotes", return_value={"remotes": {}, "active": None}), \
                patch.object(app, "record_event"), patch.object(app, "_request_snapshots"):
            app._run_container(entry, iid, 1, image, "image", port,
                               {"TEST_DRIVER_MODE": "good"}, None, app.Job("install", iid), "v1.0.0")
            original = app._container_for(iid)
            self.assertIsNotNone(original)
            old_id = original.id
            self.assertEqual((cfg / "settings.json").read_text(), "original configuration")
            self.assertEqual((runtime / "database").read_text(), "original runtime data")
            self.assertEqual(app.websocket_probe(port)["status"], "ok")

            # The replacement starts and listens successfully, then deliberately
            # fails the Integration API protocol probe after migrating its files.
            with self.assertRaisesRegex(RuntimeError, "Integration API readiness failed"):
                app._run_container(entry, iid, 1, image, "image", port,
                                   {"TEST_DRIVER_MODE": "bad"}, None,
                                   app.Job("rebuild", iid), "v2.0.0")
            restored = app._container_for(iid)
            restored.reload()
            self.assertEqual(restored.id, old_id)
            self.assertEqual(restored.status, "running")
            self.assertEqual((cfg / "settings.json").read_text(), "original configuration")
            self.assertEqual((runtime / "database").read_text(), "original runtime data")
            self.assertFalse((cfg / "candidate-only").exists())
            self.assertEqual(app.load_state()["integrations"][iid]["version"], "v1.0.0")
            self.assertEqual(app.websocket_probe(port)["status"], "ok")
            self.assertFalse(app._deployment_pending(iid))
