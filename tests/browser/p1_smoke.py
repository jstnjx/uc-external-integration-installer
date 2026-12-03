"""Exercise P1 browser workflows against mocked backend and Remote responses."""
import functools
import http.server
import json
import threading
import time
import urllib.parse
from pathlib import Path

from playwright.sync_api import sync_playwright, expect


ROOT = Path(__file__).resolve().parents[2]
NOW = time.time()
example = {"id": "example", "instance_id": "example", "integration_id": "example",
           "name": "Example TV", "label": "Example TV", "driver_id": "example",
           "status": "running", "version": "v1.0", "version_selection": "latest",
           "repository": "https://github.com/example/example", "port": 8000, "source": "image",
           "update_policy": {"mode": "notify"}, "env": {}}
remotes = [{"id": "r1", "name": "Living Room", "host": "remote", "port": 80},
           {"id": "r2", "name": "Bedroom", "host": "remote2", "port": 80}]
registry = {"integrations": [{"id": "example", "name": "Example TV", "installable": True,
                             "repository": example["repository"], "categories": []},
                            {"id": "new", "name": "New Driver", "installable": True,
                             "repository": "https://github.com/example/new", "categories": []}],
            "categories": [], "developers": {}, "stale": False}
updates = {"example": {"installed_version": "v1.0", "latest_version": "v2.0",
                       "update_available": True, "published_at": "2026-01-01T00:00:00Z"}}
entity = {"entity_id": "example.main.light", "integration_id": "example.main",
          "entity_type": "light", "name": {"en": "Lamp"}, "features": ["on_off"],
          "attributes": {"state": "OFF"}, "configured": True}


