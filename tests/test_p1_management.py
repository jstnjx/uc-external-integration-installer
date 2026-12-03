"""P1 service and API regression coverage."""
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
from fastapi.testclient import TestClient
from websockets.sync.server import serve

from installer_services.batch import Batch
from installer_services.entities import CoreRead, dependencies, entity_commands
from installer_services.management import ReleaseNotes, matrix, owned_tcp_ports, registration_etag, validate_web_ui, discover_web_ui

os.environ["UC_INSTALLER_DISABLE_BACKGROUND"] = "1"
if "UC_INSTALLER_DATA" not in os.environ:
    _test_data = tempfile.TemporaryDirectory()
    os.environ["UC_INSTALLER_DATA"] = _test_data.name

import uc_installer as app


class CoreFixtures:
    def __init__(self):
        self.remote = {"id": "r1", "name": "Living Room", "host": "remote", "port": 80, "pin": "secret"}
        self.entity = {"entity_id": "driver.main.light", "integration_id": "driver.main",
                       "entity_type": "light", "name": {"en": "Lamp"}, "features": ["on_off"],
                       "attributes": {"state": "OFF", "password": "do-not-return"}}
        self.driver = {"driver_id": "driver", "driver_type": "EXTERNAL", "driver_url": "ws://host:8000",
                       "driver_state": "ACTIVE", "instance_count": 1, "version": "1.0"}
        self.routes = {
            "/intg/drivers/driver": self.driver,
            "/intg/instances": [{"integration_id": "driver.main", "driver_id": "driver", "enabled": True,
                                 "setup_data": {"password": "secret"}},
                                {"integration_id": "other.main", "driver_id": "other"}],
            "/entities": [self.entity, {"entity_id": "other.main.light", "integration_id": "other.main"}],
            "/entities/driver.main.light": self.entity,
            "/entities/other.main.light": {"entity_id": "other.main.light", "integration_id": "other.main"},
            "/intg/instances/driver.main/entities": [{"entity_id": "new", "integration_id": "driver.main",
                                                     "entity_type": "sensor", "name": {"en": "New"}}],
            "/activities": [{"entity_id": "uc.main.activity", "name": {"en": "Watch TV"}}],
            "/activities/uc.main.activity": {"entity_id": "uc.main.activity", "options": {
                "included_entities": [{"entity_id": "driver.main.light"}],
                "sequences": {"on": [{"entity_id": "driver.main.light", "cmd_id": "light.on"}]},
                "button_mapping": [{"button_id": "LIGHT", "short_press": {"entity_id": "driver.main.light"}}],
                "user_interface": {"pages": [{"items": [{"entity_id": "driver.main.light"}]}]},
            }},
            "/macros": [{"entity_id": "uc.main.macro", "name": "Lights"}],
            "/macros/uc.main.macro": {"entity_id": "uc.main.macro", "options": {
                "sequence": [{"entity_id": "driver.main.light"}]}},
            "/remotes": [],
            "/profiles": [{"profile_id": "p1", "name": "Home"}],
            "/profiles/p1/pages": [{"page_id": "home", "name": "Home", "items": [{"entity_id": "driver.main.light"}]}],
            "/profiles/p1/groups": [{"group_id": "g1", "name": "Lights", "entities": ["driver.main.light"]}],
        }
        self.calls = []

    def request(self, remote, method, path, json_body=None, timeout=None):
        self.calls.append((method, path, json_body))
        base = path.split("?", 1)[0]
        request = httpx.Request(method, "http://remote/api" + path)
        if base not in self.routes:
            return httpx.Response(404, request=request)
        response = self.routes[base]
        if isinstance(response, int):
            return httpx.Response(response, request=request)
        headers = {"Pagination-Count": str(len(response))} if isinstance(response, list) else {}
        return httpx.Response(200, request=request, json=response, headers=headers)


