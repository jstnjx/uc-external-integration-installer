import io
import tarfile
import tempfile
import unittest
from pathlib import Path

from installer_services.backup import backup_archive, restore_backup, restore_instance_backup, safe_extract


class BackupServiceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "source"
        self.source.mkdir()
        (self.source / "settings.json").write_text("settings")

    def test_instance_backup_round_trip(self):
        data = backup_archive({"old/config": self.source}, {"old/instance.json": b"{}"}).read()
        dest = self.root / "config"
        restore_instance_backup(data, {"config": dest, "integration-data": self.root / "runtime"})
        self.assertEqual((dest / "settings.json").read_text(), "settings")

    def test_full_backup_round_trip(self):
        data = backup_archive({"config/example": self.source}, {"state.json": b'{"integrations": {}}'}).read()
        dest = self.root / "restored"
        dest.mkdir()
        restore_backup(data, dest)
        self.assertEqual((dest / "config/example/settings.json").read_text(), "settings")
        self.assertEqual((dest / "state.json").read_bytes(), b'{"integrations": {}}')

    def test_extract_rejects_parent_escape(self):
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w") as tar:
            info = tarfile.TarInfo("../outside")
            info.size = 3
            tar.addfile(info, io.BytesIO(b"bad"))
        data.seek(0)
        dest = self.root / "dest"
        dest.mkdir()
        with tarfile.open(fileobj=data, mode="r") as tar:
            with self.assertRaises(tarfile.TarError):
                safe_extract(tar, dest)
        self.assertFalse((self.root / "outside").exists())

    def test_instance_restore_rejects_parent_escape(self):
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w") as tar:
            info = tarfile.TarInfo("old/config/../../outside")
            info.size = 3
            tar.addfile(info, io.BytesIO(b"bad"))
        with self.assertRaises(ValueError):
            restore_instance_backup(data.getvalue(), {"config": self.root / "dest"})
        self.assertFalse((self.root / "outside").exists())
