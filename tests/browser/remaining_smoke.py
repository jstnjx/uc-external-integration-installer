"""Browser coverage for roadmap organization and deployment controls."""
import functools
import http.server
import json
import threading
import urllib.parse
from playwright.sync_api import sync_playwright, expect
from p1_smoke import Fixture, Handler, ROOT


class RoadmapFixture(Fixture):
    def handle(self, route):
        request=route.request
        path=urllib.parse.urlsplit(request.url).path
        if path.endswith("/presentation") and request.method=="PUT":
            settings=request.post_data_json["settings"]
            self.installed[0]["presentation"]=settings
            self.installed[0]["label"]=settings["label"]
            self.calls.append((request.method,path,settings))
            return route.fulfill(json={"settings":settings,"label":settings["label"]})
        if path.endswith("/update-controls"):
            if request.method=="PUT":
                self.installed[0]["update_controls"]=request.post_data_json["settings"]
            return route.fulfill(json={"settings":self.installed[0].get("update_controls",{})})
        if path.endswith("/build-profile"):
            if request.method=="PUT":
                self.profile=request.post_data_json["settings"]
            return route.fulfill(json={"settings":getattr(self,"profile",{})})
        if path.endswith("/deployment-history"):
            return route.fulfill(json={"active":{"version":"v1.0","image_id":"sha256:active"},"history":[{"version":"v0.9","image_id":"sha256:previous","snapshot":"previous.tar.gz","created_at":1,"snapshot_available":True,"image_available":True,"rollback_available":True}]})
        if path=="/api/registration-repair":
            return route.fulfill(json={"unmatched":[]})
        return super().handle(route)


def main():
    server=http.server.ThreadingHTTPServer(("127.0.0.1",0),functools.partial(Handler,directory=str(ROOT)))
    threading.Thread(target=server.serve_forever,daemon=True).start()
    fixture=RoadmapFixture()
    errors=[]
    try:
        with sync_playwright() as playwright:
            browser=playwright.chromium.launch()
            page=browser.new_page(viewport={"width":1440,"height":1000})
            page.on("pageerror",lambda e: errors.append(str(e)))
            page.route("https://**",lambda route:route.abort())
            page.route("**/api/**",fixture.handle)
            page.goto(f"http://127.0.0.1:{server.server_port}/")
            page.wait_for_function("typeof openCommandPalette === 'function' && INSTALLED.length === 1")
            expect(page.locator(".roadmap-nav-group")).to_have_count(4)
            page.get_by_role("button",name="Search and commands").click()
            dialog=page.locator("dialog[open]")
            expect(dialog).to_be_visible()
            dialog.locator("input").fill("Example TV")
            expect(dialog).to_contain_text("Example TV")
            dialog.get_by_role("button",name="Close",exact=True).click()
            page.evaluate("openInstancePresentation('example')")
            dialog=page.locator("dialog[open]")
            dialog.get_by_label("Display name (blank = default)").fill("Cinema TV")
            dialog.get_by_label("Group",exact=True).fill("Cinema")
            dialog.get_by_label("Tags (comma-separated)").fill("TV,Media")
            dialog.get_by_role("button",name="Save presentation").click()
            expect(page.locator("#installedRows")).to_contain_text("Cinema TV")
            expect(page.locator("#instanceGroupFilter")).to_contain_text("Cinema")
            page.evaluate("openListPreferences()")
            dialog=page.locator("dialog[open]")
            dialog.get_by_label("Display density").select_option("compact")
            dialog.get_by_label("Show cpu").uncheck()
            dialog.get_by_role("button",name="Apply display options").click()
            expect(page.locator("#installedRows")).to_have_class(__import__("re").compile("roadmap-compact"))
            page.evaluate("openUpdateControls('example')")
            dialog=page.locator("dialog[open]")
            dialog.get_by_label("Update channel").select_option("branch")
            dialog.get_by_label("Git branch or full commit SHA").fill("main")
            dialog.get_by_text("Exclusions and postponement",exact=True).click()
            dialog.get_by_label("Temporarily suspend automatic updates").check()
            dialog.get_by_role("button",name="Save controls").click()
            expect(dialog).to_have_count(0)
            assert fixture.installed[0]["update_controls"]["ref"]=="main"
            page.evaluate("openBuildProfile('example')")
            dialog=page.locator("dialog[open]")
            dialog.get_by_label("Dockerfile override").fill("Dockerfile.custom")
            dialog.get_by_role("button",name="Save build profile").click()
            expect(dialog).to_have_count(0)
            assert fixture.profile["dockerfile"]=="Dockerfile.custom"
            page.evaluate("openDeploymentHistory('example')")
            dialog=page.locator("dialog[open]")
            expect(dialog).to_contain_text("v0.9")
            expect(dialog.get_by_role("button",name="Roll back")).to_be_disabled()
            dialog.get_by_label("Restore this image and replace current configuration/runtime data").check()
            expect(dialog.get_by_role("button",name="Roll back")).to_be_enabled()
            dialog.get_by_role("button",name="Close",exact=True).click()
            assert not errors,errors
            browser.close()
    finally:
        server.shutdown()


if __name__=="__main__":
    main()
