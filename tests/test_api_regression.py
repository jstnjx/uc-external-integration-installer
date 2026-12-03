"""Exercise actual FastAPI routes and authentication without Docker or external services."""
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

os.environ["UC_INSTALLER_DISABLE_BACKGROUND"] = "1"
if "UC_INSTALLER_DATA" not in os.environ:
    _test_data = tempfile.TemporaryDirectory()
    os.environ["UC_INSTALLER_DATA"] = _test_data.name

import uc_installer as app_module


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app_module.app)
        self.addCleanup(self.client.close)

    def test_openapi_exposes_setup_connectivity_and_recovery(self):
        paths = self.client.get("/openapi.json").json()["paths"]
        self.assertIn("/api/remotes/{rid}/instances/{instance_id}/setup", paths)
        self.assertIn("/api/instances/{instance_id}/connectivity", paths)
        self.assertIn("/api/instances/{instance_id}/deployment-recovery", paths)
        self.assertIn("/api/deployments/recovery", paths)

    def test_diagnostics_requires_installer_authentication(self):
        with patch.object(app_module, "token_val", return_value="installer-token"):
            response = self.client.get("/api/instances/example/connectivity")
            self.assertEqual(response.status_code, 401)

    def test_diagnostics_route_reports_live_layers(self):
        record = {"id": "example", "driver_id": "example", "port": 8000}
        container = Mock(status="running", attrs={"RestartCount": 2})
        service = Mock()
        service.inspect.return_value = [{"remote_id": "r", "registration": {"status": "ok"},
                                         "connection": {"status": "ok"}}]
        with patch.multiple(app_module, token_val=Mock(return_value="installer-token"),
                            load_state=Mock(return_value={"integrations": {"example": record}}),
                            _deployment_pending=Mock(return_value=[]),
                            _container_for=Mock(return_value=container),
                            tcp_probe=Mock(return_value={"status": "ok"}),
                            websocket_probe=Mock(return_value={"status": "ok"}),
                            _connectivity_service=Mock(return_value=service)):
            response = self.client.get("/api/instances/example/connectivity",
                                       headers={"Authorization": "Bearer installer-token"})
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["container"]["restart_count"], 2)
        self.assertEqual(data["tcp"]["status"], "ok")
        self.assertEqual(data["websocket"]["status"], "ok")
        self.assertEqual(data["remotes"][0]["connection"]["status"], "ok")
        self.assertEqual(response.headers["cache-control"], "no-store")

    def test_busy_instance_does_not_start_live_probe(self):
        job = Mock(integration_id="example", status="running")
        with patch.multiple(app_module, token_val=Mock(return_value=""),
                            load_state=Mock(return_value={"integrations": {"example": {"id": "example"}}}),
                            _deployment_pending=Mock(return_value=[]),
                            JOBS={"job": job},
                            _container_for=Mock()) as _:
            response = self.client.get("/api/instances/example/connectivity")
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.json()["busy"])
            app_module._container_for.assert_not_called()

    def test_unknown_instance_returns_404(self):
        with patch.multiple(app_module, token_val=Mock(return_value=""),
                            load_state=Mock(return_value={"integrations": {}}),
                            _deployment_pending=Mock(return_value=[])):
            self.assertEqual(self.client.get("/api/instances/missing/connectivity").status_code, 404)
