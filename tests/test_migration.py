import ast
import re
import unittest
from pathlib import Path
src=Path(__file__).resolve().parents[1]/"uc_installer.py"
tree=ast.parse(src.read_text())
ns={"re":re}
names={"_migration_replace","_migration_hits","_migration_compatible","_migration_suggest"}
exec(compile(ast.Module(body=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in names],type_ignores=[]),str(src),"exec"),ns)

class MigrationTests(unittest.TestCase):
    def test_nested_refs(self):
        old={"items":[{"entity_id":"old.main.light","label":"old.main.light other"}],"options":{"old.main.light":1}}
        new=ns["_migration_replace"](old,{"old.main.light":"external.main.light"})
        self.assertEqual(new["items"][0]["entity_id"],"external.main.light")
        self.assertEqual(new["options"],{"external.main.light":1})
        self.assertEqual(ns["_migration_hits"](new,{"old.main.light"}),{"old.main.light"})
    def test_no_prefix_replace(self):
        self.assertEqual(ns["_migration_replace"]("old.main.light2",{"old.main.light":"new.main.light"}),"old.main.light2")
    def test_collision(self):
        with self.assertRaises(ValueError):
            ns["_migration_replace"]({"old":1,"new":2},{"old":"new"})
    def test_missing_features(self):
        self.assertFalse(ns["_migration_compatible"]({"entity_type":"light","features":["dim"]},{"entity_type":"light","features":[]}))
    def test_matching(self):
        source={"integration_id":"old.main","entities":[{"entity_id":"old.main.light","entity_type":"light","name":{"en":"Light"}}]}
        target={"integration_id":"ext.main","entities":[{"entity_id":"ext.main.light","entity_type":"light","name":{"en":"Light"}}]}
        self.assertEqual(ns["_migration_suggest"](source,target),{"old.main.light":"ext.main.light"})
if __name__=="__main__":
    unittest.main()
