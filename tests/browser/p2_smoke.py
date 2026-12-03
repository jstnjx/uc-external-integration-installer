"""P2 browser workflow acceptance against a mocked authenticated installer."""
import functools
import http.server
import json
import threading
import time
import urllib.parse
from playwright.sync_api import sync_playwright, expect
from p1_smoke import Fixture, Handler, ROOT


class P2Fixture(Fixture):
    def __init__(self):
        super().__init__()
        self.policy = {"enabled": False, "container": "restart", "protocol": "restart", "remote": "reconnect",
                       "failure_threshold": 3, "max_attempts": 3, "base_delay": 60, "max_delay": 1800,
                       "window_seconds": 3600}
        self.runtime = {"network": "host", "cpu": None, "memory_mb": None, "restart": "on-failure",
                        "restart_retries": 5, "ports": [], "mounts": [], "devices": []}
        self.schedule = {"enabled": False, "interval_hours": 24, "retain": 7, "passphrase_set": False,
                         "last_success": 0}
        self.destination = {"kind": "none"}
        self.config = '{"old":true}'
        self.credentials = []

    def make_job(self, kind):
        jid = "p2-job-" + str(len(self.jobs))
        self.jobs.append({"id": jid, "kind": kind, "integration_id": "example", "status": "success",
                          "phase": "Completed", "progress": 100, "lines": ["Done"],
                          "created": time.time(), "updated": time.time()})
        return {"job_id": jid}

    def handle(self, route):
        request = route.request
        path = urllib.parse.urlsplit(request.url).path
        method = request.method
        data = request.post_data_json if request.post_data and "json" in request.headers.get("content-type", "") else None
        response = None
        if path == "/api/metrics/history":
            now = int(time.time())
            response = {"hours": 24, "retention_days": 30, "bucket_seconds": 120,
                        "instances": [{"id": "example", "name": "Example TV"}],
                        "series": {"example": [{"ts": now-120, "mem_used": 1024, "cpu_pct": 5,
                                                "health": "healthy", "status": "running", "unhealthy_samples": 0},
                                               {"ts": now, "mem_used": 2048, "cpu_pct": 7,
                                                "health": "healthy", "status": "running", "unhealthy_samples": 0}]}}
        elif path.endswith("/recovery-policy"):
            if method == "PUT":
                self.policy = data["policy"]
            response = {"policy": self.policy, "suspended": False, "latched": False,
                        "failures": 0, "attempts": [], "next_attempt": 0}
        elif path.endswith("/advanced-runtime"):
            if method == "PUT":
                self.runtime = data["settings"]
                response = self.make_job("advanced-config")
            else:
                response = {"settings": self.runtime}
        elif path.endswith("/config") and method == "POST":
            self.runtime = data["advanced_runtime"]
            self.installed[0]["env"] = data["env"]
            self.installed[0]["port"] = data["port"]
            response = self.make_job("reconfigure")
        elif path.endswith("/config-files"):
            response = {"files": [{"path": "settings.json", "size": 20, "editable": True}], "truncated": False}
        elif path.endswith("/config-file"):
            if method == "PUT":
                self.config = data["content"]
                response = self.make_job("config-file-edit")
            else:
                response = {"path": "settings.json", "content": self.config, "etag": "test-etag"}
        elif path.endswith("/config-file-history"):
            response = {"versions": [{"id": "old", "created_at": time.time()}]}
        elif path.endswith("/config-file-history/old"):
            response = {"path": "settings.json", "content": '{"old":true}', "etag": "old-etag"}
        elif path.endswith("/snapshots"):
            response = {"snapshots": [{"name": "20261203T100000Z-abcdef12.tar.gz", "size": 2048,
                                       "created_at": time.time()}]}
        elif "/snapshots/" in path and path.endswith("/restore"):
            response = self.make_job("snapshot-restore")
        elif path.endswith("/container-inspection"):
            response = {"network_mode": "bridge", "environment": [{"name": "KEY", "value": None}],
                        "image_id": "sha256:example"}
        elif path == "/api/storage":
            response = {"disk": {"total": 102400, "free": 51200}, "backup_bytes": 2048, "monitoring_bytes": 4096,
                        "instances": [{"id": "example", "name": "Example TV", "image_bytes": 1024,
                                       "source_bytes": 512, "config_bytes": 10, "runtime_bytes": 20,
                                       "file_history_bytes": 30, "snapshot_bytes": 40}]}
        elif path == "/api/backups":
            response = {"schedule": self.schedule, "destination": self.destination, "files": [],
                        "recovery_required": False, "restored_instances": {}}
        elif path == "/api/backups/view/open":
            response = {"ticket": "test-view", "name": "test.ucbackup", "expires_in": 900,
                        "folder": "", "offset": 0, "total": 1,
                        "entries": [{"name": "config", "path": "config", "kind": "folder", "size": 0}]}
        elif path == "/api/backups/view/list":
            response = {"folder": "config", "offset": 0, "total": 1,
                        "entries": [{"name": "settings.json", "path": "config/settings.json", "kind": "file", "size": 12}]}
        elif path == "/api/backups/view/preview":
            response = {"path": "config/settings.json", "content": '{"old":true}'}
        elif path == "/api/backups/view/close":
            response = {"closed": True}
        elif path == "/api/backups/schedule":
            self.schedule = {k:v for k,v in data.items() if k != "passphrase"} | {"passphrase_set": True}
            response = self.schedule
        elif path == "/api/backups/destination":
            self.destination = data["settings"]
            response = self.destination
        elif path in ("/api/backups/create", "/api/backups/restore"):
            response = self.make_job("system-backup" if path.endswith("create") else "system-restore")
        elif path == "/api/repository-credentials":
            if method == "PUT":
                if data["token"]:
                    self.credentials.append(data["repository"])
                else:
                    self.credentials.remove(data["repository"])
            response = {"repositories": self.credentials}
        if response is None:
            return super().handle(route)
        self.calls.append((method, path, data))
        route.fulfill(status=200, content_type="application/json", body=json.dumps(response))


