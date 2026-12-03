"""Exercise the actual transaction coordinator with persistent files and fake Docker."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from installer_services.deployment import DeploymentJournal, atomic_json, deploy, journals, recover


class FakeContainer:
    def __init__(self, containers, cid, name, status="running", job_id=None):
        self.containers = containers
        self.id = cid
        self.name = name
        self.status = status
        self.attrs = {"Config": {"Labels": {"uc.deployment.job": job_id}}}
        self.removed = False
        containers.append(self)

    def reload(self):
        pass

    def stop(self, timeout=15):
        self.status = "exited"

    def start(self):
        self.status = "running"

    def pause(self):
        self.status = "paused"

    def unpause(self):
        self.status = "running"

    def rename(self, name):
        if any(c is not self and not c.removed and c.name == name for c in self.containers):
            raise RuntimeError("Docker name conflict")
        self.name = name

    def remove(self):
        if self.status == "running":
            raise RuntimeError("Container still running")
        self.removed = True


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.journal_root = self.root / "journals"
        self.cfg = self.root / "config"
        self.runtime = self.root / "runtime"
        self.cfg.mkdir()
        self.runtime.mkdir()
        (self.cfg / ".secret").write_text("old-secret")
        (self.cfg / ".secret").chmod(0o640)
        (self.cfg / "settings.json").write_text('{"version":1}')
        (self.runtime / "database").write_text("original")
        (self.cfg / "link").symlink_to("settings.json")
        self.paths = {"config": self.cfg, "integration-data": self.runtime}
        self.containers = []
        self.old = FakeContainer(self.containers, "old-image-container", "example")
        self.previous = {"id": "example", "version": "v1", "image_id": "sha256:old"}
        self.current = {"id": "example", "version": "v2", "image_id": "sha256:new"}
        self.record = dict(self.previous)
        self.job = Mock(id="123456abcdef")
        self.remote_verify = Mock(return_value=1)
        self.old_verify = Mock()
        self.baseline = [{"remote_id": "remote", "state": "ACTIVE"}]
        self.candidate = None

    def lookup(self, identity):
        return next((c for c in self.containers if not c.removed and
                     (c.id == identity or c.name == identity)), None)

    def prepare(self):
        self.assertEqual(self.old.status, "exited")
        self.assertEqual(journals(self.journal_root)[0].data["phase"], "snapshot_ready")
        (self.cfg / "settings.json").write_text('{"version":2}')
        (self.cfg / ".secret").unlink()
        (self.cfg / "new-file").write_text("should disappear on rollback")
        (self.runtime / "database").write_text("migrated")

    def create(self):
        self.candidate = FakeContainer(self.containers, "new-container", "example",
                                       job_id=self.job.id)
        return self.candidate

    def restore_record(self, iid, record):
        self.assertEqual(iid, "example")
        self.record = record

    def commit_record(self):
        self.assertFalse(self.old.removed, "Original container must survive until commit")
        self.record = dict(self.current)

    def run_deployment(self, **overrides):
        kwargs = dict(journal_root=self.journal_root, job=self.job,
                      instance_id="example", previous=self.previous, existing=self.old,
                      paths=self.paths, baseline=self.baseline, lookup=self.lookup,
                      prepare=self.prepare, create=self.create, verify=Mock(),
                      commit_record=self.commit_record, restore_record=self.restore_record,
                      remote_verify=self.remote_verify, prior_ready=True,
                      verify_restored=self.old_verify)
        kwargs.update(overrides)
        return deploy(**kwargs)

    def assert_restored(self):
        self.assertFalse(self.old.removed)
        self.assertEqual(self.old.name, "example")
        self.assertEqual(self.old.status, "running")
        self.assertEqual(self.record, self.previous)
        self.assertEqual((self.cfg / "settings.json").read_text(), '{"version":1}')
        self.assertEqual((self.cfg / ".secret").read_text(), "old-secret")
        self.assertEqual((self.cfg / ".secret").stat().st_mode & 0o777, 0o640)
        self.assertTrue((self.cfg / "link").is_symlink())
        self.assertEqual(os.readlink(self.cfg / "link"), "settings.json")
        self.assertFalse((self.cfg / "new-file").exists())
        self.assertEqual((self.runtime / "database").read_text(), "original")

    def test_success_commits_only_after_verification(self):
        def verify(candidate):
            self.assertFalse(self.old.removed)
            self.assertEqual(self.record, self.previous)
            self.assertEqual(candidate.status, "running")
            self.assertEqual((self.runtime / "database").read_text(), "migrated")
        result = self.run_deployment(verify=verify)
        self.assertIs(result, self.candidate)
        self.assertTrue(self.old.removed)
        self.assertEqual(self.record, self.current)
        self.assertFalse(journals(self.journal_root))
        self.remote_verify.assert_not_called()

    def test_failed_startup_restores_both_data_directories_and_container(self):
        with self.assertRaisesRegex(RuntimeError, "startup failed"):
            self.run_deployment(verify=Mock(side_effect=RuntimeError("startup failed")))
        self.assert_restored()
        self.assertTrue(self.candidate.removed)
        self.old_verify.assert_called_once_with(self.old, self.previous, self.job)
        self.remote_verify.assert_called_once_with(self.baseline, self.job, rollback=True)
        self.assertFalse(journals(self.journal_root))

    def test_failed_remote_verification_rolls_back_even_after_candidate_starts(self):
        with self.assertRaisesRegex(RuntimeError, "Remote reconnect failed"):
            self.run_deployment(verify=Mock(side_effect=RuntimeError("Remote reconnect failed")))
        self.assert_restored()
        self.assertTrue(self.candidate.removed)

    def test_failed_record_commit_restores_original_record(self):
        def fail_commit():
            self.record = self.current
            raise RuntimeError("state write failed")
        with self.assertRaisesRegex(RuntimeError, "state write failed"):
            self.run_deployment(commit_record=fail_commit)
        self.assert_restored()

    def test_prepare_failure_rolls_back_file_permission_changes(self):
        def fail_prepare():
            self.prepare()
            (self.cfg / "settings.json").chmod(0o777)
            raise RuntimeError("prepare failed")
        with self.assertRaisesRegex(RuntimeError, "prepare failed"):
            self.run_deployment(prepare=fail_prepare)
        self.assert_restored()
        self.assertNotEqual((self.cfg / "settings.json").stat().st_mode & 0o777, 0o777)

    def test_interrupted_deployment_is_recoverable_from_disk(self):
        journal = DeploymentJournal.create(self.journal_root, self.job.id, "example",
                                           self.previous, self.old.id, "running",
                                           self.baseline, True)
        self.old.stop()
        journal.capture(self.paths)
        self.old.rename("example-rollback-" + self.job.id)
        self.prepare()
        candidate = self.create()
        self.record = dict(self.current)
        self.assertEqual(recover(journals(self.journal_root)[0], self.paths, self.lookup,
                                 self.restore_record, self.remote_verify, self.job,
                                 verify_restored=self.old_verify), "rolled_back")
        self.assert_restored()
        self.assertTrue(candidate.removed)

    def test_recovery_after_remote_failure_does_not_overwrite_new_local_changes(self):
        self.remote_verify.side_effect = RuntimeError("Remote offline")
        with self.assertRaisesRegex(RuntimeError, "rollback requires recovery"):
            self.run_deployment(verify=Mock(side_effect=RuntimeError("new driver failed")))
        self.assert_restored()
        pending = journals(self.journal_root)
        self.assertEqual(pending[0].data["phase"], "local_restored")
        (self.cfg / "settings.json").write_text("changed after local rollback")
        self.remote_verify.side_effect = None
        recover(pending[0], self.paths, self.lookup, self.restore_record, self.remote_verify, self.job)
        self.assertEqual((self.cfg / "settings.json").read_text(), "changed after local rollback")
        self.assertFalse(journals(self.journal_root))

    def test_unrelated_container_is_never_removed(self):
        def hijack():
            FakeContainer(self.containers, "unrelated", "example", job_id="other-job")
            raise RuntimeError("name conflict")
        with self.assertRaisesRegex(RuntimeError, "rollback requires recovery"):
            self.run_deployment(create=hijack)
        self.assertEqual(self.lookup("example").id, "unrelated")
        self.assertFalse(self.lookup("example").removed)
        self.assertFalse(self.old.removed)
        self.assertTrue(journals(self.journal_root))

    def test_created_journal_recovers_after_interruption_before_snapshot(self):
        DeploymentJournal.create(self.journal_root, self.job.id, "example",
                                 self.previous, self.old.id, "running", self.baseline)
        self.old.stop()
        recover(journals(self.journal_root)[0], self.paths, self.lookup,
                self.restore_record, self.remote_verify, self.job)
        self.assert_restored()

    def test_committed_journal_only_cleans_old_container(self):
        journal = DeploymentJournal.create(self.journal_root, self.job.id, "example",
                                           self.previous, self.old.id, "running", self.baseline)
        self.old.stop()
        journal.capture(self.paths)
        self.old.rename("example-rollback-" + self.job.id)
        self.prepare()
        self.create()
        self.commit_record()
        journal.save("committed")
        recover(journals(self.journal_root)[0], self.paths, self.lookup,
                self.restore_record, self.remote_verify, self.job)
        self.assertTrue(self.old.removed)
        self.assertFalse(self.candidate.removed)
        self.assertEqual(self.record, self.current)
        self.assertEqual((self.runtime / "database").read_text(), "migrated")

    def test_absent_runtime_tree_is_removed_on_rollback(self):
        (self.runtime / "database").unlink()
        self.runtime.rmdir()
        def prepare():
            self.runtime.mkdir()
            (self.runtime / "new-db").write_text("new")
        with self.assertRaises(RuntimeError):
            self.run_deployment(prepare=prepare, verify=Mock(side_effect=RuntimeError("failed")))
        self.assertFalse(self.runtime.exists())

    def test_journal_and_atomic_state_are_private(self):
        state = self.root / "state.json"
        atomic_json(state, self.previous)
        self.assertEqual(json.loads(state.read_text()), self.previous)
        self.assertEqual(state.stat().st_mode & 0o777, 0o600)
        journal = DeploymentJournal.create(self.journal_root, self.job.id, "example",
                                           self.previous, self.old.id, "running", [])
        self.assertEqual(self.journal_root.stat().st_mode & 0o777, 0o700)
        self.assertEqual(journal.path.stat().st_mode & 0o777, 0o600)
