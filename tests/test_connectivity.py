"""Protocol tests use actual loopback WebSockets; Remote Core API responses are mocked."""
import json
import threading
import unittest
from unittest.mock import Mock

import httpx
from websockets.sync.server import serve

from installer_services.connectivity import RemoteConnectivity, tcp_probe, websocket_probe
from installer_services.remote import _driver_is_ours


class ProtocolTests(unittest.TestCase):
    def run_probe(self, handler):
        with serve(handler, "127.0.0.1", 0) as server:
            port = server.socket.getsockname()[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                self.assertEqual(tcp_probe(port)["status"], "ok")
                return websocket_probe(port, "/ws", timeout=2)
            finally:
                server.shutdown()
                thread.join(3)

    def test_real_websocket_authentication_and_version(self):
        def handler(ws):
            ws.send(json.dumps({"kind": "resp", "req_id": 0, "msg": "authentication", "code": 200}))
            request = json.loads(ws.recv(timeout=2))
            self.assertEqual(request, {"kind": "req", "id": 1, "msg": "get_driver_version"})
            ws.send(json.dumps({"kind": "resp", "req_id": 1, "msg": "driver_version", "code": 200,
                                "msg_data": {"version": {"api": "0.20.0", "driver": "1.2.3"}}}))
        result = self.run_probe(handler)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["driver_version"], "1.2.3")
        self.assertTrue(result["protocol"])

    def test_authentication_required_is_not_success(self):
        def handler(ws):
            ws.send(json.dumps({"kind": "event", "msg": "auth_required", "msg_data": {}}))
        result = self.run_probe(handler)
        self.assertEqual(result["status"], "auth_required")
        self.assertTrue(result["protocol"])

    def test_unrelated_websocket_is_not_healthy_integration(self):
        def handler(ws):
            ws.send(json.dumps({"hello": "world"}))
        result = self.run_probe(handler)
        self.assertEqual(result["status"], "error")
        self.assertTrue(result["upgraded"])

    def test_failed_version_response_is_not_success(self):
        def handler(ws):
            ws.send(json.dumps({"kind": "resp", "req_id": 0, "msg": "authentication", "code": 200}))
            ws.recv(timeout=2)
            ws.send(json.dumps({"kind": "resp", "req_id": 1, "msg": "result", "code": 500}))
        self.assertEqual(self.run_probe(handler)["status"], "error")


