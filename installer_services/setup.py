"""Native driver configuration through the Core API."""
from __future__ import annotations

import urllib.parse
import httpx
from fastapi import HTTPException

def setup_request(request, remote, method, path, body=None, missing_ok=False):
    """Call only the selected Remote. Never send its credentials to the client."""
    try:
        response = request(remote, method, path, json_body=body, timeout=25.0)
    except httpx.RequestError:
        raise HTTPException(502, "Could not reach the Remote Core API")
    if response.status_code == 404 and missing_ok:
        return None
    if response.status_code >= 400:
        # Remote authentication is distinct from installer authentication.
        if response.status_code in (401, 403):
            raise HTTPException(502, "Remote authentication failed; check its saved PIN or API key")
        detail = f"Remote Core API returned HTTP {response.status_code}"
        try:
            error = response.json()
            if isinstance(error, dict):
                msg = error.get("message") or error.get("detail")
                if isinstance(msg, str):
                    detail += ": " + msg[:500]
        except ValueError:
            pass
        raise HTTPException(response.status_code if 400 <= response.status_code < 500 else 502, detail)
    if response.status_code == 204 or not response.content:
        return {}
    try:
        return response.json()
    except ValueError:
        raise HTTPException(502, "Invalid response from Remote Core API")


def setup_metadata(request, expected_url, matches, remote, rec, driver_id):
    path = "/intg/drivers/" + urllib.parse.quote(driver_id, safe="")
    driver = request(remote, "GET", path, missing_ok=True)
    if driver is None:
        raise HTTPException(409, "Register this integration on the selected Remote first")
    expected = expected_url(remote, rec)
    if not isinstance(driver, dict) or str(driver.get("driver_type") or "").upper() not in ("", "EXTERNAL") or not matches(driver, rec, expected):
        raise HTTPException(409, "The registered driver does not match this installed instance; check its registration")
    return driver

class SetupService:
    def __init__(self, request, metadata, refresh):
        self.request = request
        self.metadata = metadata
        self.refresh = refresh

    @staticmethod
    def path(driver_id):
        return "/intg/setup/" + urllib.parse.quote(driver_id, safe="")

    def complete(self, data):
        if isinstance(data, dict) and data.get("state") == "OK":
            self.refresh("remotes", "overview")
        return data

    def describe(self, remote, rec, driver_id):
        driver = self.metadata(remote, rec, driver_id)
        return {"driver_id": driver_id, "name": driver.get("name"),
                "instance_count": driver.get("instance_count"),
                "schema": driver.get("setup_data_schema"),
                "session": self.request(remote, "GET", self.path(driver_id), missing_ok=True)}

    def start(self, remote, rec, driver_id, setup_data, reconfigure):
        self.metadata(remote, rec, driver_id)
        return self.complete(self.request(remote, "POST", "/intg/setup", {
            "driver_id": driver_id, "setup_data": setup_data,
            "reconfigure": reconfigure, "language": "en",
        }))

    def status(self, remote, driver_id):
        return self.complete(self.request(remote, "GET", self.path(driver_id)))

    def input(self, remote, rec, driver_id, input_values, confirm):
        if (input_values is None) == (confirm is None):
            raise HTTPException(400, "Provide exactly one setup action")
        self.metadata(remote, rec, driver_id)
        payload = {"input_values": input_values} if input_values is not None else {"confirm": confirm}
        return self.complete(self.request(remote, "PUT", self.path(driver_id), payload))

    def keepalive(self, remote, driver_id):
        return self.complete(self.request(remote, "PUT", self.path(driver_id) + "/keepalive"))

    def abort(self, remote, rec, driver_id):
        self.metadata(remote, rec, driver_id)
        self.request(remote, "DELETE", self.path(driver_id), missing_ok=True)
        return {"ok": True}
