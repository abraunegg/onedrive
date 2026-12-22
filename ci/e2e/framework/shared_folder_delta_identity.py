"""Issue #4025 offline regression: actual SQLite identity queries and D guards.

The fixture models recipient shortcuts, including duplicate names and owner
identities that collide in only one component. No Graph fixture is modified.
Existing live shared-folder suites remain responsible for client reconciliation.
"""
from __future__ import annotations

import io
import re
import sqlite3
import unittest
from pathlib import Path

from framework.base import E2ETestCase
from framework.utils import write_text_file

REPO = Path(__file__).resolve().parents[3]


class SharedFolderDeltaIdentityRegression(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.itemdb = (REPO / "src/itemdb.d").read_text()
        cls.sync = (REPO / "src/sync.d").read_text()
        cls.schema = re.search(r'db\.exec\("(CREATE TABLE item \(.*?\))"\);', cls.itemdb, re.S).group(1)
        cls.remote_sql = re.search(r'selectRemoteTypeByRemoteDriveIdStmt = "(.*?)";', cls.itemdb, re.S).group(1)
        cls.id_sql = re.search(r'selectItemByIdStmt = "(.*?)";', cls.itemdb, re.S).group(1)

    def fixture(self, account, reverse=False):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(self.schema)
        conn.execute("CREATE INDEX remote_idx ON item (remoteDriveId, remoteId)")
        recipient, owner_a, owner_b = (
            ("fedcba9876543210", "0123456789abcdef", "123456789abcdef0")
            if account == "personal" else ("b!recipient", "b!owner-A", "b!owner-B")
        )

        def insert(drive, identity, name, kind, parent=None, owner=None, target=None):
            conn.execute(
                "INSERT INTO item (driveId,id,name,type,mtime,parentId,remoteDriveId,remoteId,remoteType,syncStatus) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (drive, identity, name, kind, "2026-01-01T00:00:00Z", parent, owner, target,
                 "dir" if target else None, "Y"),
            )

        insert(recipient, "root", "root", "root")
        insert(recipient, "work", "Work", "dir", "root")
        insert(recipient, "personal", "Personal", "dir", "root")
        insert(recipient, "archive", "Archive", "dir", "root")
        insert(owner_a, "item", "Documents", "dir")
        insert(owner_a, "other", "Documents", "dir")
        insert(owner_b, "item", "Documents", "root")  # Include whole-drive/library root.
        shortcuts = [
            (owner_a, "item", "link-a", "work"),
            (owner_b, "item", "link-b", "personal"),  # Same item ID, different owner drive.
            (owner_a, "other", "link-c", "archive"),  # Same owner drive, different item ID.
        ]
        for owner, target, shortcut, parent in reversed(shortcuts) if reverse else shortcuts:
            insert(recipient, shortcut, "Documents", "remote", parent, owner, target)
        return conn, recipient, shortcuts

    def test_same_name_resolves_both_owner_identity_components(self):
        for account in ("personal", "business"):
            for reverse in (False, True):
                with self.subTest(account=account, reverse=reverse):
                    conn, recipient, shortcuts = self.fixture(account, reverse)
                    before = conn.total_changes
                    for owner, target, shortcut, parent in shortcuts:
                        rows = conn.execute(self.remote_sql, (owner, target)).fetchall()
                        self.assertEqual(len(rows), 1)
                        row = rows[0]
                        self.assertEqual((row["driveId"], row["id"], row["parentId"], row["name"]),
                                         (recipient, shortcut, parent, "Documents"))
                        self.assertEqual((row["remoteDriveId"], row["remoteId"]), (owner, target))
                        owner_row = conn.execute(self.id_sql, (owner, target)).fetchone()
                        self.assertIn(owner_row["type"], ("dir", "root"))
                    self.assertEqual(conn.total_changes, before)
                    self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_renamed_and_relocated_shortcut_retains_identity(self):
        for account in ("personal", "business"):
            with self.subTest(account=account):
                conn, recipient, shortcuts = self.fixture(account)
                owner, target, shortcut, _ = shortcuts[0]
                conn.execute("UPDATE item SET name=?,parentId=? WHERE driveId=? AND id=?",
                             ("Renamed", "archive", recipient, shortcut))
                row, = conn.execute(self.remote_sql, (owner, target)).fetchall()
                self.assertEqual((row["driveId"], row["id"], row["name"], row["parentId"]),
                                 (recipient, shortcut, "Renamed", "archive"))
                # The independently shared identically named folder is untouched.
                for other_owner, other_target, other_link, other_parent in shortcuts[1:]:
                    other, = conn.execute(self.remote_sql, (other_owner, other_target)).fetchall()
                    self.assertEqual((other["id"], other["name"], other["parentId"]),
                                     (other_link, "Documents", other_parent))

    def test_missing_wrong_type_and_duplicate_associations(self):
        for account in ("personal", "business"):
            with self.subTest(account=account):
                conn, recipient, shortcuts = self.fixture(account)
                owner, target, shortcut, _ = shortcuts[0]
                # Multiple shortcuts to the same owner item, even with different local names.
                conn.execute(
                    "INSERT INTO item (driveId,id,name,type,mtime,parentId,remoteDriveId,remoteId,remoteType) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (recipient, "second-link", "Alias", "remote", "2026-01-01T00:00:00Z",
                     "archive", owner, target, "dir"),
                )
                rows = conn.execute(self.remote_sql, (owner, target)).fetchall()
                self.assertEqual({row["id"] for row in rows}, {shortcut, "second-link"})
                # The production uniqueness gate must see both rows (never LIMIT 1).
                self.assertEqual(len(rows), 2)
                conn.execute("DELETE FROM item WHERE driveId=? AND id=?", (recipient, "second-link"))
                conn.execute("UPDATE item SET type='dir' WHERE driveId=? AND id=?", (recipient, shortcut))
                self.assertEqual(conn.execute(self.remote_sql, (owner, target)).fetchall(), [])
                conn.execute("DELETE FROM item WHERE driveId=? AND id=?", (recipient, shortcut))
                self.assertEqual(conn.execute(self.remote_sql, (owner, target)).fetchall(), [])
                # Missing owner tie despite an existing shortcut: checked independently.
                other_owner, other_target, other_link, _ = shortcuts[1]
                conn.execute("DELETE FROM item WHERE driveId=? AND id=?", (other_owner, other_target))
                self.assertEqual(len(conn.execute(self.remote_sql, (other_owner, other_target)).fetchall()), 1)
                self.assertIsNone(conn.execute(self.id_sql, (other_owner, other_target)).fetchone())

    def test_production_call_site_and_fail_closed_order(self):
        def compact(source):
            return re.sub(r"\s+", " ", re.sub(r"//[^\n]*", "", source))

        helper = compact(self.itemdb.split("bool selectRemoteTypeByRemoteDriveId(", 1)[1]
                         .split("bool idInLocalDatabase(", 1)[0])
        self.assertIn("bool requireUnique = false", helper)
        self.assertIn("p.bind(1, remoteDriveId); p.bind(2, remoteId);", helper)
        self.assertIn("if (requireUnique) { r.step(); if (!r.empty) return false; } item = candidate; return true;", helper)
        self.assertNotIn("selectByRemoteEntryByName", self.itemdb + self.sync)
        self.assertEqual(self.sync.count("fetchOneDriveDeltaAPIResponse(remoteItem, sharedFolderLogicalPath);"), 2)
        self.assertEqual(self.sync.count("sharedFolderLogicalPath = computeItemPath(remoteItem.driveId, remoteItem.id);"), 2)
        self.assertIn("fetchOneDriveDeltaAPIResponse();", self.sync)

        fetch = compact(self.sync.split("void fetchOneDriveDeltaAPIResponse(", 1)[1]
                        .split("private bool isPopulatedNativeDeltaFolder(", 1)[0])
        self.assertIn("string driveIdToQuery = sharedFolderShortcut.remoteDriveId;", fetch)
        self.assertIn("string itemIdToQuery = sharedFolderShortcut.remoteId;", fetch)
        gate = fetch.split("Item remoteEntryItem; Item ownerFolder;", 1)[1].split("forceExit();", 1)[0]
        for requirement in (
            "strip(driveIdToQuery).empty", "strip(itemIdToQuery).empty",
            'sharedFolderLogicalPath.empty || sharedFolderLogicalPath == "." || sharedFolderLogicalPath == "/"',
            "!itemDB.selectRemoteTypeByRemoteDriveId(driveIdToQuery, itemIdToQuery, remoteEntryItem, true)",
            "remoteEntryItem.driveId != sharedFolderShortcut.driveId",
            "remoteEntryItem.id != sharedFolderShortcut.id",
            "remoteEntryItem.name != sharedFolderName",
            "remoteEntryItem.parentId != sharedFolderShortcut.parentId",
            "!itemDB.selectById(driveIdToQuery, itemIdToQuery, ownerFolder)",
            "(ownerFolder.type != ItemType.dir && ownerFolder.type != ItemType.root)",
        ):
            self.assertIn(requirement, gate)
        self.assertLess(fetch.index("forceExit();"), fetch.index("driveIdToQuery = appConfig.defaultDriveId;"))
        self.assertIn("currentSharedFolderLogicalPath = sharedFolderLogicalPath;", fetch)
        self.assertIn("if (sharedFolderDeltaGeneration) { pathToQuery = currentSharedFolderLogicalPath; }", fetch)
        self.assertNotIn("pathToQuery = sharedFolderName", fetch)
        self.assertIn("generateDeltaResponse(pathToQuery, jsonItemsReceived, generatedDeltaItemsSubmittedForProcessing, generatedDeltaBatchesProcessed, responseBundleCount, driveIdToQuery, itemIdToQuery);", fetch)

        generated = compact(self.sync.split("void generateDeltaResponse(", 1)[1]
                            .split("void queryForChildren(", 1)[0])
        guard = "if (sharedFolderDeltaGeneration && (searchItem.driveId != expectedDriveId || searchItem.id != expectedItemId))"
        self.assertIn(guard, generated)
        self.assertLess(generated.index("searchItem.driveId = testProvidedDriveIdForLengthIssue(searchItem.driveId);"),
                        generated.index(guard))
        self.assertRegex(generated, re.escape(guard) + r' \{ [^}]*forceExit\(\); \}')
        self.assertLess(generated.index(guard), generated.index("itemDB.beginTransaction();"))
        self.assertLess(generated.index(guard), generated.index("downgradeGeneratedDeltaDatabaseSubtree("))
        self.assertLess(generated.index(guard), generated.index("processGeneratedDeltaJSONItemBounded("))


class SharedFolderDeltaIdentityCase(E2ETestCase):
    name = "Issue #4025 offline generated-delta shared-folder identity regression"
    description = "Validate composite owner identity, recipient shortcut and fail-closed generated-delta guards"

    def __init__(self, case_id: str):
        self.case_id = case_id

    def run(self, context):
        layout = self.prepare_case_layout(context, case_dir_name=self.case_id, ensure_refresh_token=False)
        stream = io.StringIO()
        result = unittest.TextTestRunner(stream=stream, verbosity=2).run(
            unittest.defaultTestLoader.loadTestsFromTestCase(SharedFolderDeltaIdentityRegression)
        )
        log = layout.log_dir / "shared-folder-delta-identity-regression.log"
        write_text_file(log, stream.getvalue())
        details = {"coverage_type": "offline-source-and-sqlite", "tests_run": result.testsRun,
                   "live_graph_validation": False}
        if not result.wasSuccessful() or result.testsRun != 4:
            return self.fail_result(reason="Offline generated-delta shared-folder identity regression failed; see test log",
                                    artifacts=[str(log)], details=details)
        return self.pass_result(artifacts=[str(log)], details=details)


if __name__ == "__main__":
    unittest.main()