class RemoteTests(unittest.TestCase):
    def setUp(self):
        self.remote = {"id": "r", "name": "Living Room", "pin": "secret", "host": "remote"}
        self.remotes = {"r": self.remote}
        self.previous = {"driver_id": "driver", "port": 8000, "version": "v1"}
        self.current = {"driver_id": "driver", "port": 8001, "version": "v2"}
        self.driver = {"driver_id": "driver", "driver_type": "EXTERNAL",
                       "driver_url": "ws://host:8000", "driver_state": "ACTIVE", "version": "1"}
        self.request = Mock(side_effect=self.respond)
        self.service = RemoteConnectivity(self.request, lambda r, rec: f"ws://host:{rec['port']}",
                                          _driver_is_ours, lambda: self.remotes)
        self.job = Mock()

    def response(self, status, body=None):
        args = {"request": httpx.Request("GET", "http://remote/api")}
        if body is not None:
            args["json"] = body
        return httpx.Response(status, **args)

    def respond(self, remote, method, path, json_body=None, timeout=None):
        if path.startswith("/intg/setup/"):
            return self.response(404)
        if method == "PATCH":
            self.driver["driver_url"] = json_body["driver_url"]
            self.driver["version"] = "2" if self.driver["driver_url"].endswith("8001") else "1"
            return self.response(200, self.driver)
        return self.response(200, self.driver)

    def test_live_registration_and_connection_are_distinct(self):
        self.driver["driver_state"] = "IDLE"
        row = self.service.inspect(self.previous)[0]
        self.assertEqual(row["registration"]["status"], "ok")
        self.assertEqual(row["connection"]["status"], "idle")
        self.assertNotIn("secret", json.dumps(row))

    def test_missing_driver_is_unregistered(self):
        self.request.side_effect = None
        self.request.return_value = self.response(404)
        row = self.service.inspect(self.previous)[0]
        self.assertEqual(row["registration"]["status"], "not_registered")

    def test_remote_unreachable_is_unknown_not_unregistered(self):
        self.request.side_effect = httpx.ConnectError("unreachable")
        row = self.service.inspect(self.previous)[0]
        self.assertEqual(row["registration"]["status"], "unknown")
        self.assertEqual(row["connection"]["status"], "unknown")

    def test_transaction_patches_and_reverts_url_without_removing_driver(self):
        baseline = self.service.capture(self.previous, self.current, self.job)
        self.assertEqual(len(baseline), 1)
        self.assertEqual(self.service.verify(baseline, self.job, expected_version="2", timeout=2), 1)
        self.assertEqual(self.driver["driver_url"], "ws://host:8001")
        self.assertEqual(self.service.verify(baseline, self.job, rollback=True, timeout=2), 1)
        self.assertEqual(self.driver["driver_url"], "ws://host:8000")
        self.assertFalse(any(c.args[1] == "DELETE" for c in self.request.call_args_list))

    def test_previous_active_remote_must_reconnect(self):
        baseline = self.service.capture(self.previous, self.previous, self.job)
        self.driver["driver_state"] = "ERROR"
        with self.assertRaisesRegex(RuntimeError, "did not reconnect"):
            self.service.verify(baseline, self.job, timeout=0)

    def test_conflicting_registration_is_not_modified(self):
        self.driver["driver_url"] = "ws://other:8000"
        self.assertEqual(self.service.capture(self.previous, self.current, self.job), [])
        self.assertEqual(self.service.inspect(self.previous)[0]["registration"]["status"], "error")
        self.assertFalse(any(c.args[1] == "PATCH" for c in self.request.call_args_list))

    def test_active_setup_blocks_replacement(self):
        def respond(remote, method, path, json_body=None, timeout=None):
            if path.startswith("/intg/setup/"):
                return self.response(200, {"state": "WAIT_USER_ACTION"})
            return self.response(200, self.driver)
        self.request.side_effect = respond
        with self.assertRaisesRegex(RuntimeError, "setup is currently running"):
            self.service.capture(self.previous, self.current, self.job)

    def test_independent_remote_url_change_blocks_rollback(self):
        baseline = self.service.capture(self.previous, self.current, self.job)
        self.driver["driver_url"] = "ws://other:9000"
        with self.assertRaisesRegex(RuntimeError, "changed independently"):
            self.service.verify(baseline, self.job, rollback=True, timeout=0)

    def test_known_offline_registration_defers_update(self):
        self.request.side_effect = httpx.ConnectError("unreachable")
        with self.assertRaisesRegex(RuntimeError, "update deferred"):
            self.service.capture(self.previous, self.current, self.job, known_remote_ids={"r"})

    def test_unknown_offline_remote_is_not_claimed_verified(self):
        self.request.side_effect = httpx.ConnectError("unreachable")
        self.assertEqual(self.service.capture(self.previous, self.current, self.job), [])
        self.job.log.assert_called()

    def test_idle_registration_must_not_regress_to_error(self):
        self.driver["driver_state"] = "IDLE"
        baseline = self.service.capture(self.previous, self.previous, self.job)
        self.driver["driver_state"] = "ERROR"
        with self.assertRaisesRegex(RuntimeError, "regressed"):
            self.service.verify(baseline, self.job, timeout=0)

    def test_changed_remote_endpoint_is_not_modified(self):
        baseline = self.service.capture(self.previous, self.current, self.job)
        self.remote["host"] = "different-remote"
        with self.assertRaisesRegex(RuntimeError, "endpoint changed"):
            self.service.verify(baseline, self.job, timeout=0)