class EntityServiceTests(unittest.TestCase):
    def setUp(self):
        self.fixture = CoreFixtures()
        self.core = CoreRead(self.fixture.request, self.fixture.remote)

    def test_configured_and_available_entities_are_scoped_to_driver(self):
        data = self.core.entities("driver")
        self.assertEqual(len(data["entities"]), 2)
        configured = next(e for e in data["entities"] if e["configured"])
        available = next(e for e in data["entities"] if not e["configured"])
        self.assertEqual(configured["entity_id"], "driver.main.light")
        self.assertEqual(available["entity_id"], "new")
        self.assertNotIn("password", json.dumps(data))
        self.assertIn("filter=NEW", next(p for _, p, _ in self.fixture.calls if "/driver.main/entities" in p))

    def test_entity_ownership_is_enforced(self):
        self.assertEqual(self.core.owned_entity("driver", "driver.main.light")["entity_id"], "driver.main.light")
        with self.assertRaises(PermissionError):
            self.core.owned_entity("driver", "other.main.light")

    def test_dependency_scan_covers_sequences_mappings_ui_home_and_groups(self):
        result = dependencies(self.fixture.request, {"r1": self.fixture.remote}, "driver")
        self.assertTrue(result["complete"])
        self.assertEqual(result["reference_count"], 7)
        refs = result["remotes"][0]["references"]
        self.assertEqual({r["section"] for r in refs}, {"Activity", "Macro", "Profile / Home page", "Profile group"})
        self.assertTrue(any("button_mapping" in r["path"] for r in refs))
        self.assertTrue(any("user_interface" in r["path"] for r in refs))
        self.assertNotIn("secret", json.dumps(result))

    def test_unavailable_configuration_is_not_reported_as_clear(self):
        self.fixture.routes["/profiles/p1/groups"] = 503
        result = dependencies(self.fixture.request, {"r1": self.fixture.remote}, "driver")
        self.assertFalse(result["complete"])
        self.assertEqual(result["reference_count"], 6)
        self.assertTrue(any(i["section"] == "Profile group" for i in result["remotes"][0]["issues"]))

    def test_unreachable_driver_is_unknown(self):
        self.fixture.routes["/intg/drivers/driver"] = 503
        result = dependencies(self.fixture.request, {"r1": self.fixture.remote}, "driver")
        self.assertFalse(result["complete"])
        self.assertIsNone(result["remotes"][0]["registered"])

    def test_actual_core_websocket_command_discovery(self):
        received = []
        def handler(ws):
            ws.send(json.dumps({"kind": "resp", "req_id": 0, "msg": "authentication", "code": 200}))
            command = json.loads(ws.recv(timeout=3))
            received.append(command)
            ws.send(json.dumps({"kind": "resp", "req_id": 1, "msg": "entity_commands", "code": 200,
                                "msg_data": {"entity_id": "driver.main.light", "commands": ["light.on", "light.off"]}}))
        with serve(handler, "127.0.0.1", 0) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                remote = {"host": "127.0.0.1", "port": server.socket.getsockname()[1],
                          "scheme": "http", "api_key": "test-key"}
                self.assertEqual(entity_commands(remote, "driver.main.light"), ["light.on", "light.off"])
                self.assertEqual(received[0]["msg_data"], {"entity_id": "driver.main.light"})
            finally:
                server.shutdown()
                thread.join(3)


class ManagementServiceTests(unittest.TestCase):
    def test_matrix_keeps_stale_and_conflicting_registrations_distinct(self):
        records = {"example": {"id": "example", "driver_id": "driver", "port": 8000, "version": "v2"}}
        remotes = {k: {"id": k, "name": k} for k in ("active", "offline", "missing", "conflict", "setup")}
        driver = {"driver_id": "driver", "driver_type": "EXTERNAL", "driver_url": "ws://host:8000",
                  "driver_state": "ACTIVE", "instance_count": 1, "version": "1"}
        snapshot = {
            "active": {"identity": "active", "reachable": True, "advertise": "host", "drivers": [driver]},
            "offline": {"identity": "offline", "reachable": False, "advertise": "host", "drivers": [driver]},
            "missing": {"identity": "missing", "reachable": True, "advertise": "host", "drivers": []},
            "conflict": {"identity": "conflict", "reachable": True, "advertise": "host",
                         "drivers": [{**driver, "driver_url": "ws://user:secret@other:8000/ws?token=secret"}]},
            "setup": {"identity": "setup", "reachable": True, "advertise": "host",
                      "drivers": [{**driver, "driver_state": "NOT_CONFIGURED", "instance_count": 0}]},
        }
        result = matrix(records, remotes, snapshot, lambda r:r["id"], lambda rec, host:f"ws://{host}:{rec['port']}")
        cells = {c["remote_id"]: c for c in result["integrations"][0]["cells"]}
        self.assertEqual(cells["active"]["status"], "connected")
        self.assertTrue(cells["active"]["version_mismatch"])
        self.assertEqual(cells["offline"]["status"], "unknown")
        self.assertTrue(cells["offline"]["registered"])
        self.assertEqual(cells["missing"]["status"], "unregistered")
        self.assertEqual(cells["conflict"]["status"], "conflict")
        self.assertEqual(cells["setup"]["status"], "setup_required")
        self.assertNotIn("secret", json.dumps(result))
        self.assertEqual(cells["conflict"]["registration_etag"], registration_etag(snapshot["conflict"]["drivers"][0]))

    def test_web_ui_address_validation(self):
        self.assertEqual(validate_web_ui("", 9999, "/ui", "http", False)["port"], 9999)
        for url in ("javascript:alert(1)", "file:///etc/passwd", "https://user:pw@example.com"):
            with self.assertRaises(ValueError):
                validate_web_ui(url, None, "/", "http", False)
        with self.assertRaises(ValueError):
            validate_web_ui("", 9999, "//other-host", "http", False)

    def test_discovery_only_uses_container_owned_socket_inodes(self):
        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory)
            (proc / "123/fd").mkdir(parents=True)
            (proc / "123/net").mkdir()
            (proc / "123/fd/8").symlink_to("socket:[12345]")
            (proc / "123/net/tcp").write_text(
                "header\n0: 00000000:270F 00000000:0000 0A 0:0 00:0 0 0 0 12345\n"
                "1: 00000000:1F40 00000000:0000 0A 0:0 00:0 0 0 0 99999\n")
            container = Mock()
            container.top.return_value = {"Titles": ["PID"], "Processes": [["123"]]}
            self.assertEqual(owned_tcp_ports(container, proc), {9999})

    def test_release_notes_use_exact_tag_and_cache(self):
        github = Mock(return_value={"tag_name": "v2", "name": "Version 2",
                                    "published_at": "2026-01-01", "body": "## Breaking changes\nMigration required"})
        releases = ReleaseNotes(github, lambda repo: ("owner", "repo"))
        result = releases.get("https://github.com/owner/repo", "v2", "v1")
        self.assertTrue(result["available"])
        self.assertEqual(len(result["breaking_changes"]), 2)
        self.assertTrue(result["compare_url"].endswith("v1...v2"))
        self.assertEqual(releases.get("https://github.com/owner/repo", "v2", "v1"), result)
        github.assert_called_once_with("https://api.github.com/repos/owner/repo/releases/tags/v2")

    def test_tag_without_release_has_no_invented_notes(self):
        request = httpx.Request("GET", "https://api.github.com")
        github = Mock(side_effect=httpx.HTTPStatusError("404", request=request,
                                                       response=httpx.Response(404, request=request)))
        result = ReleaseNotes(github, lambda repo: ("owner", "repo")).get("repo", "v2")
        self.assertFalse(result["available"])
        self.assertNotIn("body", result)
        self.assertTrue(result["release_url"].endswith("/tree/v2"))


