"""Regression coverage for remaining roadmap services and API security."""
import json
import tempfile
import unittest
import zipfile
import io
from pathlib import Path
from unittest.mock import patch
from fastapi.testclient import TestClient
import uc_installer as app
from installer_services.operations_store import OperationsStore
from installer_services.vault import read, write, VaultError, Sessions
from installer_services.remaining import build_profile, update_controls, apply_exclusions, presentation, support_zip, local_dependency_checks


class RemainingTests(unittest.TestCase):
    def test_vault_migrates_plaintext_and_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"settings.json"
            path.write_text(json.dumps({"token":"secret-example"}))
            self.assertEqual(read(path)["token"],"secret-example")
            self.assertNotIn("secret-example",path.read_text())
            self.assertEqual(path.stat().st_mode & 0o777,0o600)
            write(path,{"token":"new-secret"})
            self.assertEqual(read(path)["token"],"new-secret")
            (path.parent/"credentials.key").unlink()
            with self.assertRaises(VaultError):
                read(path)

    def test_sessions_expire_and_revoke(self):
        sessions=Sessions(ttl=10)
        issued=sessions.issue("master")["token"]
        self.assertTrue(sessions.valid(issued,"master"))
        self.assertFalse(sessions.valid(issued,"rotated"))
        sessions.revoke(issued)
        self.assertFalse(sessions.valid(issued,"master"))
        with patch("installer_services.vault.time.time",return_value=10):
            issued=sessions.issue("master")["token"]
        with patch("installer_services.vault.time.time",return_value=21):
            self.assertFalse(sessions.valid(issued,"master"))

    def test_queue_recovery_and_encrypted_recipe(self):
        with tempfile.TemporaryDirectory() as tmp:
            store=OperationsStore(tmp)
            data={"id":"queued","created":1,"updated":1,"status":"running","lines":[]}
            store.save_job(data,{"action":"install","env":{"SECRET":"queue-example-secret"}})
            store.save_job({**data,"id":"active"})
            self.assertEqual([x["id"] for x in OperationsStore(tmp).recover()],["queued"])
            self.assertEqual(store.get_job("active")["phase"],"Interrupted")
            self.assertNotIn(b"queue-example-secret",store.path.read_bytes())
            self.assertEqual(store.claim("queued")["env"]["SECRET"],"queue-example-secret")
            self.assertIsNone(store.claim("queued"))
            self.assertEqual(store.recover(),[])
            store.save_batch({"id":"batch","status":"running","items":[]})
            self.assertEqual(OperationsStore(tmp).batches()[0]["id"],"batch")
            store.archive("tv","snap.tar.gz",{"version":"v1","image_id":"sha256:example","source_commit":"abc"})
            self.assertEqual(store.deployments("tv")[0]["version"],"v1")

    def test_build_profile_and_local_paths(self):
        self.assertTrue(build_profile({"dockerfile":"docker/Dockerfile"})["force_source"])
        for value in ({"source_subdir":"../escape"},{"build_args":{"PASSWORD":"unsafe"}},{"platform":"invalid"}):
            with self.assertRaises(ValueError):
                build_profile(value)
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/"requirements.txt").write_text("-e ./missing\n-r nested.txt\nrequests\n")
            (root/"nested.txt").write_text("../outside\n")
            (root/"package.json").write_text(json.dumps({"dependencies":{"local":"file:./missing-node"}}))
            checks=local_dependency_checks(root)
            self.assertEqual(len(checks),3)
            self.assertTrue(any("outside build context" in x for x in checks))

    def test_update_controls_and_presentation(self):
        self.assertEqual(update_controls({"channel":"commit","ref":"a"*40})["ref"],"a"*40)
        with self.assertRaises(ValueError):
            update_controls({"channel":"commit","ref":"abc"})
        rec={"update_controls":{"suspended":True}}
        outcome=apply_exclusions(rec,{"latest_version":"v2"})
        self.assertFalse(outcome["blocked"])
        self.assertTrue(outcome["auto_blocked"])
        rec["update_controls"]["skip"]=["v2"]
        self.assertTrue(apply_exclusions(rec,{"latest_version":"v2"})["blocked"])
        self.assertEqual(presentation({"tags":["TV","TV","media"],"group":"Home"})["tags"],["TV","media"])

    def test_support_bundle_redaction(self):
        data=support_zip({"logs":{"token":"hide-me","lines":["password=hunter2","Bearer ABC123","known-secret"]}},["known-secret"])
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            log=archive.read("logs.json").decode()
            for secret in ("hide-me","hunter2","ABC123","known-secret"):
                self.assertNotIn(secret,log)
            self.assertIn("[redacted]",log)

    def test_session_and_csrf(self):
        client=TestClient(app.app)
        with patch.object(app,"token_val",return_value="test-master"):
            self.assertEqual(client.post("/api/session").status_code,401)
            self.assertEqual(client.post("/api/session",headers={"Authorization":"Bearer test-master","Origin":"https://other.invalid"}).status_code,403)
            resp=client.post("/api/session",headers={"Authorization":"Bearer test-master"})
            self.assertEqual(resp.status_code,200)
            token=resp.json()["token"]
            self.assertNotEqual(token,"test-master")
            auth={"Authorization":"Bearer "+token}
            self.assertEqual(client.get("/api/jobs",headers=auth).status_code,200)
            self.assertEqual(client.delete("/api/session",headers=auth).status_code,200)
            self.assertEqual(client.get("/api/jobs",headers=auth).status_code,401)


if __name__ == "__main__":
    unittest.main()
