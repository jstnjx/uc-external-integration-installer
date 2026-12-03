"""Regression coverage for registration preflight without a live Remote or Docker."""
import ast
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

from fastapi import HTTPException

import os
import tempfile
os.environ["UC_INSTALLER_DISABLE_BACKGROUND"] = "1"
if "UC_INSTALLER_DATA" not in os.environ:
    _test_data = tempfile.TemporaryDirectory()
    os.environ["UC_INSTALLER_DATA"] = _test_data.name
import uc_installer
ns = vars(uc_installer)


class RegistrationPreflightTests(unittest.TestCase):
    def setUp(self):
        self.remote = {"id": "r1", "host": "remote", "pin": "1234", "advertise_ip": "192.0.2.1"}
        self.record = {"integration_id": "vidaa", "status": "running", "port": 9090}
        self.drivers = Mock(return_value=[])
        self.payload = {"driver_id": "vidaa", "driver_url": "ws://192.0.2.1:9090"}
        mocks = {"load_remotes": Mock(return_value={"remotes": {"r1": self.remote}}),
                 "load_state": Mock(return_value={"integrations": {"instance": self.record}}),
                 "resolve_integration_entry": Mock(return_value={"id": "vidaa"}),
                 "build_driver_payload": Mock(return_value=self.payload),
                 "remote_all_drivers": self.drivers,
                 "_tcp_reachable": Mock(return_value=True)}
        p = patch.dict(ns, mocks)
        p.start()
        self.addCleanup(p.stop)

    def test_known_remote_preserves_server_side_credentials(self):
        self.assertEqual(ns["_get_remote_or_404"]("r1"), self.remote)

    def test_unknown_remote_returns_404(self):
        with self.assertRaises(HTTPException) as ctx:
            ns["api_registration_preflight"]("missing", "instance")
        self.assertEqual(ctx.exception.status_code, 404)

    def test_unknown_instance_returns_404(self):
        with self.assertRaises(HTTPException) as ctx:
            ns["api_registration_preflight"]("r1", "missing")
        self.assertEqual(ctx.exception.status_code, 404)

    def test_preflight_succeeds_for_running_instance(self):
        result = ns["api_registration_preflight"]("r1", "instance")
        self.assertTrue(result["ok"])
        self.assertTrue(result["reachable"])
        self.assertEqual(result["driver_id"], "vidaa")
        self.assertEqual(result["issues"], [])
        self.drivers.assert_called_once_with(self.remote, strict=True)

    def test_remote_failure_blocks_registration(self):
        self.drivers.side_effect = RuntimeError("Remote returned 401")
        result = ns["api_registration_preflight"]("r1", "instance")
        self.assertFalse(result["ok"])
        self.assertFalse(result["reachable"])
        self.assertIn("remote_unreachable", [i["code"] for i in result["issues"]])


if __name__ == "__main__":
    unittest.main()
