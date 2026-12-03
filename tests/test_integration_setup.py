"""Native setup regression coverage without a running Remote or Docker."""
import ast
import json
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
from fastapi import HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

SOURCE = Path(__file__).resolve().parents[1] / "uc_installer.py"
tree = ast.parse(SOURCE.read_text())
names = {"IntegrationSetupStartBody", "IntegrationSetupInputBody",
         "_integration_setup_target", "_integration_setup_request",
         "_integration_setup_metadata", "_integration_setup_response",
         "api_integration_setup_metadata", "api_integration_setup_start",
         "api_integration_setup_status", "api_integration_setup_input",
         "api_integration_setup_keepalive", "api_integration_setup_abort"}
nodes = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in names]
for node in nodes:
    node.decorator_list = []
ns = {"HTTPException": HTTPException, "JSONResponse": JSONResponse, "BaseModel": BaseModel,
      "httpx": httpx, "urllib": urllib}
exec(compile(ast.Module(body=nodes, type_ignores=[]), str(SOURCE), "exec"), ns)


class NativeSetupTests(unittest.TestCase):
    def setUp(self):
        self.remote = {"id": "r1", "host": "remote", "advertise_ip": "192.0.2.1"}
        self.record = {"id": "installed", "driver_id": "vidaa", "port": 9090}
        self.driver = {"driver_id": "vidaa", "driver_type": "EXTERNAL",
                       "driver_url": "ws://192.0.2.1:9090", "instance_count": 1,
                       "setup_data_schema": {"title": {"en": "Setup"}, "settings": []}}
        self.request = Mock()
        self.snapshots = Mock()
        p = patch.dict(ns, {
            "_get_remote_or_404": Mock(return_value=self.remote),
            "load_state": Mock(return_value={"integrations": {"installed": self.record}}),
            "remote_request": self.request,
            "entry_from_record": Mock(return_value={}),
            "build_driver_payload": Mock(return_value={"driver_url": self.driver["driver_url"]}),
            "_driver_is_ours": Mock(return_value=True),
            "_request_snapshots": self.snapshots,
        })
        p.start()
        self.addCleanup(p.stop)

    def test_metadata_and_missing_session(self):
        self.request.side_effect = [httpx.Response(200, json=self.driver), httpx.Response(404)]
        response = ns["api_integration_setup_metadata"]("r1", "installed")
        result = json.loads(response.body)
        self.assertEqual(result["schema"], self.driver["setup_data_schema"])
        self.assertIsNone(result["session"])
        self.assertEqual(response.headers["cache-control"], "no-store")

    def test_start_reconfiguration_uses_installed_driver(self):
        self.request.side_effect = [httpx.Response(200, json=self.driver),
                                    httpx.Response(201, json={"state": "SETUP", "id": "vidaa"})]
        body = ns["IntegrationSetupStartBody"](setup_data={"ip": "192.0.2.2"}, reconfigure=True)
        ns["api_integration_setup_start"]("r1", "installed", body)
        self.request.assert_called_with(self.remote, "POST", "/intg/setup",
            json_body={"driver_id": "vidaa", "setup_data": {"ip": "192.0.2.2"},
                       "reconfigure": True, "language": "en"}, timeout=25.0)

    def test_input_and_completion(self):
        self.request.side_effect = [httpx.Response(200, json=self.driver),
                                    httpx.Response(200, json={"state": "OK", "id": "vidaa"})]
        body = ns["IntegrationSetupInputBody"](input_values={"pin": "0123"})
        ns["api_integration_setup_input"]("r1", "installed", body)
        self.request.assert_called_with(self.remote, "PUT", "/intg/setup/vidaa",
                                        json_body={"input_values": {"pin": "0123"}}, timeout=25.0)
        self.snapshots.assert_called_once_with("remotes", "overview")

    def test_rejects_multiple_actions(self):
        body = ns["IntegrationSetupInputBody"](input_values={}, confirm=True)
        with self.assertRaises(HTTPException) as ctx:
            ns["api_integration_setup_input"]("r1", "installed", body)
        self.assertEqual(ctx.exception.status_code, 400)
        self.request.assert_not_called()

    def test_missing_registration_blocks_setup(self):
        self.request.return_value = httpx.Response(404)
        with self.assertRaises(HTTPException) as ctx:
            ns["api_integration_setup_start"]("r1", "installed", ns["IntegrationSetupStartBody"]())
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(self.request.call_count, 1)

    def test_remote_authentication_does_not_trigger_installer_login(self):
        self.request.return_value = httpx.Response(401)
        with self.assertRaises(HTTPException) as ctx:
            ns["api_integration_setup_status"]("r1", "installed")
        self.assertEqual(ctx.exception.status_code, 502)

    def test_keepalive_uses_native_endpoint(self):
        self.request.return_value = httpx.Response(200, json={"state": "WAIT_USER_ACTION"})
        ns["api_integration_setup_keepalive"]("r1", "installed")
        self.request.assert_called_with(self.remote, "PUT", "/intg/setup/vidaa/keepalive",
                                        json_body=None, timeout=25.0)

    def test_abort_targets_only_selected_driver(self):
        self.request.side_effect = [httpx.Response(200, json=self.driver), httpx.Response(204)]
        ns["api_integration_setup_abort"]("r1", "installed")
        self.request.assert_called_with(self.remote, "DELETE", "/intg/setup/vidaa",
                                        json_body=None, timeout=25.0)


if __name__ == "__main__":
    unittest.main()