class Fixture:
    def __init__(self):
        self.installed = [dict(example)]
        self.jobs = []
        self.batch = None
        self.calls = []
        self.repaired = False

    def dashboard(self):
        cache = {k: {"updated_at": NOW, "completed": 100, "refreshing": False}
                 for k in ("runtime", "stats", "registry", "remotes", "versions", "updates", "health")}
        return {"installed": self.installed, "registry": registry,
                "registrations": {"example": [{"remote_id": "r1", "remote_name": "Living Room", "version": "v1.0"}]},
                "stats": {}, "updates": updates, "remotes": {"remotes": remotes, "active": "r1"},
                "remote_health": [{"id": r["id"], "name": r["name"], "reachable": True} for r in remotes],
                "health": {"docker": True, "registry_ok": True, "setup_complete": True},
                "cache": cache, "deployment_recovery": []}

    def report(self):
        return {"complete": True, "reference_count": 1,
                "remotes": [{"remote_id": "r1", "name": "Living Room", "registered": True,
                             "entity_count": 1, "complete": True, "issues": [],
                             "references": [{"entity_id": entity["entity_id"], "section": "Activity",
                                             "name": "Watch TV", "object_id": "watch",
                                             "path": "options.sequences.on[0].entity_id"}]}]}

    def handle(self, route):
        request = route.request
        path = urllib.parse.urlsplit(request.url).path
        method = request.method
        data = request.post_data_json if request.post_data and "json" in request.headers.get("content-type", "") else None
        self.calls.append((method, path, data))
        response = None
        status = 200
        if path == "/api/health":
            response = {"docker": True, "registry_ok": True, "setup_complete": True, "token_required": False}
        elif path == "/api/dashboard":
            response = self.dashboard()
        elif path == "/api/dashboard/refresh":
            response = {"ticket": 1}
        elif path == "/api/installed":
            response = self.installed
        elif path == "/api/jobs":
            response = self.jobs
        elif path.startswith("/api/jobs/"):
            jid = path.split("/")[-1]
            response = next((j for j in self.jobs if j["id"] == jid), None)
            if response is None and self.batch and jid == self.batch["id"]:
                response = {"id": jid, "status": self.batch["status"], "progress": 10, "phase": "Updating",
                            "integration_id": "batch:test", "lines": []}
            if response is None:
                status, response = 404, {"detail": "Unknown job"}
        elif path == "/api/registration-matrix":
            cells = [
                {"remote_id": "r1", "reachable": True, "registered": True, "external": True,
                 "status": "connected", "driver_state": "ACTIVE", "version": "v1.0", "instance_count": 1},
                {"remote_id": "r2", "reachable": True, "registered": True, "external": True,
                 "status": "connected" if self.repaired else "conflict", "url_mismatch": not self.repaired,
                 "driver_url": "ws://old:8000", "expected_url": "ws://host:8000",
                 "registration_etag": "test-etag", "version": "v1.0"},
            ]
            response = {"remotes": remotes, "integrations": [{"instance_id": "example", "name": "Example TV",
                                                             "driver_id": "example", "cells": cells}]}
        elif path.endswith("/reconnect"):
            self.repaired = True
            response = {"driver_state": "ACTIVE", "version": "v1.0"}
        elif path.endswith("/dependencies"):
            response = self.report()
        elif path.endswith("/entities"):
            response = {"entities": [entity], "instances": [{"integration_id": "example.main"}], "issues": []}
        elif path.endswith("/commands"):
            response = {"entity": entity, "commands": [{"id": "light.on", "name": "Turn on", "params": []}]}
        elif path.endswith("/command") and method == "PUT":
            response = {"accepted": True}
        elif path.endswith("/web-ui/discover"):
            response = {"candidates": [{"scheme": "http", "port": 9999, "path": "/", "status": 200}], "warning": "Detected candidates"}
        elif path.endswith("/web-ui"):
            if method == "PUT":
                self.installed[0]["web_ui"] = data
            response = {"settings": self.installed[0].get("web_ui", {})}
        elif path.endswith("/release-notes"):
            response = {"available": True, "name": "Version 2", "body": "## Breaking changes\n<script>throw Error('unsafe')</script>",
                        "breaking_changes": ["## Breaking changes"], "published_at": "2026-01-01T00:00:00Z",
                        "release_url": "https://github.com/example/example/releases/tag/v2.0",
                        "compare_url": "https://github.com/example/example/compare/v1.0...v2.0"}
        elif path == "/api/update-batches":
            if method == "POST":
                self.batch = {"id": "batch-1", "status": "running", "stop_requested": False,
                              "stop_on_error": data["stop_on_error"],
                              "items": [{"instance_id": "example", "name": "Example TV", "installed_version": "v1.0",
                                         "version": "v2.0", "outcome": "running", "progress": 10}]}
                response = self.batch
            else:
                response = {"batches": [self.batch] if self.batch else []}
        elif path == "/api/update-batches/batch-1/stop":
            self.batch["stop_requested"] = True
            response = self.batch
        elif path.endswith("/versions"):
            response = {"versions": [{"tag": "v1.0", "prerelease": False}, {"tag": "v2.0-beta", "prerelease": True}]}
        elif path == "/api/install/preflight":
            response = {"ok": True, "checks": [{"key":"docker","status":"ok","message":"Docker available"}], "port":8001}
        elif path == "/api/integrations/new/install":
            self.installed.append({**example, "id": "new", "instance_id": "new", "integration_id": "new",
                                   "driver_id": "new", "name": "New Driver", "label": "New Driver", "port": 8001})
            self.jobs.append({"id": "install-job", "kind": "install", "integration_id": "new",
                              "status": "success", "progress": 100, "phase": "Completed",
                              "lines": ["Installed"], "created": NOW, "updated": NOW})
            response = {"job_id": "install-job", "instance_id": "new"}
        elif "/registration-preflight/" in path:
            response = {"ok": True, "issues": [], "reachable": True}
        elif path.endswith("/register"):
            response = {"confirmed": True, "driver_id": "new", "driver_state": "NOT_CONFIGURED"}
        elif path.endswith("/setup"):
            response = {"state": "OK"} if method == "POST" else {"schema": None, "instance_count": 0, "session": None}
        elif path == "/api/remotes":
            response = {"remotes": remotes, "active": "r1"}
        else:
            status, response = 404, {"detail": "Unmocked endpoint: " + path}
        route.fulfill(status=status, content_type="application/json", body=json.dumps(response))


