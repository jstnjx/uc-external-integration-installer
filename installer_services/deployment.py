"""Journaled container replacement with persistent-data rollback.

Snapshots are created only after the previous container is stopped. The old
container is retained by Docker ID until the new deployment and Remote checks
have completed. An unfinished journal is recovered on installer startup.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
from pathlib import Path


def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_json(path, data):
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as stream:
        os.fchmod(stream.fileno(), 0o600)
        json.dump(data, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)
    _sync_dir(path.parent)


def _exists(path):
    return path.exists() or path.is_symlink()


def _remove(path):
    if path.is_symlink() or not path.is_dir():
        if _exists(path):
            path.unlink()
    else:
        shutil.rmtree(path)


def _copy_tree(source, target):
    """Preserve dotfiles, symlinks, modes, timestamps and numeric ownership."""
    if source.is_symlink() or not source.is_dir():
        raise RuntimeError("Persistent data root must be a real directory")
    shutil.copytree(source, target, symlinks=True, copy_function=shutil.copy2)

    def metadata(src, dst):
        st = src.lstat()
        current = dst.lstat()
        if (st.st_uid, st.st_gid) != (current.st_uid, current.st_gid):
            os.chown(dst, st.st_uid, st.st_gid, follow_symlinks=False)
        if not src.is_symlink():
            shutil.copystat(src, dst, follow_symlinks=False)
            if stat.S_ISREG(st.st_mode):
                with dst.open("rb") as stream:
                    os.fsync(stream.fileno())
            elif stat.S_ISDIR(st.st_mode):
                _sync_dir(dst)

    for root, dirs, files in os.walk(source, topdown=False, followlinks=False):
        for name in dirs + files:
            src = Path(root) / name
            metadata(src, target / src.relative_to(source))
    metadata(source, target)


class DeploymentJournal:
    def __init__(self, directory, data):
        self.directory = Path(directory)
        self.data = data

    @property
    def path(self):
        return self.directory / "journal.json"

    def save(self, phase):
        updated = {**self.data, "phase": phase}
        atomic_json(self.path, updated)
        self.data = updated

    @classmethod
    def create(cls, root, job_id, instance_id, previous, old_id, old_state, baseline, prior_ready=False):
        if Path(instance_id).name != instance_id or instance_id in ("", ".", ".."):
            raise ValueError("Invalid integration instance ID")
        root = Path(root)
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
        os.chmod(root, 0o700)
        directory = root / job_id
        directory.mkdir(mode=0o700)
        _sync_dir(root)
        journal = cls(directory, {"instance_id": instance_id, "previous": previous,
                                  "old_id": old_id, "old_state": old_state, "baseline": baseline,
                                  "prior_ready": prior_ready})
        journal.save("created")
        return journal

    @classmethod
    def read(cls, directory):
        directory = Path(directory)
        data = json.loads((directory / "journal.json").read_text())
        if Path(data["instance_id"]).name != data["instance_id"] or data["instance_id"] in ("", ".", ".."):
            raise ValueError("Invalid integration instance ID")
        if data.get("phase") not in ("created", "snapshot_ready", "local_restored", "committed"):
            raise ValueError("Invalid deployment phase")
        return cls(directory, data)

    def capture(self, paths):
        for key, path in paths.items():
            if _exists(path):
                _copy_tree(path, self.directory / key)
        # Only from this point onwards is the replacement allowed to touch data.
        self.save("snapshot_ready")

    def restore(self, paths):
        for key, destination in paths.items():
            snapshot = self.directory / key
            staging = destination.with_name("." + destination.name + ".restore-" + self.directory.name)
            _remove(staging)
            if _exists(snapshot):
                _copy_tree(snapshot, staging)
            _remove(destination)
            if _exists(staging):
                os.replace(staging, destination)
            _sync_dir(destination.parent)

    def cleanup(self):
        root = self.directory.parent
        # Keep the journal visible until all snapshot data is removed.
        for path in self.directory.iterdir():
            if path != self.path:
                _remove(path)
        self.path.unlink()
        self.directory.rmdir()
        _sync_dir(root)


def journals(root):
    root = Path(root)
    if not root.exists():
        return []
    out = []
    for path in sorted(root.glob("*/journal.json")):
        try:
            out.append(DeploymentJournal.read(path.parent))
        except FileNotFoundError:
            # A completed deployment may have cleaned the journal after globbing.
            continue
    return out


def _stop(container):
    container.reload()
    if container.status == "paused":
        container.unpause()
    if container.status in ("running", "restarting", "paused"):
        container.stop(timeout=15)
    container.reload()
    if container.status in ("running", "restarting", "paused"):
        raise RuntimeError("Container did not stop; refusing to alter persistent data")


def recover(journal, paths, lookup, restore_record, remote_verify, job, verify_restored=None):
    """Idempotent recovery using the original container ID, never a mutable tag."""
    data = journal.data
    iid = data["instance_id"]
    old_id = data.get("old_id")
    old = lookup(old_id) if old_id else None
    if data["phase"] == "committed":
        if old is not None:
            _stop(old)
            old.remove()
        journal.cleanup()
        return "committed"
    if data["phase"] == "local_restored":
        if data.get("prior_ready") and old_id and old is None:
            raise RuntimeError("Restored container is missing")
        if data.get("prior_ready") and old is not None and verify_restored:
            verify_restored(old, data.get("previous"), job)
        remote_verify(data.get("baseline", []), job, rollback=True)
        journal.cleanup()
        return "rolled_back"
    if old_id and old is None:
        raise RuntimeError("Original container is missing; journal retained for manual recovery")
    if data["phase"] == "snapshot_ready":
        candidate = lookup(iid)
        if candidate is not None and candidate.id != old_id:
            candidate.reload()
            labels = candidate.attrs.get("Config", {}).get("Labels") or {}
            if labels.get("uc.deployment.job") != journal.directory.name:
                raise RuntimeError("Candidate container ownership changed; refusing to remove it")
            _stop(candidate)
            candidate.remove()
        if old is not None:
            _stop(old)
        journal.restore(paths)
        restore_record(iid, data.get("previous"))
    if old is not None:
        old.reload()
        if old.name != iid:
            old.rename(iid)
        old.reload()
        if data["old_state"] in ("running", "restarting", "paused"):
            if old.status == "paused":
                old.unpause()
            elif old.status != "running":
                old.start()
            if data["old_state"] == "paused":
                old.pause()
    if data["phase"] == "snapshot_ready":
        journal.save("local_restored")
        if data.get("prior_ready") and old is not None and verify_restored:
            verify_restored(old, data.get("previous"), job)
        remote_verify(data.get("baseline", []), job, rollback=True)
    journal.cleanup()
    job.log("Previous deployment and persistent configuration restored")
    return "rolled_back"


def deploy(*, journal_root, job, instance_id, previous, existing, paths,
           baseline, lookup, prepare, create, verify, commit_record,
           restore_record, remote_verify, prior_ready=False, verify_restored=None,
           snapshot_callback=None):
    """Perform replacement, or restore old container, files, state and URLs."""
    if existing is not None:
        existing.reload()
    journal = DeploymentJournal.create(journal_root, job.id, instance_id, previous,
                                        existing.id if existing else None,
                                        existing.status if existing else None, baseline, prior_ready)
    try:
        if existing is not None:
            job.log("Stopping previous container before configuration snapshot")
            _stop(existing)
        job.stage(65, "Snapshotting persistent configuration")
        journal.capture(paths)
        if snapshot_callback and previous:
            snapshot_callback(journal)
        if existing is not None:
            existing.rename(f"{instance_id}-rollback-{job.id}")
        prepare()
        candidate = create()
        verify(candidate)
        commit_record()
        journal.save("committed")
    except Exception as original:
        try:
            recover(journal, paths, lookup, restore_record, remote_verify, job, verify_restored=verify_restored)
        except Exception as rollback:
            job.log(f"ERROR: rollback incomplete ({type(rollback).__name__}); recovery journal retained")
            raise RuntimeError("Deployment failed and rollback requires recovery") from original
        raise
    try:
        recover(journal, paths, lookup, restore_record, remote_verify, job, verify_restored=verify_restored)
    except Exception as exc:
        job.log(f"WARNING: deployment committed; cleanup pending ({type(exc).__name__})")
    return candidate
