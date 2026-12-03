"""Responsive acceptance: long content, original navigation, common dialogs."""
import functools
import http.server
import json
import threading
import urllib.parse
from playwright.sync_api import sync_playwright, expect
from p1_smoke import Handler, ROOT
from p2_smoke import P2Fixture
from remaining_smoke import RoadmapFixture


class ResponsiveFixture(P2Fixture, RoadmapFixture):
    def __init__(self):
        super().__init__()
        self.installed[0].update(label="Example TV " + "LongIntegrationName"*5,
            presentation={"group":"Living room","tags":["Media","LongTag"*8],"icon":"TV"})

    def handle(self, route):
        path=urllib.parse.urlsplit(route.request.url).path
        if path=="/api/registration-repair":
            return route.fulfill(json={"unmatched":[]})
        if path.endswith("/connectivity"):
            return route.fulfill(json={"container":{"status":"ok"},"tcp":{"status":"ok"},"websocket":{"status":"ok"},"remotes":[]})
        return super().handle(route)


def check_page(page, label):
    width=page.evaluate("document.documentElement.clientWidth")
    actual=page.evaluate("document.documentElement.scrollWidth")
    if actual > width + 2:
        offenders=page.evaluate("""() => [...document.querySelectorAll('body *')].filter(e => e.getBoundingClientRect().right > document.documentElement.clientWidth+2 && getComputedStyle(e).position!=='fixed').slice(0,12).map(e=>[e.tagName,e.id,e.className?.baseVal||e.className,Math.round(e.getBoundingClientRect().right)])""")
        raise AssertionError(f"{label}: page overflow {actual}px at {width}px; {offenders}")
    for dialog in page.locator("dialog[open]").all():
        bounds=dialog.bounding_box()
        assert bounds and bounds["x"]>=-1 and bounds["x"]+bounds["width"]<=width+2, (label,bounds,width)
        foot=dialog.locator(".dialog-foot").last
        if foot.count() and foot.is_visible():
            rect=foot.bounding_box()
            assert rect and rect["y"]>=-1 and rect["y"]+rect["height"]<=page.viewport_size["height"]+2, (label,rect)


def main():
    server=http.server.ThreadingHTTPServer(("127.0.0.1",0),functools.partial(Handler,directory=str(ROOT)))
    threading.Thread(target=server.serve_forever,daemon=True).start()
    errors=[]
    try:
        with sync_playwright() as playwright:
            browser=playwright.chromium.launch()
            page=browser.new_page(viewport={"width":1440,"height":900})
            page.on("pageerror",lambda e: errors.append(str(e)))
            page.route("https://**",lambda route:route.abort())
            page.route("**/api/**",ResponsiveFixture().handle)
            page.goto(f"http://127.0.0.1:{server.server_port}/")
            page.wait_for_function("typeof openCommandPalette==='function' && INSTALLED.length===1")
            # Verify layout at common desktop/tablet/mobile widths without masking
            # overflow with overflow-x:hidden on the page root.
            for width in (1440,1024,768,390,320):
                page.set_viewport_size({"width":width,"height":820})
                for tab, selector in (("installed","#installedRows"),("browse","#browseGrid"),
                                      ("updates","#updatesRows"),("matrix","#matrixRows"),
                                      ("entities","#entityRows"),("metrics","#metricsChart"),("backups","#backupRows")):
                    page.evaluate(f"switchTab('{tab}')")
                    page.locator(selector).wait_for(state="visible")
                    page.wait_for_timeout(120)
                    check_page(page,f"{tab}/{width}")
                page.evaluate("switchTab('installed');setInstalledLayout('list')")
                page.locator("#installedFilterToggle").click()
                expect(page.locator("#installedFilterPanel")).to_be_visible()
                check_page(page,f"filters/{width}")
                page.locator("#installedFilterToggle").click()
                page.evaluate("toggleDetails('example')")
                expect(page.locator("#details-example")).to_be_visible()
                page.locator("#details-example .instance-action-group summary").first.click()
                check_page(page,f"details/{width}")
                page.evaluate("setInstalledLayout('grid');openInstanceDetails('example')")
                expect(page.locator("#instanceDetailsDialog")).to_be_visible()
                check_page(page,f"grid details/{width}")
                page.locator("#instanceDetailsDialog").get_by_role("button",name="Close details").click()
                page.evaluate("setInstalledLayout('list');EXPANDED.clear();renderInstalled()")
                for name,call in (("container","openConfig('example')"),("runtime","openAdvancedRuntime('example')"),
                                  ("update","openUpdateControls('example')"),("build","openBuildProfile('example')"),
                                  ("deployment","openDeploymentHistory('example')"),("configuration files","openConfigFiles('example')"),
                                  ("recovery","openRecoveryPolicy('example')"),("storage","openStorageUsage('example')"),
                                  ("backup schedule","openBackupSchedule()"),("destination","openBackupDestination()"),
                                  ("support","openSupportBundle('example')"),("command palette","openCommandPalette()")):
                    page.evaluate(call)
                    dialog=page.locator("dialog[open]").last
                    expect(dialog).to_be_visible()
                    page.wait_for_timeout(140)
                    check_page(page,f"{name}/{width}")
                    dialog.get_by_role("button",name="Close",exact=True).click()
                # Original native confirmations must remain reachable above another dialog.
                page.evaluate("() => { openSupportBundle('example'); void uiConfirm({title:'Confirmation',message:'Test'}); }")
                expect(page.locator("#dialogBack")).to_be_visible()
                check_page(page,f"stacked confirmation/{width}")
                page.locator("#dialogCancel").click()
                page.locator("dialog[open]").last.get_by_role("button",name="Close",exact=True).click()
            assert not errors,errors
            browser.close()
    finally:
        server.shutdown()


if __name__=="__main__":
    main()