class Handler(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        if self.path.split("?", 1)[0] == "/":
            self.path = "/static/index.html"
        super().do_GET()

    def log_message(self, fmt, *args):
        pass


def main():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Handler, directory=str(ROOT)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    fixture = Fixture()
    errors = []
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page(viewport={"width": 1440, "height": 1000})
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.route("https://**", lambda route: route.abort())
            page.route("**/api/**", fixture.handle)
            page.goto(f"http://127.0.0.1:{server.server_port}/")
            page.wait_for_function("typeof openInstallWizard === 'function' && INSTALLED.length === 1")

            page.locator("#tabMatrixBtn").click()
            expect(page.locator("#matrixRows")).to_contain_text("Connected")
            expect(page.locator("#matrixRows")).to_contain_text("Conflict")
            page.locator("#matrixRows").get_by_role("button", name="Repair URL").click()
            page.locator("#dialogConfirm").click()
            page.wait_for_function("document.querySelector('#matrixRows')?.textContent.includes('Connected')")
            expect(page.locator("#matrixRows").get_by_role("button", name="Repair URL")).to_have_count(0)
            assert any(m == "POST" and p.endswith("/reconnect") and d["registration_etag"] == "test-etag" for m, p, d in fixture.calls)

            page.locator("#tabEntitiesBtn").click()
            expect(page.locator("#entityRows")).to_contain_text("Lamp")
            page.locator(".p1-entity-row").first.click()
            expect(page.locator("#entityDetail")).to_contain_text("Turn on")
            execute = page.get_by_role("button", name="Execute command")
            expect(execute).to_be_disabled()
            page.get_by_text("I confirm this command may control a physical device.").click()
            execute.click()
            expect(page.locator("#entityDetail")).to_contain_text("Command accepted")
            assert any(m == "PUT" and p.endswith("/command") and d["confirmed"] for m, p, d in fixture.calls)

            page.evaluate("removeIntegration('example')")
            dialog = page.locator("dialog[open]").last
            expect(dialog).to_contain_text("Watch TV")
            expect(dialog.get_by_role("button", name="Remove integration")).to_be_disabled()
            dialog.get_by_role("button", name="Close", exact=True).click()
            assert not any(m == "DELETE" for m, _, _ in fixture.calls)

            page.evaluate("openWebUISettings('example')")
            dialog = page.locator("dialog[open]").last
            dialog.get_by_role("button", name="Detect HTTP interfaces").click()
            dialog.get_by_role("button", name="HTTP :9999").click()
            dialog.get_by_text("Open inside an isolated sandboxed frame (optional)").click()
            dialog.get_by_role("button", name="Save", exact=True).click()
            expect(dialog).to_have_count(0)
            page.evaluate("openWebUI('example')")
            frame = page.locator("dialog[open] iframe")
            expect(frame).to_have_attribute("sandbox", "allow-scripts allow-forms")
            expect(frame).to_have_attribute("src", "http://127.0.0.1:9999/")
            page.locator("dialog[open]").last.get_by_role("button", name="Close", exact=True).click()

            page.locator("#tabUpdatesBtn").click()
            expect(page.locator("#updatesRows")).to_contain_text("Update available")
            page.locator("#updatesRows").get_by_role("button", name="Release notes").click()
            dialog = page.locator("dialog[open]").last
            expect(dialog).to_contain_text("Breaking changes")
            expect(dialog.get_by_role("link", name="Compare commits")).to_have_attribute("href", "https://github.com/example/example/compare/v1.0...v2.0")
            dialog.get_by_role("button", name="Close", exact=True).click()
            page.locator("#batchToolbar").get_by_role("button", name="Update all").click()
            dialog = page.locator("dialog[open]").last
            expect(dialog).to_contain_text("v1.0 → v2.0")
            dialog.get_by_role("button", name="Start update batch").click()
            expect(page.locator("#batchProgress")).to_contain_text("Update batch")
            page.locator("#batchProgress").get_by_role("button", name="Stop after current update").click()
            expect(page.locator("#batchProgress")).to_contain_text("Stopping after current update")

            page.locator("#tabBrowseBtn").click()
            page.evaluate("openInstall('new')")
            expect(page.locator("#cfgVersion")).to_be_enabled()
            page.locator("#cfgSubmit").click()
            expect(page.locator("#iwContent")).to_contain_text("Review installation")
            page.locator("#iwContent input[value=r1]").check()
            page.locator("#iwNext").click()
            expect(page.locator("#iwContent")).to_contain_text("Register on Living Room", timeout=15000)
            page.locator("#iwNext").click()
            expect(page.locator("#iwContent")).to_contain_text("Configure on Living Room")
            page.locator("#iwNext").click()
            expect(page.locator("#integrationSetupNext")).to_have_text("Start setup")
            page.locator("#integrationSetupNext").click()
            expect(page.locator("#integrationSetupStatus")).to_contain_text("completed successfully")
            page.locator("#integrationSetupClose").click()
            expect(page.locator("#iwContent")).to_contain_text("Integration installed")
            expect(page.locator("#iwContent")).to_contain_text("Configured")
            page.locator("#iwNext").click()
            assert any(m == "POST" and p == "/api/integrations/new/install" for m, p, _ in fixture.calls)
            assert any(m == "POST" and p == "/api/remotes/r1/register" for m, p, _ in fixture.calls)
            assert any(m == "POST" and p == "/api/remotes/r1/instances/new/setup" for m, p, _ in fixture.calls)
            assert not errors, errors
            browser.close()
        print("P1 browser smoke passed: matrix repair, entity commands, dependency review, Web UI, release notes, batch stop and installation/setup wizard")
    finally:
        server.shutdown()
        thread.join(3)


if __name__ == "__main__":
    main()