class BatchTests(unittest.TestCase):
    def make_batch(self, stop_on_error=True):
        parent = app.Job("batch-update", "batch:test")
        rows = [{"instance_id": iid, "name": iid, "installed_version": "v1", "version": "v2",
                 "job": app.Job("batch-member", iid)} for iid in ("a", "b", "c")]
        return Batch(parent, rows, stop_on_error)

    def test_stops_remaining_after_failure(self):
        batch = self.make_batch()
        batch.run(lambda item: item["job"].finish("error", "rollback complete"))
        self.assertEqual([i["outcome"] for i in batch.view()["items"]], ["error", "skipped", "skipped"])
        self.assertEqual(batch.parent.status, "error")

    def test_continue_on_error(self):
        batch = self.make_batch(False)
        def execute(item):
            item["job"].finish("error" if item["instance_id"] == "a" else "success")
        batch.run(execute)
        self.assertEqual([i["outcome"] for i in batch.view()["items"]], ["error", "success", "success"])

    def test_stop_does_not_interrupt_active_deployment(self):
        batch = self.make_batch()
        def execute(item):
            batch.stop()
            item["job"].finish("success")
        batch.run(execute)
        self.assertEqual([i["outcome"] for i in batch.view()["items"]], ["success", "skipped", "skipped"])
        self.assertTrue(batch.view()["stop_requested"])


class ManagementApiTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app.app)
        self.addCleanup(self.client.close)
        self.fixture = CoreFixtures()
        self.record = {"id": "example", "instance_id": "example", "driver_id": "driver",
                       "integration_id": "example", "port": 8000, "version": "v1"}
        p = patch.multiple(app, token_val=Mock(return_value="token"),
                           load_state=Mock(return_value={"integrations": {"example": self.record}}),
                           load_remotes=Mock(return_value={"remotes": {"r1": self.fixture.remote}}),
                           _get_remote_or_404=Mock(return_value=self.fixture.remote),
                           _expected_driver_url=Mock(return_value="ws://host:8000"),
                           _ensure_instance_idle=Mock(), remote_request=Mock(side_effect=self.fixture.request),
                           _request_snapshots=Mock(), record_event=Mock())
        p.start()
        self.addCleanup(p.stop)
        self.auth = {"Authorization": "Bearer token"}

    def test_dependency_gate_prevents_remove_and_unregister(self):
        with patch.object(app, "docker_available", return_value=True), patch.object(app, "_container_for") as container:
            response = self.client.delete("/api/instances/example", headers=self.auth)
            self.assertEqual(response.status_code, 409)
            container.assert_not_called()
        response = self.client.delete("/api/remotes/r1/drivers/driver", headers=self.auth)
        self.assertEqual(response.status_code, 409)
        self.assertFalse(any(method == "DELETE" for method, _, _ in self.fixture.calls))

    def test_command_requires_explicit_confirmation(self):
        response = self.client.put("/api/remotes/r1/instances/example/entities/driver.main.light/command",
                                   headers=self.auth, json={"command_id": "light.on"})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(any(method == "PUT" for method, _, _ in self.fixture.calls))

    def test_command_rejects_unsupported_and_unowned_entity(self):
        with patch.object(app, "command_definitions", return_value=[{"id": "light.on"}]):
            response = self.client.put("/api/remotes/r1/instances/example/entities/driver.main.light/command",
                                       headers=self.auth, json={"command_id": "light.off", "confirmed": True})
            self.assertEqual(response.status_code, 400)
            response = self.client.put("/api/remotes/r1/instances/example/entities/other.main.light/command",
                                       headers=self.auth, json={"command_id": "light.on", "confirmed": True})
            self.assertEqual(response.status_code, 403)

    def test_matrix_repair_changes_url_without_delete(self):
        driver = self.fixture.driver
        driver["driver_url"] = "ws://old:8000"
        original_request = self.fixture.request
        def respond(remote, method, path, json_body=None, timeout=None):
            if method == "PATCH":
                driver["driver_url"] = json_body["driver_url"]
            return original_request(remote, method, path, json_body, timeout)
        app.remote_request.side_effect = respond
        with patch.object(app, "_tcp_port_accepting", return_value=True):
            result = self.client.post("/api/remotes/r1/instances/example/reconnect", headers=self.auth,
                                      json={"repair_url": True, "registration_etag": registration_etag(driver)})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(driver["driver_url"], "ws://host:8000")
        self.assertFalse(any(method == "DELETE" for method, _, _ in self.fixture.calls))

    def test_stale_repair_precondition_is_rejected(self):
        result = self.client.post("/api/remotes/r1/instances/example/reconnect", headers=self.auth,
                                  json={"repair_url": True, "registration_etag": "stale"})
        self.assertEqual(result.status_code, 409)
        self.assertFalse(any(method == "PATCH" for method, _, _ in self.fixture.calls))

    def test_batch_requires_current_targets_and_rejects_duplicates(self):
        with patch.object(app, "docker_available", return_value=True), patch.object(app, "api_updates",
                return_value={"example": {"update_available": True, "latest_version": "v2"}}):
            response = self.client.post("/api/update-batches", headers=self.auth,
                                        json={"items": [{"instance_id": "example", "version": "v3"}]})
            self.assertEqual(response.status_code, 409)
            response = self.client.post("/api/update-batches", headers=self.auth,
                json={"items": [{"instance_id": "example", "version": "v2"}] * 2})
            self.assertEqual(response.status_code, 400)

    def test_p1_routes_require_authentication(self):
        for path in ("/api/registration-matrix", "/api/update-batches",
                     "/api/instances/example/web-ui", "/api/instances/example/dependencies"):
            self.assertEqual(self.client.get(path).status_code, 401, path)

class AutomaticWebUITests(unittest.TestCase):
    def test_primary_integration_port_is_never_probed(self):
        from unittest.mock import Mock, patch
        container = Mock(status="running", attrs={"HostConfig": {"NetworkMode": "host"}})
        with patch("installer_services.management.owned_tcp_ports", return_value={8000, 9999}), \
                patch("installer_services.management.httpx.Client") as client:
            client.return_value.__enter__.return_value.head.return_value.status_code = 200
            result = discover_web_ui(container, 8000)
            self.assertEqual([x["port"] for x in result["candidates"]], [9999])
            client.return_value.__enter__.return_value.head.assert_called_once_with("http://127.0.0.1:9999/")

    def test_bridge_only_probes_published_container_owned_ports(self):
        from unittest.mock import Mock, patch
        container = Mock(status="running", attrs={
            "HostConfig": {"NetworkMode": "bridge"},
            "NetworkSettings": {"Ports": {
                "8000/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8000"}],
                "9999/tcp": [{"HostIp": "0.0.0.0", "HostPort": "10099"}],
                "8888/tcp": [{"HostIp": "0.0.0.0", "HostPort": "10888"}],
            }},
        })
        with patch("installer_services.management.owned_tcp_ports", return_value={8000, 9999}), \
                patch("installer_services.management.httpx.Client") as client:
            client.return_value.__enter__.return_value.head.return_value.status_code = 200
            result = discover_web_ui(container, 8000)
            self.assertEqual([x["port"] for x in result["candidates"]], [10099])
