"""Issue #4026: offline D cache regression and persisted checkpoint identity."""
from __future__ import annotations

import io
import re
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

from framework.base import E2ETestCase
from framework.utils import write_text_file

REPO = Path(__file__).resolve().parents[3]


class DeltaLinkCacheIdentityRegression(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sync = (REPO / "src/sync.d").read_text()
        cls.itemdb = (REPO / "src/itemdb.d").read_text()

    def method(self, name):
        # The complete class method, including its real cache access and logging.
        return re.search(r"^\t(?:void|string) " + name + r"\(.*?^\t\}", self.sync, re.M | re.S).group(0)

    def test_d_cache_isolation(self):
        # The Fedora E2E workflows already install LDC. Compile the production
        # key, alias and helper bodies verbatim; stub only their external logging,
        # configuration and online drive-ID resolution dependencies.
        compiler = shutil.which("ldc2")
        self.assertIsNotNone(compiler, "TC0095 requires the existing E2E LDC compiler")
        source = r"""
import std.conv : to;
import std.datetime : Clock, SysTime;
import std.format : format;
import std.range : empty, padLeft;
import std.string : strip;
import std.uni : toLower;

struct ConfigStub {
    bool getValueBool(string key) { return false; }
}
ConfigStub appConfig;
bool debugLogging = true;
void addLogEntry(string message, string[] flags) {}
string getFunctionName(alias func)() { return "cache-test"; }
string generateAlphanumericString() { return ""; }
void displayFunctionProcessingStart(string name, string key) {}
void displayFunctionProcessingTime(string name, SysTime start, SysTime end, string key) {}
// Simulate Graph returning the same 15-character Personal ID.
string fetchRealOnlineDriveIdentifier(string driveId) { return driveId; }
"""
        source += re.search(r"^struct DeltaLinkKey \{.*?^\}", self.sync, re.M | re.S).group(0) + "\n"
        source += re.search(r"^\talias DeltaLinkInfo = .*?;", self.sync, re.M).group(0) + "\n"
        for name in ("cacheLatestDeltaLink", "getDeltaLinkFromCache",
                     "testProvidedDriveIdForLengthIssue", "transformToLowerCase"):
            source += self.method(name) + "\n"
        source += r"""
void checkScopes(string driveA, string driveB) {
    DeltaLinkInfo cache;
    assert(getDeltaLinkFromCache(cache, driveA, "item-A").empty);
    cacheLatestDeltaLink(cache, driveA, "item-A", "token-A");
    // A different item in a cached drive must miss, permitting DB fallback.
    assert(getDeltaLinkFromCache(cache, driveA, "item-B").empty);
    assert(getDeltaLinkFromCache(cache, driveB, "item-A").empty);
    cacheLatestDeltaLink(cache, driveA, "item-B", "token-B");
    cacheLatestDeltaLink(cache, driveB, "item-A", "token-C");
    assert(cache.length == 3);
    assert(getDeltaLinkFromCache(cache, driveA.idup, "item-A".idup) == "token-A");
    assert(getDeltaLinkFromCache(cache, driveA, "item-B") == "token-B");
    assert(getDeltaLinkFromCache(cache, driveB, "item-A") == "token-C");

    cacheLatestDeltaLink(cache, driveA, "item-A", "token-A2");
    assert(cache.length == 3);
    assert(getDeltaLinkFromCache(cache, driveA, "item-A") == "token-A2");
    assert(getDeltaLinkFromCache(cache, driveA, "item-B") == "token-B");
    assert(getDeltaLinkFromCache(cache, driveB, "item-A") == "token-C");
    assert(getDeltaLinkFromCache(cache, driveA, "item-a").empty);
    assert(getDeltaLinkFromCache(cache, driveB, "item-B").empty);

    // A new process has no in-memory checkpoint for any scope.
    DeltaLinkInfo restarted;
    assert(getDeltaLinkFromCache(restarted, driveA, "item-A").empty);
    assert(getDeltaLinkFromCache(restarted, driveA, "item-B").empty);
    assert(getDeltaLinkFromCache(restarted, driveB, "item-A").empty);
}

void main() {
    // Business/SharePoint IDs must remain case-sensitive.
    checkScopes("b!drive-A", "b!drive-a");
    // Exercise the existing Personal normalisation before cache use.
    auto personal = transformToLowerCase(testProvidedDriveIdForLengthIssue("24470056F5C3E43"));
    assert(personal == "024470056f5c3e43");
    checkScopes(personal, "124470056f5c3e43");
}
"""
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            driver = path / "delta_link_cache_test.d"
            binary = path / "delta_link_cache_test"
            driver.write_text(source)
            for command in ([compiler, "-of=" + str(binary), str(driver)], [str(binary)]):
                result = subprocess.run(command, cwd=path, text=True, capture_output=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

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

    def test_production_wiring_and_checkpoint_guards(self):
        def compact(source):
            return re.sub(r"\s+", " ", re.sub(r"//[^\n]*", "", source))

        fetch = compact(self.sync.split("void fetchOneDriveDeltaAPIResponse(", 1)[1])
        self.assertIn("currentDeltaLink = getDeltaLinkFromCache(deltaLinkInfo, driveIdToQuery, itemIdToQuery); "
                      "if (currentDeltaLink.empty) { databaseDeltaLink = itemDB.getDeltaLink(driveIdToQuery, itemIdToQuery);",
                      fetch)
        self.assertIn("if (!generatedSimulatedDeltaResponse) { if (appConfig.fullScanTrueUpRequired) {", fetch)
        self.assertIn("deltaLinkCache.driveId = driveIdToQuery; deltaLinkCache.itemId = itemIdToQuery; "
                      "deltaLinkCache.latestDeltaLink = currentDeltaLink;", fetch)
        self.assertEqual(self.sync.count("getDeltaLinkFromCache("), 2)
        self.assertEqual(self.sync.count("cacheLatestDeltaLink("), 2)

        commit = compact(self.sync.split("void processDownloadActivities(", 1)[1]
                         .split("void cacheLatestDeltaLink(", 1)[0])
        self.assertRegex(commit, r"if \(!exitHandlerTriggered\) \{ if \(!deltaLinkCache.latestDeltaLink.empty\) \{ "
                         r".*?itemDB\.setDeltaLink\(deltaLinkCache\.driveId, deltaLinkCache\.itemId, "
                         r"deltaLinkCache\.latestDeltaLink\); "
                         r"cacheLatestDeltaLink\(deltaLinkInfo, deltaLinkCache\.driveId, "
                         r"deltaLinkCache\.itemId, deltaLinkCache\.latestDeltaLink\); \} \}")
        self.assertIn('appConfig.defaultDriveId = transformToLowerCase(testProvidedDriveIdForLengthIssue(defaultOneDriveDriveDetails["id"].str));',
                      self.sync)


class TestCase0095DeltaLinkCacheIdentity(E2ETestCase):
    case_id = "0095"
    name = "deltaLink composite cache identity"
    description = "Validate exact-scope D cache access and persisted checkpoint isolation without Graph requests"

    def run(self, context):
        layout = self.prepare_case_layout(context, ensure_refresh_token=False)
        stream = io.StringIO()
        result = unittest.TextTestRunner(stream=stream, verbosity=2).run(
            unittest.defaultTestLoader.loadTestsFromTestCase(DeltaLinkCacheIdentityRegression)
        )
        log = layout.log_dir / "delta-link-cache-identity-regression.log"
        write_text_file(log, stream.getvalue())
        details = {"coverage_type": "offline-d-source-and-sqlite", "tests_run": result.testsRun,
                   "live_graph_validation": False}
        if not result.wasSuccessful() or result.testsRun != 3:
            return self.fail_result(reason="Offline deltaLink cache identity regression failed; see test log",
                                    artifacts=[str(log)], details=details)
        return self.pass_result(artifacts=[str(log)], details=details)


if __name__ == "__main__":
    unittest.main()
