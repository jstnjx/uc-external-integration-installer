"""Minimal real Integration API driver used exclusively in the CI Docker smoke test."""
import json
import os
from pathlib import Path
from websockets.sync.server import serve

mode = os.environ.get("TEST_DRIVER_MODE", "good")
config = Path("/config")
runtime = Path("/runtime-data")
config.mkdir(exist_ok=True)
runtime.mkdir(exist_ok=True)
if mode == "bad":
    (config / "settings.json").write_text("candidate mutated configuration")
    (runtime / "database").write_text("candidate migrated runtime data")
    (config / "candidate-only").write_text("must be removed")
else:
    if not (config / "settings.json").exists():
        (config / "settings.json").write_text("original configuration")
    if not (runtime / "database").exists():
        (runtime / "database").write_text("original runtime data")


def handler(ws):
    if mode == "bad":
        ws.send(json.dumps({"unrelated": "not the Integration API"}))
        return
    ws.send(json.dumps({"kind": "resp", "req_id": 0, "msg": "authentication", "code": 200}))
    try:
        request = json.loads(ws.recv(timeout=5))
    except Exception:
        return
    if request.get("msg") == "get_driver_version":
        ws.send(json.dumps({"kind": "resp", "req_id": request["id"], "msg": "driver_version",
                            "code": 200, "msg_data": {"version": {"api": "0.20.0", "driver": "1.0.0"}}}))


with serve(handler, "0.0.0.0", int(os.environ["UC_INTEGRATION_HTTP_PORT"])) as server:
    server.serve_forever()
