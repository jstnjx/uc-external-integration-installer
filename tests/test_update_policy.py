"""Pure logic regressions; no Docker, remote, network, or import-time monitor."""
import ast
import re
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SOURCE = Path(__file__).resolve().parents[1] / "uc_installer.py"
NAMES = {"_vkey", "version_gt", "update_policy", "update_due", "compute_update", "registry_versions", "version_selection"}
tree = ast.parse(SOURCE.read_text())
ns = {"re": re, "datetime": datetime, "timezone": timezone, "Any": Any}
exec(compile(ast.Module(body=[node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in NAMES], type_ignores=[]), str(SOURCE), "exec"), ns)


class UpdateTests(unittest.TestCase):
    def test_version_selection_distinguishes_resolved_release(self):
        mode = ns["version_selection"]
        self.assertEqual(mode({"version": "v1.2.0", "version_selection": "latest"}), "latest")
        self.assertEqual(mode({"version": "v1.2.0", "version_selection": "pinned"}), "pinned")
        self.assertEqual(mode({"version": "v1.2.0"}), "unknown")
        self.assertEqual(mode({"version": "latest"}), "latest")

    def test_release_order(self):
        gt = ns["version_gt"]
        self.assertTrue(gt("v1.2.0", "1.2.0-rc.3"))
        self.assertTrue(gt("1.2.0-beta.2", "1.2.0-alpha.9"))
        self.assertTrue(gt("1.2.0-rc.10", "1.2.0-rc.2"))
        self.assertFalse(gt("1.2", "1.2.0"))

    def test_registry_channels(self):
        versions = ns["registry_versions"]({"versions": {
            "release": [{"tag_name": "v1.2.0", "published_at": "2026-01-01T00:00:00Z"}],
            "pre_release": [{"tag_name": "v1.3.0-beta.1", "published_at": "2026-01-02T00:00:00Z"}]}})
        self.assertEqual([x["tag"] for x in versions], ["v1.3.0-beta.1", "v1.2.0"])
        self.assertTrue(versions[0]["prerelease"])
        self.assertFalse(versions[1]["prerelease"])

    def test_channels(self):
        ns["repo_versions"] = lambda _: [
            {"tag": "v1.3.0-beta.1", "prerelease": True},
            {"tag": "v1.2.0", "prerelease": False}]
        rec = {"repository": "https://github.com/x/y", "version": "1.1.0"}
        for mode, expected in (("stable", "v1.2.0"), ("prerelease", "v1.3.0-beta.1")):
            rec["update_policy"] = {"mode": mode}
            self.assertEqual(ns["compute_update"](rec)["latest_version"], expected)

    def test_scheduled_midnight_and_delay(self):
        now = datetime(2026, 12, 2, 1, 0, tzinfo=timezone.utc)
        policy = {"mode": "scheduled", "maintenance_window": "23:00-03:00", "delay_days": 2}
        upd = {"update_available": True, "published_at": "2026-11-29T00:00:00Z"}
        self.assertTrue(ns["update_due"](policy, upd, now))
        self.assertFalse(ns["update_due"](policy, upd, now.replace(hour=12)))
        self.assertFalse(ns["update_due"](policy, dict(upd, published_at="2026-12-01T00:00:00Z"), now))
        self.assertFalse(ns["update_due"](dict(policy, maintenance_window="01:00-01:00"), upd, now))
        self.assertFalse(ns["update_due"]({"mode": "off"}, upd, now))

    def test_legacy_floating_release(self):
        ns["repo_versions"] = lambda _: [{"tag":"v2.0.0","prerelease":False,"published_at":"2026-12-01T00:00:00Z"}]
        rec={"version":"latest","updated_at":"2026-11-30T00:00:00Z"}
        self.assertTrue(ns["compute_update"](rec)["update_available"])
        rec["updated_at"]="2026-12-02T00:00:00Z"
        self.assertFalse(ns["compute_update"](rec)["update_available"])


if __name__ == "__main__":
    unittest.main()
