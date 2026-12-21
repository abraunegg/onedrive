"""Issue #4024 offline regression: production SQL and deletion ordering.

No Graph requests are made and no shared-folder seed is deleted. This gate
checks the actual D source contract and executes the actual SQLite statement
against disposable databases. Live Graph deletion/failure/restart validation
requires separate, disposable recipient shortcuts and owner-side verification.
"""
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


class ShortcutCleanupRegression(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = (REPO / "src/itemdb.d").read_text()
        cls.schema = re.search(r'db\.exec\("(CREATE TABLE item \(.*?\))"\);', source, re.S).group(1)
        helper = source.split("void deleteSharedFolderShortcut(", 1)[1].split("private void bindItem", 1)[0]
        cls.sql = re.search(r'db\.prepare\("(.*?)"\);', helper, re.S).group(1)
        cls.helper = helper
        cls.deletion = (REPO / "src/sync.d").read_text().split(
            "void uploadDeletedItem(", 1
        )[1].split("// Delete a JSON item on OneDrive", 1)[0]

    def test_source_completion_gate(self):
        # Guard the actual D call site, not a reimplementation of its decisions.
        method = re.sub(r"//[^\n]*", "", self.deletion)
        method = re.sub(r"\s+", " ", method)
        self.assertRegex(method, r"if \(remoteShortcutLinkItem\.type == ItemType\.remote\) \{ .*?actualItemToDelete = remoteShortcutLinkItem; \} else \{ actualItemToDelete = itemToDelete; \}")
        self.assertIn("itemDB.selectRemoteTypeByRemoteDriveId(itemToDelete.driveId, itemToDelete.id, remoteShortcutLinkItem); } if ((remoteShortcutLinkItem.type != ItemType.remote) && !itemDB.idInLocalDatabase(itemToDelete.driveId, itemToDelete.id)) return;", method)
        self.assertIn("deleteById(actualItemToDelete.driveId, actualItemToDelete.id);", method)
        self.assertIn("permanentDeleteById(actualItemToDelete.driveId, actualItemToDelete.id);", method)
        self.assertIn('onlineDeleteCompleted = !(exitHandlerTriggered && appConfig.getValueBool("force_xfer_abort"));', method)
        self.assertRegex(method, r"if \(onlineDeleteAttempted && e\.httpStatusCode == 404\) \{ .*?onlineDeleteCompleted = true; \} else \{")
        # No other success assignment may bypass the response/forced-abort checks.
        self.assertEqual(re.findall(r"onlineDeleteCompleted = ([^;]+);", method),
                         ["false", '!(exitHandlerTriggered && appConfig.getValueBool("force_xfer_abort"))', "true"])
        self.assertLess(method.index("onlineDeleteAttempted = true;"), method.index("deleteById(actualItemToDelete"))
        self.assertRegex(method, r"if \(onlineDeleteCompleted\) \{ if \(remoteShortcutLinkItem\.type == ItemType\.remote\) .*?itemDB\.deleteSharedFolderShortcut\(itemToDelete, remoteShortcutLinkItem\); \} else \{ itemDB\.deleteById\(itemToDelete\.driveId, itemToDelete\.id\); \} \} else \{ addLogEntry\(\"WARNING: Retaining")
        self.assertEqual(method.count("itemDB.deleteById("), 1)
        self.assertEqual(method.count("itemDB.deleteSharedFolderShortcut("), 1)
        self.assertEqual(self.helper.count("p.exec();"), 1)
        for index, field in enumerate(
            ("sharedFolder.driveId", "sharedFolder.id", "shortcut.driveId", "shortcut.id", "sharedFolder.parentId"), 1
        ):
            self.assertIn(f"p.bind({index}, {field});", self.helper)

    @staticmethod
    def connect(path):
        conn = sqlite3.connect(path)
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def seed(self, conn, account, *, sibling=False, root_link=False, parent_type="root"):
        owner, recipient = (
            ("0123456789abcde", "fedcba9876543210") if account == "personal"
            else ("b!owner-drive", "b!recipient-drive")
        )
        conn.execute(self.schema)

        def item(drive, identity, kind, parent=None, remote_drive=None, remote_id=None):
            conn.execute(
                "INSERT INTO item (driveId,id,name,type,mtime,parentId,remoteDriveId,remoteId,remoteType) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (drive, identity, identity, kind, "2026-01-01T00:00:00Z", parent,
                 remote_drive, remote_id, "dir" if remote_id else None),
            )

        item(recipient, "recipient-root", "root")
        item(owner, "synthetic-root", parent_type)
        item(owner, "folder", "dir", "synthetic-root")
        item(owner, "child", "file", "folder")
        item(recipient, "shortcut", "remote", "recipient-root", owner, "folder")
        # Identical item IDs on another drive must not be affected.
        item(recipient, "folder", "dir", "recipient-root")
        item("unrelated", "shortcut", "dir")
        item("unrelated", "synthetic-root", "root")
        if sibling:
            item(owner, "sibling", "dir", "synthetic-root")
            item(owner, "sibling-child", "file", "sibling")
            item(recipient, "sibling-link", "remote", "recipient-root", owner, "sibling")
        if root_link:
            item(recipient, "root-link", "remote", "recipient-root", owner, "synthetic-root")
        conn.commit()
        return owner, recipient, (owner, "folder", recipient, "shortcut", "synthetic-root")

    def assert_integrity(self, conn):
        self.assertEqual(conn.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    @staticmethod
    def rows(conn):
        return set(conn.execute("SELECT * FROM item"))

    def test_atomic_cleanup_preserves_other_shares(self):
        for account in ("personal", "business"):
            for sibling, root_link, parent_type in (
                (False, False, "root"),
                (True, False, "root"),
                (False, True, "root"),
                (False, False, "dir"),
            ):
                with self.subTest(account=account, sibling=sibling, root_link=root_link, parent_type=parent_type):
                    with tempfile.TemporaryDirectory() as temp:
                        path = Path(temp) / "items.sqlite3"
                        with self.connect(path) as conn:
                            owner, recipient, params = self.seed(conn, account, sibling=sibling,
                                                                  root_link=root_link, parent_type=parent_type)
                            before = self.rows(conn)
                            removed = {(owner, "folder"), (owner, "child"), (recipient, "shortcut")}
                            if not sibling and not root_link and parent_type == "root":
                                removed.add((owner, "synthetic-root"))
                            expected = {row for row in before if row[:2] not in removed}
                            conn.execute(self.sql, params)
                            conn.commit()
                            self.assertEqual(self.rows(conn), expected)
                            self.assert_integrity(conn)
                        conn.close()

    def test_interrupted_cleanup_rolls_back_and_retries(self):
        for account in ("personal", "business"):
            with self.subTest(account=account):
                with tempfile.TemporaryDirectory() as temp:
                    path = Path(temp) / "items.sqlite3"
                    conn = self.connect(path)
                    owner, recipient, params = self.seed(conn, account, sibling=True)
                    before = self.rows(conn)
                    # Force an error while the actual multi-row statement runs.
                    for identity in ("shortcut", "folder", "child"):
                        conn.execute("CREATE TRIGGER reject_delete BEFORE DELETE ON item "
                                     f"WHEN OLD.id = '{identity}' "
                                     "BEGIN SELECT RAISE(ABORT, 'injected delete failure'); END")
                        with self.assertRaises(sqlite3.IntegrityError):
                            conn.execute(self.sql, params)
                        self.assertEqual(self.rows(conn), before)
                        self.assert_integrity(conn)
                        conn.rollback()
                        conn.execute("DROP TRIGGER reject_delete")
                        conn.commit()
                    # Simulate interruption before commit; SQLite must not persist
                    # only one association. Re-open and retry the identical cleanup.
                    conn.execute("BEGIN")
                    conn.execute(self.sql, params)
                    conn.close()
                    conn = self.connect(path)
                    self.assertEqual(self.rows(conn), before)
                    conn.execute(self.sql, params)
                    conn.commit()
                    removed = {(owner, "folder"), (owner, "child"), (recipient, "shortcut")}
                    self.assertEqual(self.rows(conn), {row for row in before if row[:2] not in removed})
                    self.assert_integrity(conn)
                    conn.close()


class SharedFolderShortcutCleanupCase(E2ETestCase):
    """Explicitly offline coverage, included in the shared-folder CI suites."""
    name = "Issue #4024 offline shared-folder shortcut database regression"
    description = "Validate production deletion ordering and atomic SQLite cleanup without mutating Graph fixtures"

    def __init__(self, case_id: str):
        self.case_id = case_id

    def run(self, context):
        layout = self.prepare_case_layout(context, case_dir_name=self.case_id, ensure_refresh_token=False)
        stream = io.StringIO()
        result = unittest.TextTestRunner(stream=stream, verbosity=2).run(
            unittest.defaultTestLoader.loadTestsFromTestCase(ShortcutCleanupRegression)
        )
        log = layout.log_dir / "shortcut-cleanup-regression.log"
        write_text_file(log, stream.getvalue())
        artifacts = [str(log)]
        details = {"coverage_type": "offline-source-and-sqlite", "tests_run": result.testsRun,
                   "live_graph_validation": False}
        if not result.wasSuccessful() or result.testsRun != 3:
            return self.fail_result(reason="Offline shortcut regression failed; see test log",
                                    artifacts=artifacts, details=details)
        return self.pass_result(artifacts=artifacts, details=details)


if __name__ == "__main__":
    unittest.main()
