"""Issue #4026: offline SQLite checkpoint identity regression."""
from __future__ import annotations

import io
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path

from framework.base import E2ETestCase
from framework.utils import write_text_file

REPO = Path(__file__).resolve().parents[3]


class DeltaLinkCacheIdentityRegression(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.itemdb = (REPO / "src/itemdb.d").read_text()

    def test_persisted_checkpoint_isolation_and_reopen(self):
        # Use the existing production schema and exact SQL, not a test-only model.
        schema = re.search(r'db\.exec\("(CREATE TABLE item \(.*?\))"\);', self.itemdb, re.S).group(1)
        get_sql = re.search(r'db\.prepare\("(SELECT deltaLink FROM item .*?)"\)', self.itemdb).group(1)
        set_sql = re.search(r'db\.prepare\("(UPDATE item SET deltaLink .*?)"\)', self.itemdb).group(1)
        scopes = [("024470056f5c3e43", "item-A"), ("024470056f5c3e43", "item-B"),
                  ("124470056f5c3e43", "item-A")]
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "items.sqlite3"
            with sqlite3.connect(db) as conn:
                conn.execute(schema)
                for index, scope in enumerate(scopes):
                    conn.execute("INSERT INTO item (driveId,id,name,type,mtime) VALUES (?,?,?,'dir',?)",
                                 (*scope, scope[1], "2026-01-01T00:00:00Z"))
                    conn.execute(set_sql, (*scope, f"token-{index}"))
                conn.execute(set_sql, (*scopes[0], "token-0-new"))
            conn.close()
            # Simulate a restart and the exact-scope database fallback.
            with sqlite3.connect(db) as conn:
                self.assertEqual([conn.execute(get_sql, scope).fetchone()[0] for scope in scopes],
                                 ["token-0-new", "token-1", "token-2"])
                self.assertIsNone(conn.execute(get_sql, (scopes[0][0], "unknown")).fetchone())
                self.assertIsNone(conn.execute(get_sql, (scopes[2][0], "item-B")).fetchone())
                self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            conn.close()


class TestCase0095DeltaLinkCacheIdentity(E2ETestCase):
    case_id = "0095"
    name = "deltaLink composite database identity"
    description = "Validate persisted deltaLink checkpoint isolation by drive and item ID without Graph requests"

    def run(self, context):
        layout = self.prepare_case_layout(context, ensure_refresh_token=False)
        stream = io.StringIO()
        result = unittest.TextTestRunner(stream=stream, verbosity=2).run(
            unittest.defaultTestLoader.loadTestsFromTestCase(DeltaLinkCacheIdentityRegression)
        )
        log = layout.log_dir / "delta-link-cache-identity-regression.log"
        write_text_file(log, stream.getvalue())
        details = {"coverage_type": "offline-sqlite", "tests_run": result.testsRun,
                   "live_graph_validation": False}
        if not result.wasSuccessful() or result.testsRun != 1:
            return self.fail_result(reason="Offline deltaLink cache identity regression failed; see test log",
                                    artifacts=[str(log)], details=details)
        return self.pass_result(artifacts=[str(log)], details=details)


if __name__ == "__main__":
    unittest.main()