def main():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Handler, directory=str(ROOT)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    fixture = P2Fixture()
    errors = []
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page(viewport={"width": 1440, "height": 1000})
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.route("https://**", lambda route: route.abort())
            page.route("**/api/**", fixture.handle)
            page.goto(f"http://127.0.0.1:{server.server_port}/")
            page.wait_for_function("typeof openAdvancedRuntime === 'function' && INSTALLED.length === 1")
            def close_drawer():
                drawer = page.locator("#operationDrawer")
                if "open" in (drawer.get_attribute("class") or ""):
                    drawer.locator(".operation-head").click()
            def dialog():
                return page.locator("dialog[open]").last

            page.locator("#tabMetricsBtn").click()
            expect(page.locator("#metricsChart svg")).to_be_visible()
            expect(page.locator("#metricsSummary")).to_contain_text("Example TV")
            page.locator("#metricsField").select_option("cpu_pct")
            expect(page.locator("#metricsSummary")).to_contain_text("7.0%")
            page.locator("#metricsSummary").get_by_role("button", name="Recovery policy").click()
            d=dialog()
            d.get_by_text("Enable automatic recovery", exact=True).click()
            d.get_by_role("button", name="Save policy").click()
            expect(d).to_have_count(0)
            assert fixture.policy["enabled"]

            page.evaluate("openAdvancedRuntime('example')")
            d=dialog()
            d.get_by_label("CPU limit (cores; blank = unlimited)", exact=True).fill("0.5")
            d.get_by_label("Memory limit (MiB; blank = unlimited)", exact=True).fill("128")
            d.get_by_label("Networking", exact=False).select_option("bridge")
            d.get_by_text("I reviewed port mappings, device access and possible downtime.", exact=True).click()
            d.get_by_role("button", name="Apply & restart").click()
            expect(d).to_have_count(0)
            assert fixture.runtime["cpu"] == 0.5 and fixture.runtime["network"] == "bridge"
            close_drawer()

            page.evaluate("openConfigFiles('example')")
            d=dialog()
            d.get_by_role("combobox", name="Configuration file", exact=True).select_option("settings.json")
            expect(d.get_by_label("File contents")).to_have_value('{\n  "old": true\n}')
            d.get_by_role("button", name="Show original").click()
            expect(d.get_by_label("File contents")).to_have_value('{"old":true}')
            d.get_by_role("button", name="Beautify JSON").click()
            expect(d.get_by_label("File contents")).to_have_value('{\n  "old": true\n}')
            d.get_by_role("button", name="Save and apply").click()
            expect(d).to_have_count(0)
            assert fixture.config == '{"old":true}'
            close_drawer()
            page.evaluate("openConfigFiles('example')")
            d=dialog()
            d.get_by_role("combobox", name="Configuration file", exact=True).select_option("settings.json")
            expect(d.get_by_label("File contents")).to_have_value('{\n  "old": true\n}')
            d.get_by_label("File contents").fill('{"new":true}')
            d.get_by_role("button", name="Save and apply").click()
            expect(d).to_have_count(0)
            assert fixture.config == '{"new":true}'
            close_drawer()

            page.evaluate("openInstanceSnapshots('example')")
            d=dialog()
            expect(d).to_contain_text("20261203T100000Z-abcdef12.tar.gz")
            d.get_by_text("Restore persistent runtime data", exact=True).click()
            d.get_by_text("I confirm replacing the selected files and restarting the integration if running.", exact=True).click()
            d.get_by_role("button", name="Restore selected sections").click()
            expect(d).to_have_count(0)
            assert any(m=="POST" and "/snapshots/" in p and v=={"config": True,"runtime":False} for m,p,v in fixture.calls)
            close_drawer()

            page.evaluate("openContainerInspection('example')")
            d=dialog()
            expect(d).to_contain_text("Network")
            expect(d).to_contain_text("bridge")
            d.get_by_role("button", name="Close", exact=True).click()
            page.evaluate("openStorageUsage()")
            d=dialog()
            expect(d).to_contain_text("Retained deployment snapshots")
            d.get_by_role("button", name="Close", exact=True).click()

            page.locator("#tabBackupsBtn").click()
            expect(page.locator("#backupScheduleSummary")).to_contain_text("Schedule disabled")
            page.get_by_role("button", name="Browse backup file").click()
            d=dialog()
            d.get_by_label("Encrypted backup archive").set_input_files({"name":"test.ucbackup","mimeType":"application/octet-stream","buffer":b"test"})
            d.get_by_label("Backup passphrase", exact=True).fill("browser-test-backup")
            d.get_by_role("button", name="Unlock backup").click()
            d.locator(".backup-view-entry").filter(has_text="config").click()
            d.locator(".backup-view-entry").filter(has_text="settings.json").click()
            expect(d.locator(".backup-view-code")).to_have_text('{\n  "old": true\n}')
            d.get_by_role("button", name="Lock backup").click()
            expect(d.locator(".backup-view-code")).to_have_count(0)
            expect(d.get_by_role("button", name="Unlock backup")).to_be_visible()
            d.get_by_role("button", name="Close", exact=True).click()
            page.get_by_role("button", name="Schedule", exact=True).click()
            d=dialog()
            d.get_by_text("Enable automatic encrypted backups", exact=True).click()
            d.get_by_label("Backup passphrase", exact=False).fill("browser-test-backup")
            d.get_by_role("button", name="Save schedule").click()
            expect(d).to_have_count(0)
            assert fixture.schedule["enabled"]

            page.get_by_role("button", name="Destination", exact=True).click()
            d=dialog()
            d.get_by_label("Destination", exact=True).select_option("webdav")
            d.get_by_label("HTTPS collection URL", exact=True).fill("https://backup.example/dav")
            d.get_by_label("Username", exact=True).fill("backup")
            d.get_by_label("Password", exact=True).fill("secret")
            d.get_by_role("button", name="Save destination").click()
            expect(d).to_have_count(0)
            assert fixture.destination["kind"] == "webdav"

            page.evaluate("openRepositoryCredentials()")
            d=dialog()
            d.get_by_label("GitHub repository", exact=False).fill("owner/repo")
            d.get_by_label("Fine-grained token", exact=True).fill("test-repo-token")
            d.get_by_role("button", name="Save credential").click()
            expect(d).to_contain_text("owner/repo")
            d.get_by_role("button", name="Close", exact=True).click()

            page.get_by_role("button", name="Create backup", exact=True).click()
            d=dialog()
            d.get_by_label("Encryption passphrase", exact=False).fill("browser-test-backup")
            d.get_by_label("Confirm passphrase", exact=True).fill("browser-test-backup")
            d.get_by_text("I accept temporary integration downtime and have sufficient free disk space.", exact=True).click()
            d.get_by_role("button", name="Create backup", exact=True).click()
            expect(d).to_have_count(0)
            assert any(m=="POST" and p=="/api/backups/create" for m,p,_ in fixture.calls)
            close_drawer()

            page.get_by_role("button", name="Restore to this host").click()
            d=dialog()
            d.get_by_label("Encrypted backup archive").set_input_files({"name":"test.ucbackup","mimeType":"application/octet-stream","buffer":b"test"})
            d.get_by_label("Backup passphrase", exact=True).fill("browser-test-backup")
            d.get_by_text("I confirm this is the intended fresh destination and want to restore the encrypted deployment.", exact=True).click()
            d.get_by_role("button", name="Authenticate and restore").click()
            expect(d).to_have_count(0)
            assert any(m=="POST" and p=="/api/backups/restore" for m,p,_ in fixture.calls)
            assert not errors, errors
            browser.close()
        print("P2 browser smoke passed: metrics, recovery policy, runtime, file editor, snapshots, storage, backup scheduling, destination, credentials, create and restore")
    finally:
        server.shutdown()
        thread.join(3)


if __name__ == "__main__":
    main()
