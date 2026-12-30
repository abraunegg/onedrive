// What is this module called?
module itemdb;

// What does this module require to function?
import std.datetime;
import std.exception;
import std.path;
import std.string;
import std.stdio;
import std.algorithm.searching;
import core.stdc.stdlib;
import std.json;
import std.conv;
import std.traits : EnumMembers;
version (OnDemand) {
	import core.sync.mutex : Mutex;
	import std.utf : validate;
}

version (OnDemand) {
	// The listing cursor is private to the authenticated namespace session.
	// Row IDs are positioning tokens only, never remote identity.
	struct OnDemandListingCursor {
		private string path, rootDriveId, driveId, parentId, lastRowId, changes, dataVersion;
		private ulong vacuumGeneration;
		private bool active;
	}

	bool validOnDemandNamespacePath(const(char)[] path) {
		if (path.length == 0 || path.length > 4095 || path[0] != '/') {
			return false;
		}
		if (path == "/") {
			return true;
		}
		// Do not let malformed UTF-8 reach the existing database path resolver.
		// Use indexed bytes for component checks, avoiding implicit Unicode decoding.
		try {
			validate(path);
		} catch (Exception e) {
			return false;
		}
		size_t depth;
		size_t start = 1;
		for (size_t i = 1; i <= path.length; ++i) {
			if (i < path.length && path[i] == '\0') {
				return false;
			}
			if (i == path.length || path[i] == '/') {
				auto part = path[start .. i];
				if (part.length == 0 || part.length > 255 || part == "." || part == ".." || ++depth > 128) {
					return false;
				}
				start = i + 1;
			}
		}
		return true;
	}

	bool validOnDemandNamespaceChild(const(char)[] directory, const(char)[] name) {
		foreach (c; name) if (c == '/') return false;
		return name.length != 0 && validOnDemandNamespacePath(
			(directory == "/" ? "/" : directory ~ "/") ~ name);
	}
}

// What other modules that we have created do we need to import?
import sqlite;
import util;
import log;

enum ItemType {
	none,
	file,
	dir,
	remote,
	root,
	unknown
}

// Stable local file residency, independent of the existing syncStatus flag.
// Unknown is also the default for directories and unclassified file records.
enum HydrationState : int {
	unknown = 0,
	hydrated = 1,
	cloudOnly = 2
}

// Keep the physical item table column order in one place.
// buildItem() uses this mapping when validating and decoding SELECT * results,
// so a future schema change only needs the new column added here rather than
// updating scattered numeric indexes and hard-coded column counts.
private enum ItemDatabaseColumn : size_t {
	driveId,
	id,
	name,
	remoteName,
	type,
	eTag,
	cTag,
	mtime,
	parentId,
	quickXorHash,
	sha256Hash,
	remoteDriveId,
	remoteParentId,
	remoteId,
	remoteType,
	deltaLink,
	syncStatus,
	size,
	relocDriveId,
	relocParentId,
	hydrationState
}

// Derived from the actual enum members above; the enum contains only real database columns.
// Do not maintain a separate literal count.
private enum size_t itemDatabaseColumnCount = EnumMembers!ItemDatabaseColumn.length;

struct Item {
	string   driveId;
	string   id;
	string   name;
	string   remoteName;
	ItemType type;
	string   eTag;
	string   cTag;
	SysTime  mtime;
	string   parentId;
	string   quickXorHash;
	string   sha256Hash;
	string   remoteDriveId;
	string   remoteParentId;
	string   remoteId;
	ItemType remoteType;
	string   syncStatus;
	string   size;
	string   relocDriveId;
	string   relocParentId;
	HydrationState hydrationState = HydrationState.unknown;
}

// Minimal database projection used to walk a subtree for authoritative
// presence reconciliation. The caller retains only id; type is consumed
// immediately to determine whether recursion is required.
struct ChildItemIdentity {
	string   id;
	ItemType type;
}

// Construct an Item DB struct from a JSON driveItem
Item makeDatabaseItem(JSONValue driveItem) {
	
	Item item = {
		id: driveItem["id"].str,
		name: "name" in driveItem ? driveItem["name"].str : null, // name may be missing for deleted files in OneDrive Business
		eTag: "eTag" in driveItem ? driveItem["eTag"].str : null, // eTag is not returned for the root in OneDrive Business
		cTag: "cTag" in driveItem ? driveItem["cTag"].str : null, // cTag is missing in old files (and all folders in OneDrive Business)
		remoteName: "actualOnlineName" in driveItem ? driveItem["actualOnlineName"].str : null, // actualOnlineName is only used with OneDrive Business Shared Folders
	};

	// OneDrive API Change: https://github.com/OneDrive/onedrive-api-docs/issues/834
	// OneDrive no longer returns lastModifiedDateTime if the item is deleted by OneDrive
	if(isItemDeleted(driveItem)) {
		// Set mtime to SysTime(0)
		item.mtime = SysTime(0);
	} else {
		// Item is not in a deleted state. A live database item must only ever use a
		// timestamp supplied by Microsoft Graph fileSystemInfo. Do not manufacture a
		// replacement timestamp when the API omits or returns an invalid value.
		string lastModifiedTimestamp;
		if (!getFileSystemInfoLastModifiedDateTime(driveItem, item.mtime, lastModifiedTimestamp)) {
			string itemId = ("id" in driveItem) && (driveItem["id"].type == JSONType.string) ? driveItem["id"].str : "<unknown>";
			string itemName = ("name" in driveItem) && (driveItem["name"].type == JSONType.string) ? driveItem["name"].str : "<unknown>";

			if (lastModifiedTimestamp.empty) {
				addLogEntry("ERROR: Microsoft OneDrive API did not provide fileSystemInfo.lastModifiedDateTime for live item: " ~ itemName ~ " (" ~ itemId ~ ")");
			} else {
				addLogEntry("ERROR: Microsoft OneDrive API provided an invalid fileSystemInfo.lastModifiedDateTime for live item: " ~ itemName ~ " (" ~ itemId ~ "): " ~ lastModifiedTimestamp);
			}

			throw new Exception("Unable to construct database item without a valid Microsoft OneDrive fileSystemInfo.lastModifiedDateTime");
		}
	}
	
	// Set this item object type
	bool typeSet = false;
	if (isItemFile(driveItem)) {
		// 'file' object exists in the JSON
		if (debugLogging) {addLogEntry("Flagging database item.type as a file", ["debug"]);}
		typeSet = true;
		item.type = ItemType.file;
	}
	
	if (isItemFolder(driveItem)) {
		// 'folder' object exists in the JSON
		if (debugLogging) {addLogEntry("Flagging database item.type as a directory", ["debug"]);}
		typeSet = true;
		item.type = ItemType.dir;
	}
	
	if (isItemRemote(driveItem)) {
		// 'remote' object exists in the JSON
		if (debugLogging) {addLogEntry("Flagging database item.type as a remote", ["debug"]);}
		typeSet = true;
		item.type = ItemType.remote;
	}

	// root and remote items do not have parentReference
	if (!isItemRoot(driveItem) && ("parentReference" in driveItem) != null) {
		item.driveId = driveItem["parentReference"]["driveId"].str;
		if (hasParentReferenceId(driveItem)) {
			item.parentId = driveItem["parentReference"]["id"].str;
		}
	}
	
	// extract the file hash and file size
	if (isItemFile(driveItem) && ("hashes" in driveItem["file"])) {
		// Get file size
		if (hasFileSize(driveItem)) {
			item.size = to!string(driveItem["size"].integer);	
			// Get quickXorHash as default
			if ("quickXorHash" in driveItem["file"]["hashes"]) {
				item.quickXorHash = driveItem["file"]["hashes"]["quickXorHash"].str;
			} else {
				if (debugLogging) {addLogEntry("quickXorHash is missing from " ~ driveItem["id"].str, ["debug"]);}
			}
			
			// If quickXorHash is empty ..
			if (item.quickXorHash.empty) {
				// Is there a sha256Hash?
				if ("sha256Hash" in driveItem["file"]["hashes"]) {
					item.sha256Hash = driveItem["file"]["hashes"]["sha256Hash"].str;
				} else {
					if (debugLogging) {addLogEntry("sha256Hash is missing from " ~ driveItem["id"].str, ["debug"]);}
				}
			}
		} else {
			// So that we have at least a zero value here as the API provided no 'size' data for this file item
			item.size = "0";
		}
	}
	
	// Is the object a remote drive item - living on another driveId ?
	if (isItemRemote(driveItem)) {
		// Check and assign remoteDriveId
		if ("parentReference" in driveItem["remoteItem"] && "driveId" in driveItem["remoteItem"]["parentReference"]) {
			item.remoteDriveId = driveItem["remoteItem"]["parentReference"]["driveId"].str;
		}
		
		// Check and assign remoteParentId
		if ("parentReference" in driveItem["remoteItem"] && "id" in driveItem["remoteItem"]["parentReference"]) {
			item.remoteParentId = driveItem["remoteItem"]["parentReference"]["id"].str;
		}
		
		// Check and assign remoteId
		if ("id" in driveItem["remoteItem"]) {
			item.remoteId = driveItem["remoteItem"]["id"].str;
		}
		
		// Check and assign remoteType
		if ("file" in driveItem["remoteItem"].object) {
			item.remoteType = ItemType.file;
		} else {
			item.remoteType = ItemType.dir;
		}
	}
	
	// There are 4 operational modes that use generated /delta reconciliation:
	// - National Cloud Deployments do not support /delta as a query
	// - When using --single-directory
	// - When using --download-only --cleanup-local-files for an authoritative pass
	// - When scanning a Shared Folder
	//
	// A generated /delta response is built from the current /children inventory, not a
	// change history containing deletion tombstones. Compare it with the tracked DB
	// subtree to identify previously tracked items no longer in the applicable inventory.
	//
	// The syncStatus values used by this reconciliation are:
	// - Y: tracked baseline; set when making an item from online data.
	// - N: legacy unverified absence; not evidence of deletion (see issue #4001).
	// - D: confirmed absent from a completed generated reconciliation; eligible for
	//      normal deletion processing, subject to its existing safeguards.
	//
	// Do not persist provisional absence while enumerating /children. Native Full Scan
	// True Up and generated reconciliation share in-memory identity tracking, but only
	// generated reconciliation persists D for subsequent database consistency processing.
	item.syncStatus = "Y";

	// Return the created item
	return item;
}

final class ItemDatabase {
	// Increment when the stored item database schema or tracked-state semantics
	// require existing database state to be rebuilt.
	immutable int itemDatabaseVersion = 20;

	Database db;
	string insertItemStmt;
	string updateItemStmt;
	string updateItemIfChangedStmt;
	string deleteOrphanItemStmt;
	string selectItemByIdStmt;
	string selectItemByRemoteIdStmt;
	string selectItemByRemoteDriveIdStmt;
	string selectItemByParentIdStmt;
	string selectRemoteTypeByRemoteDriveIdStmt;
	string deleteItemByIdStmt;
	bool databaseInitialised = false;
	version (OnDemand) {
		// The recursive mutex implements Object.Monitor, retaining all existing
		// synchronized(databaseLock) semantics while permitting a tryLock.
		private Mutex databaseLock;
		private ulong namespaceVacuumGeneration;
	} else {
		private Object databaseLock;
	}
	private ulong databaseFailureCount;
	
	this(string filename, bool resyncRequested = false) {
		// Initialise the database monitor used to serialise all database access
		version (OnDemand) {
			databaseLock = new Mutex();
		} else {
			databaseLock = new Object();
		}
		
		db = Database(filename);
		int dbVersion;
		try {
			dbVersion = db.getVersion();
		} catch (SqliteException exception) {
			// An error was generated - what was the error?
			// - database is locked
			if (exception.msg == "database is locked" || exception.errorCode == 5) {
				addLogEntry();
				addLogEntry("ERROR: The 'onedrive' application is already running - please check system process list for active application instances" , ["info", "notify"]);
				addLogEntry(" - Use 'sudo ps aufxw | grep onedrive' to potentially determine active running process");
				addLogEntry();
			} else {
				// A different error .. detail the message, detail the actual SQLite Error Code to assist with troubleshooting
				addLogEntry();
				addLogEntry("ERROR: An internal database error occurred: " ~ exception.msg ~ " (SQLite Error Code: " ~ to!string(exception.errorCode) ~ ")");
				addLogEntry();
				
				// Give the user some additional information and pointers on this error
				// The below list is based on user issue / discussion reports since 2018
				switch (exception.errorCode) {
					case 7: // SQLITE_NOMEM
						addLogEntry("The operation could not be completed due to insufficient memory. Please close unnecessary applications to free up memory and try again.", ["info", "notify"]);
						break;
					case 10: // SQLITE_IOERR
						addLogEntry("A disk I/O error occurred. This could be due to issues with the storage medium (e.g., disk full, hardware failure, filesystem corruption).\nPlease check your disk's health using a disk utility tool, ensure there is enough free space, and check the filesystem for errors.", ["info", "notify"]);
						break;
					case 11: // SQLITE_CORRUPT
						addLogEntry("The database file appears to be corrupt. This could be due to incomplete or failed writes, hardware issues, or unexpected interruptions during database operations.\nPlease perform a --resync operation.", ["info", "notify"]);
						break;
					case 14: // SQLITE_CANTOPEN
						addLogEntry("The database file could not be opened. Please check that the database file exists, has the correct permissions, and is not being blocked by another process or security software.", ["info", "notify"]);
						break;
					case 26: // SQLITE_NOTADB
						addLogEntry("The database file that attempted to be opened does not appear to be a valid SQLite database, or it may have been corrupted to a point where it's no longer recognisable.\nPlease check your application configuration directory and/or perform a --resync operation.", ["info", "notify"]);
						break;
					default:
						addLogEntry("An unexpected error occurred. Please consult the application documentation or request support to resolve this issue.", ["info", "notify"]);
						break;
				}
				// Blank line before exit
				addLogEntry();
			}
			return;
		}
		
		if (dbVersion == 0) {
			createTable();
		} else if (dbVersion != itemDatabaseVersion) {
			addLogEntry("The item database is incompatible, re-creating database table structures");
			db.dropTableIfExists("item");  // Check and drop table if it exists
			createTable();
		}

		// The database version is now compatible with this application version.
		// Validate the physical item table before preparing or executing any normal
		// synchronisation queries. PRAGMA user_version alone does not prove that
		// the table has the column names and positions buildItem() expects.
		//
		// When --resync has been explicitly requested, main.d opens the existing
		// database here only to confirm exclusive access before deleting it. In that
		// specific path the database contents are about to be discarded, so physical
		// schema validation must not prevent the requested recovery operation.
		if (!resyncRequested) {
			string schemaMismatchReason;
			if (!validateItemDatabaseShape(schemaMismatchReason)) {
				addLogEntry();
				addLogEntry("FATAL: The local item database schema does not match the schema expected by this version of the application.", ["info", "notify"]);
				addLogEntry("Database schema mismatch: " ~ schemaMismatchReason);
				addLogEntry("A --resync is required to rebuild the local item database.");
				addLogEntry("Re-run the client with '--resync' appended to your normal '--sync' or '--monitor' command.");
				addLogEntry();
				forceExit(EXIT_RESYNC_REQUIRED);
			}
		} else {
			if (debugLogging) {addLogEntry("Skipping physical item database schema validation because --resync has been requested", ["debug"]);}
		}
		
		// What is the threadsafe value
		auto threadsafeValue = db.getThreadsafeValue();
		if (debugLogging) {addLogEntry("SQLite Threadsafe database value: " ~ to!string(threadsafeValue), ["debug"]);}
		
		try {
			// Set the enforcement of foreign key constraints.
			// https://www.sqlite.org/pragma.html#pragma_foreign_keys
			// PRAGMA foreign_keys = boolean;
			db.exec("PRAGMA foreign_keys = TRUE;");
			// Set the recursive trigger capability
			// https://www.sqlite.org/pragma.html#pragma_recursive_triggers
			// PRAGMA recursive_triggers = boolean;
			db.exec("PRAGMA recursive_triggers = TRUE;");
			// Set the journal mode for databases associated with the current connection
			// https://www.sqlite.org/pragma.html#pragma_journal_mode
			db.exec("PRAGMA journal_mode = WAL;");
			// Only checkpoint if WAL grows past a certain size
			db.exec("PRAGMA wal_autocheckpoint = 1000;");
			// Automatic indexing is enabled by default as of version 3.7.17
			// https://www.sqlite.org/pragma.html#pragma_automatic_index 
			// PRAGMA automatic_index = boolean;
			db.exec("PRAGMA automatic_index = FALSE;");
			// Tell SQLite to store temporary tables in memory. This will speed up many read operations that rely on temporary tables, indices, and views.
			// https://www.sqlite.org/pragma.html#pragma_temp_store
			db.exec("PRAGMA temp_store = MEMORY;");
			// Tell SQlite to cleanup database table size
			// https://www.sqlite.org/pragma.html#pragma_auto_vacuum
			// PRAGMA schema.auto_vacuum = 0 | NONE | 1 | FULL | 2 | INCREMENTAL;
			db.exec("PRAGMA auto_vacuum = FULL;");
			// This pragma sets or queries the database connection locking-mode. The locking-mode is either NORMAL or EXCLUSIVE.
			// https://www.sqlite.org/pragma.html#pragma_locking_mode
			// PRAGMA schema.locking_mode = NORMAL | EXCLUSIVE
			db.exec("PRAGMA locking_mode = EXCLUSIVE;");
			// The synchronous setting determines how carefully SQLite writes data to disk, balancing between performance and data safety.
			// https://sqlite.org/pragma.html#pragma_synchronous
			// PRAGMA synchronous = 0 | OFF | 1 | NORMAL | 2 | FULL | 3 | EXTRA;
			db.exec("PRAGMA synchronous=FULL;"); // Leave this as FULL, this is the sqlite default, ensure this is set to FULL
		} catch (SqliteException exception) {
			detailSQLErrorMessage(exception);
		} 
		
		insertItemStmt = "
			INSERT OR REPLACE INTO item (driveId, id, name, remoteName, type, eTag, cTag, mtime, parentId, quickXorHash, sha256Hash, remoteDriveId, remoteParentId, remoteId, remoteType, syncStatus, size, relocDriveId, relocParentId, hydrationState)
			VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15, ?16, ?17, ?18, ?19, ?20)
		";
		// Graph metadata does not establish local residency. An incoming unknown
		// state preserves an existing record's residency; explicit states update it.
		updateItemStmt = "
			UPDATE item
			SET name = ?3, remoteName = ?4, type = ?5, eTag = ?6, cTag = ?7, mtime = ?8, parentId = ?9, quickXorHash = ?10, sha256Hash = ?11, remoteDriveId = ?12, remoteParentId = ?13, remoteId = ?14, remoteType = ?15, syncStatus = ?16, size = ?17, relocDriveId = ?18, relocParentId = ?19, hydrationState = CASE WHEN ?20 = '0' THEN hydrationState ELSE ?20 END
			WHERE driveId = ?1 AND id = ?2
		";
		// Variant of updateItemStmt that leaves the record untouched when every stored column already holds the supplied value.
		// https://github.com/abraunegg/onedrive/issues/3937
		//
		// Generated /delta responses (Shared Folders, --single-directory, National Cloud Deployments and
		// --download-only --cleanup-local-files) upsert every existing item on every pass, even when nothing
		// has changed online. An unconditional UPDATE still writes the table row and maintains the secondary indexes
		// holding that record, which results in a large volume of database and WAL writes on every pass.
		//
		// 'IS' is used rather than '=' so that NULL values compare as equal. When every column already matches,
		// the statement affects no rows. This statement is only used where explicitly requested by the caller
		// (see upsert()), so all other callers keep the unconditional update.
		updateItemIfChangedStmt = "
			UPDATE item
			SET name = ?3, remoteName = ?4, type = ?5, eTag = ?6, cTag = ?7, mtime = ?8, parentId = ?9, quickXorHash = ?10, sha256Hash = ?11, remoteDriveId = ?12, remoteParentId = ?13, remoteId = ?14, remoteType = ?15, syncStatus = ?16, size = ?17, relocDriveId = ?18, relocParentId = ?19, hydrationState = CASE WHEN ?20 = '0' THEN hydrationState ELSE ?20 END
			WHERE driveId = ?1 AND id = ?2
			AND NOT (name IS ?3 AND remoteName IS ?4 AND type IS ?5 AND eTag IS ?6 AND cTag IS ?7 AND mtime IS ?8 AND parentId IS ?9 AND quickXorHash IS ?10 AND sha256Hash IS ?11 AND remoteDriveId IS ?12 AND remoteParentId IS ?13 AND remoteId IS ?14 AND remoteType IS ?15 AND syncStatus IS ?16 AND size IS ?17 AND relocDriveId IS ?18 AND relocParentId IS ?19 AND hydrationState IS (CASE WHEN ?20 = '0' THEN hydrationState ELSE ?20 END))
		";
		deleteOrphanItemStmt = "
			DELETE FROM item
			WHERE driveId = ?1 AND parentId = ?2 AND name = ?3
		";
		selectItemByIdStmt = "
			SELECT *
			FROM item
			WHERE driveId = ?1 AND id = ?2
		";
		selectItemByRemoteIdStmt = "
			SELECT *
			FROM item
			WHERE remoteDriveId = ?1 AND remoteId = ?2
		";
		selectItemByRemoteDriveIdStmt = "
			SELECT *
			FROM item
			WHERE remoteDriveId = ?1
		";
		selectRemoteTypeByRemoteDriveIdStmt = "
			SELECT *
			FROM item
			WHERE type = 'remote'
			AND remoteDriveId = ?1 AND remoteId = ?2
		";
		selectItemByParentIdStmt = "SELECT * FROM item WHERE driveId = ? AND parentId = ?";
		deleteItemByIdStmt = "DELETE FROM item WHERE driveId = ? AND id = ?";
		
		// flag that the database is accessible and we have control
		databaseInitialised = true;
	}
	
	~this() {
		closeDatabaseFile();
	}
	
	bool isDatabaseInitialised() {
		return databaseInitialised;
	}
	
	void closeDatabaseFile() {
		if (databaseInitialised) {
			db.close();
		}
		databaseInitialised = false;
	}

	// Validate that the physical SQLite item table matches the column contract
	// used by ItemDatabaseColumn and buildItem(). This is intentionally performed
	// once at database initialisation so there is no per-query runtime overhead.
	private bool validateItemDatabaseShape(out string mismatchReason) {
		auto statement = db.prepare("PRAGMA table_info(item)");
		scope(exit) statement.finalise();

		try {
			auto result = statement.exec();

			static foreach (index; 0 .. itemDatabaseColumnCount) {
				// static foreach expands each iteration into the surrounding scope.
				// Add an explicit nested scope so per-column declarations remain local
				// to that generated iteration.
				{
					enum expectedColumnName = __traits(identifier, EnumMembers!ItemDatabaseColumn[index]);
					enum size_t expectedColumnPosition = cast(size_t) EnumMembers!ItemDatabaseColumn[index];

					if (result.empty) {
						mismatchReason = "Missing database column at position " ~ to!string(expectedColumnPosition) ~
							"; expected '" ~ expectedColumnName ~ "'";
						return false;
					}

					auto schemaRow = result.front;
					// PRAGMA table_info() returns: cid, name, type, notnull, dflt_value, pk.
					// Only cid and name are required here to prove the positional mapping
					// used by SELECT * and buildItem().
					if (schemaRow.length < 2) {
						mismatchReason = "Unable to read item table schema metadata";
						return false;
					}

					if (schemaRow[0] != to!string(expectedColumnPosition)) {
						mismatchReason = "Database column position mismatch for '" ~ expectedColumnName ~
							"': expected " ~ to!string(expectedColumnPosition) ~ ", found " ~ schemaRow[0].idup;
						return false;
					}

					if (schemaRow[1] != expectedColumnName) {
						mismatchReason = "Database column mismatch at position " ~ to!string(expectedColumnPosition) ~
							": expected '" ~ expectedColumnName ~ "', found '" ~ schemaRow[1].idup ~ "'";
						return false;
					}

					result.step();
				}
			}

			// All expected columns were consumed. Any remaining row means the physical
			// table contains an additional column that this application does not know.
			if (!result.empty) {
				auto schemaRow = result.front;
				string extraColumnName = schemaRow.length >= 2 ? schemaRow[1].idup : "<unknown>";
				mismatchReason = "Unexpected additional database column at position " ~
					to!string(itemDatabaseColumnCount) ~ ": '" ~ extraColumnName ~ "'";
				return false;
			}

			return true;
		} catch (SqliteException exception) {
			mismatchReason = "Unable to inspect item table schema: " ~ exception.msg;
			return false;
		}
	}

	void createTable() {
		db.exec("CREATE TABLE item (
				driveId          TEXT NOT NULL,
				id               TEXT NOT NULL,
				name             TEXT NOT NULL,
				remoteName       TEXT,
				type             TEXT NOT NULL,
				eTag             TEXT,
				cTag             TEXT,
				mtime            TEXT NOT NULL,
				parentId         TEXT,
				quickXorHash     TEXT,
				sha256Hash       TEXT,
				remoteDriveId    TEXT,
				remoteParentId   TEXT,
				remoteId         TEXT,
				remoteType       TEXT,
				deltaLink        TEXT,
				syncStatus       TEXT,
				size             TEXT,
				relocDriveId     TEXT,
				relocParentId    TEXT,
				hydrationState   INTEGER NOT NULL DEFAULT 0 CHECK (hydrationState IN (0, 1, 2)),
				PRIMARY KEY (driveId, id),
				FOREIGN KEY (driveId, parentId)
				REFERENCES item (driveId, id)
				ON DELETE CASCADE
				ON UPDATE RESTRICT
			)");
		db.exec("CREATE INDEX name_idx ON item (name)");
		db.exec("CREATE INDEX remote_idx ON item (remoteDriveId, remoteId)");
		db.exec("CREATE INDEX item_children_idx ON item (driveId, parentId)");
		db.exec("CREATE INDEX selectByPath_idx ON item (name, driveId, parentId)");
		db.setVersion(itemDatabaseVersion);
	}
	
	// Snapshot this counter before generated enumeration, then compare it after JSON
	// processing. Some database operations report errors without throwing to the caller;
	// any recorded failure during the pass must prevent new absence confirmation.
	ulong getDatabaseFailureCount() {
		synchronized(databaseLock) { return databaseFailureCount; }
	}

	void detailSQLErrorMessage(SqliteException exception) {
		synchronized(databaseLock) { databaseFailureCount++; }
		addLogEntry();
		addLogEntry("A database statement execution error occurred: " ~ exception.msg);
		addLogEntry();
		
		switch (exception.errorCode) {
			case 7:   // SQLITE_FULL
			case 8:   // SQLITE_READONLY
			case 10:  // SQLITE_SCHEMA
			case 11:  // SQLITE_CORRUPT
			case 17:  // SQLITE_IOERR
			case 21:  // SQLITE_NOMEM
			case 22:  // SQLITE_MISUSE
			case 26:  // SQLITE_NOTADB
			case 27:  // SQLITE_CANTOPEN
				addLogEntry("Fatal SQLite error encountered. Error code: " ~ to!string(exception.errorCode), ["info", "notify"]);
				addLogEntry();
				// Must exit here
				forceExit();
				// This line is needed, even though the application technically never gets here ..
				// -	Error: switch case fallthrough - use 'goto default;' if intended
				goto default;
			default:
				addLogEntry("Please restart the application with --resync to potentially fix any local database issues.");
				// Handle non-fatal errors or continue execution
				break;
		}
	}
	
	void insert(const ref Item item) {
		synchronized(databaseLock) {
			auto p = db.prepare(insertItemStmt);
			scope(exit) p.finalise(); // Ensure that the prepared statement is finalised after execution.
			try {
				bindItem(item, p);
				p.exec();
			} catch (SqliteException exception) {
				detailSQLErrorMessage(exception);
			}
		}
	}

	void update(const ref Item item) {
		synchronized(databaseLock) {
			auto p = db.prepare(updateItemStmt);
			scope(exit) p.finalise(); // Ensure that the prepared statement is finalised after execution.
			try {
				bindItem(item, p);
				p.exec();
			} catch (SqliteException exception) {
				detailSQLErrorMessage(exception);
			}
		}
	}

	void dump_open_statements() {
		synchronized(databaseLock) {
			db.dump_open_statements();
		}
	}

	int db_checkpoint() {
		synchronized(databaseLock) {
			return db.db_checkpoint();
		}
	}

	// When 'skipIfUnchanged' is true, an existing record is only written when at least one stored column differs from the supplied item
	// https://github.com/abraunegg/onedrive/issues/3937
	void upsert(const ref Item item, bool skipIfUnchanged = false) {
		synchronized(databaseLock) {
			Statement selectStmt = db.prepare("SELECT COUNT(*) FROM item WHERE driveId = ? AND id = ?");
			Statement selectParentalStmt = db.prepare("SELECT COUNT(*) FROM item WHERE driveId = ? AND parentId = ? AND name = ?");
			Statement executionStmt = Statement.init;  // Initialise executionStmt to avoid uninitialised variable usage
			
			scope(exit) {
				selectStmt.finalise();
				selectParentalStmt.finalise();
				executionStmt.finalise();
			}
			
			try {
				if (debugLogging) {
					addLogEntry("Attempting upsert for item: driveId='" ~ item.driveId ~ "', id='" ~ item.id ~ "', parentId='" ~ item.parentId ~ "', name='" ~ item.name ~ "'", ["debug"]);
				}
				
				selectStmt.bind(1, item.driveId);
				selectStmt.bind(2, item.id);
				auto result = selectStmt.exec();
				size_t count = result.front[0].to!size_t;
				
				// If the existing 'driveId' and 'id' are in the DB, then this is a record to update
				if (count == 0) {
					// Item with id not found, check for orphaned entry by parentId and name
					// - If the user has deleted and recreated the folder online with the same name, whilst we may have an existing entry, this will have the old 'id'
					selectParentalStmt.bind(1, item.driveId);
					selectParentalStmt.bind(2, item.parentId);
					selectParentalStmt.bind(3, item.name);
					auto orphanResult = selectParentalStmt.exec();
					size_t orphanCount = orphanResult.front[0].to!size_t;

					// Were orphans found?
					if (orphanCount == 0) {
						// No match on name+parentId either — new insert
						if (debugLogging) {
							addLogEntry("Inserting new item: driveId='" ~ item.driveId ~ "', id='" ~ item.id ~ "', parentId='" ~ item.parentId ~ "', name='" ~ item.name ~ "'", ["debug"]);
						}
						executionStmt = db.prepare(insertItemStmt);
					} else {
						// Orphans found
						if (debugLogging) {
							addLogEntry("Orphan lookup: count=" ~ to!string(orphanCount) ~ " for driveId='" ~ item.driveId ~ "', parentId='" ~ item.parentId ~ "', name='" ~ item.name ~ "'", ["debug"]);
							addLogEntry("Orphaned DB Entry - deleting old entry for name='" ~ item.name ~ "' and parentId='" ~ item.parentId ~ "'", ["debug"]);
						}
					
						// Orphan exists, delete it first
						auto deleteOrphan = db.prepare(deleteOrphanItemStmt);
						deleteOrphan.bind(1, item.driveId);
						deleteOrphan.bind(2, item.parentId);
						deleteOrphan.bind(3, item.name);
						deleteOrphan.exec();
						deleteOrphan.finalise();

						if (debugLogging) {
							addLogEntry("Deleted orphaned entry — now inserting new item: id='" ~ item.id ~ "', parentId='" ~ item.parentId ~ "', name='" ~ item.name ~ "'", ["debug"]);
						}
						executionStmt = db.prepare(insertItemStmt);
					}
				} else {
					// Found by ID — perform update
					if (debugLogging) {
						addLogEntry("Updating existing DB record: id='" ~ item.id ~ "', parentId='" ~ item.parentId ~ "', name='" ~ item.name ~ "'", ["debug"]);
					}
					executionStmt = db.prepare(skipIfUnchanged ? updateItemIfChangedStmt : updateItemStmt);
				}

				bindItem(item, executionStmt);
				executionStmt.exec();
			} catch (SqliteException exception) {
				// Handle errors appropriately
				detailSQLErrorMessage(exception);
			}
		}
	}

	// Classify only the exact file version that was inspected. Do not rewrite
	// Graph metadata, syncStatus or deltaLink, or change a known residency state.
	void markHydratedIfCurrent(const ref Item item) {
		if (item.hydrationState != HydrationState.unknown) return;
		if (item.type != ItemType.file && !(item.type == ItemType.remote && item.remoteType == ItemType.file)) return;
		synchronized(databaseLock) {
			try {
				auto stmt = db.prepare("UPDATE item SET hydrationState = 1 WHERE driveId = ?1 AND id = ?2 AND hydrationState = 0 AND (type = 'file' OR (type = 'remote' AND remoteType = 'file')) AND name IS ?3 AND COALESCE(parentId, '') = COALESCE(?4, '') AND COALESCE(eTag, '') = COALESCE(?5, '') AND COALESCE(size, '') = COALESCE(?6, '') AND COALESCE(quickXorHash, '') = COALESCE(?7, '') AND COALESCE(sha256Hash, '') = COALESCE(?8, '')");
				scope(exit) stmt.finalise();
				stmt.bind(1, item.driveId);
				stmt.bind(2, item.id);
				stmt.bind(3, item.name);
				stmt.bind(4, item.parentId);
				stmt.bind(5, item.eTag);
				stmt.bind(6, item.size);
				stmt.bind(7, item.quickXorHash);
				stmt.bind(8, item.sha256Hash);
				stmt.exec();
			} catch (SqliteException exception) {
				detailSQLErrorMessage(exception);
			}
		}
	}

	// Select only the fields required to enumerate the identity of a database
	// subtree. Avoid SELECT * and buildItem() when authoritative reconciliation
	// only needs to know which historical item IDs must be observed online.
	ChildItemIdentity[] selectChildItemIdentities(const(char)[] driveId, const(char)[] id) {
		synchronized(databaseLock) {
			ChildItemIdentity[] items;
			auto stmt = db.prepare("SELECT id, type FROM item WHERE driveId = ?1 AND parentId = ?2");
			scope(exit) stmt.finalise();

			try {
				stmt.bind(1, driveId);
				stmt.bind(2, id);
				auto res = stmt.exec();

				while (!res.empty) {
					auto dbRow = res.front;
					ChildItemIdentity item = {
						id: dbRow[0].dup,
					};

					switch (dbRow[1]) {
						case "file":   item.type = ItemType.file;   break;
						case "dir":    item.type = ItemType.dir;    break;
						case "remote": item.type = ItemType.remote; break;
						case "root":   item.type = ItemType.root;   break;
						default: assert(0, "Invalid item type");
					}

					items ~= item;
					res.step();
				}
			} catch (SqliteException exception) {
				detailSQLErrorMessage(exception);
				items = [];
			}

			return items;
		}
	}

	Item[] selectChildren(const(char)[] driveId, const(char)[] id) {
		synchronized(databaseLock) {
			Item[] items;
			auto p = db.prepare(selectItemByParentIdStmt);
			scope(exit) p.finalise(); // Ensure that the prepared statement is finalised after execution.
			
			try {
				p.bind(1, driveId);
				p.bind(2, id);
				auto res = p.exec();
				
				while (!res.empty) {
					items ~= buildItem(res);
					res.step();
				}
				return items;
			} catch (SqliteException exception) {
				// Handle errors appropriately
				detailSQLErrorMessage(exception);
				items = [];
				return items; // Return an empty array on error
			}
		}
	}

	bool selectById(const(char)[] driveId, const(char)[] id, out Item item) {
		synchronized(databaseLock) {
			auto p = db.prepare(selectItemByIdStmt);
			scope(exit) p.finalise(); // Ensure that the prepared statement is finalised after execution.
			
			try {
				p.bind(1, driveId);
				p.bind(2, id);
				auto r = p.exec();
				if (!r.empty) {
					item = buildItem(r);
					return true;
				}
			} catch (SqliteException exception) {
				// Handle the error appropriately
				detailSQLErrorMessage(exception);
			}

			return false;
		}
	}

	bool selectByRemoteId(const(char)[] remoteDriveId, const(char)[] remoteId, out Item item) {
		synchronized(databaseLock) {
			auto p = db.prepare(selectItemByRemoteIdStmt);
			scope(exit) p.finalise(); // Ensure that the prepared statement is finalised after execution.
			try {
				p.bind(1, remoteDriveId);
				p.bind(2, remoteId);
				auto r = p.exec();
				if (!r.empty) {
					item = buildItem(r);
					return true;
				}
			} catch (SqliteException exception) {
				// Handle the error appropriately
				detailSQLErrorMessage(exception);
			}

			return false;
		}
	}
	
	// This should return the 'remote' DB entry for a given remote drive id
	bool selectByRemoteDriveId(const(char)[] remoteDriveId, out Item item) {
		synchronized(databaseLock) {
			auto p = db.prepare(selectItemByRemoteDriveIdStmt);
			scope(exit) p.finalise(); // Ensure that the prepared statement is finalised after execution.
			try {
				p.bind(1, remoteDriveId);
				auto r = p.exec();
				if (!r.empty) {
					item = buildItem(r);
					return true;
				}
			} catch (SqliteException exception) {
				// Handle the error appropriately
				detailSQLErrorMessage(exception);
			}
			return false;
		}
	}
	
	// This should return the 'remote' DB entry for the given 'remoteDriveId' and 'remoteId'.
	// Generated delta requires a unique shortcut: the owner's subtree is stored only once.
	// Keep the existing first-match behaviour for other callers.
	bool selectRemoteTypeByRemoteDriveId(const(char)[] remoteDriveId, const(char)[] remoteId, out Item item, bool requireUnique = false) {
		synchronized(databaseLock) {
			auto p = db.prepare(selectRemoteTypeByRemoteDriveIdStmt);
			scope(exit) p.finalise(); // Ensure that the prepared statement is finalised after execution.
			try {
				p.bind(1, remoteDriveId);
				p.bind(2, remoteId);
				auto r = p.exec();
				if (!r.empty) {
					Item candidate = buildItem(r);
					if (requireUnique) {
						r.step();
						if (!r.empty) return false;
					}
					item = candidate;
					return true;
				}
			} catch (SqliteException exception) {
				// Handle the error appropriately
				detailSQLErrorMessage(exception);
			}
			return false;
		}
	}

	// returns true if an item id is in the database
	bool idInLocalDatabase(const(string) driveId, const(string) id) {
		synchronized(databaseLock) {
			// Existence checks do not need to materialise a full Item row.
			auto p = db.prepare("SELECT 1 FROM item WHERE driveId = ?1 AND id = ?2 LIMIT 1");
			scope(exit) p.finalise(); // Ensure that the prepared statement is finalised after execution.
			try {
				p.bind(1, driveId);
				p.bind(2, id);
				auto r = p.exec();
				return !r.empty;
			} catch (SqliteException exception) {
				// Handle the error appropriately
				detailSQLErrorMessage(exception);
				return false;
			}
		}
	}

	// returns the item with the given path
	// the path is relative to the sync directory ex: "./Music/file_name.mp3"
	bool selectByPath(const(char)[] path, string rootDriveId, out Item item) {
		synchronized(databaseLock) {
			Item currItem = { driveId: rootDriveId };
			
			// Issue https://github.com/abraunegg/onedrive/issues/578
			path = "root/" ~ (startsWith(path, "./") || path == "." ? path.chompPrefix(".") : path);
			
			auto s = db.prepare("SELECT * FROM item WHERE name = ?1 AND driveId IS ?2 AND parentId IS ?3");
			scope(exit) s.finalise(); // Ensure that the prepared statement is finalised after execution.

			try {
				foreach (name; pathSplitter(path)) {
					s.bind(1, name);
					s.bind(2, currItem.driveId);
					s.bind(3, currItem.id);
					auto r = s.exec();
					if (r.empty) return false;
					currItem = buildItem(r);
					
					// If the item is of type remote, substitute it with the child
					if (currItem.type == ItemType.remote) {
						if (debugLogging) {addLogEntry("Record is a Remote Object: " ~ to!string(currItem), ["debug"]);}
						Item child;
						if (selectById(currItem.remoteDriveId, currItem.remoteId, child)) {
							assert(child.type != ItemType.remote, "The type of the child cannot be remote");
							currItem = child;
							if (debugLogging) {addLogEntry("Selecting Record that is NOT Remote Object: " ~ to!string(currItem), ["debug"]);}
						}
					}
				}
				item = currItem;
				return true;
			} catch (SqliteException exception) {
				// Handle the error appropriately
				detailSQLErrorMessage(exception);
				return false;
			}
		}
	}

	// Fail closed if a database containing cloud-only records is opened for conventional sync.
	bool hasCloudOnlyRecords() {
		synchronized(databaseLock) {
			auto query = db.prepare("SELECT 1 FROM item WHERE hydrationState = 2 LIMIT 1");
			scope(exit) query.finalise();
			auto rows = query.execStrictRead();
			return !rows.empty;
		}
	}

	version (OnDemand) {
		// Resolve the namespace path, following shared-folder shortcuts in the same
		// manner as selectByPath(). Unlike selectByPath, a query failure cannot
		// masquerade as an absent item.
		private bool resolveNamespaceItem(string path, string rootDriveId, out Item item) {
			Item current = { driveId: rootDriveId };
			string relativePath = "root/" ~ (startsWith(path, "./") || path == "." ? path.chompPrefix(".") : path);
			auto query = db.prepare("SELECT * FROM item WHERE name = ?1 AND driveId IS ?2 AND parentId IS ?3 LIMIT 2");
			scope(exit) query.finalise();
			foreach (name; pathSplitter(relativePath)) {
				if (!current.id.empty && current.type != ItemType.dir && current.type != ItemType.root) {
					return false;
				}
				query.bind(1, name);
				query.bind(2, current.driveId);
				query.bind(3, current.id);
				auto rows = query.execStrictRead();
				if (rows.empty) {
					return false;
				}
				current = buildItem(rows);
				rows.step();
				if (!rows.empty) {
					throw new Exception("Ambiguous on-demand namespace identity");
				}
				if (current.type == ItemType.remote) {
					if (current.remoteDriveId.length == 0 || current.remoteId.length == 0) {
						return false;
					}
					Item child;
					if (!selectById(current.remoteDriveId, current.remoteId, child)) {
						return false;
					}
					if (child.type == ItemType.remote) {
						return false;
					}
					current = child;
				}
			}
			item = current;
			return true;
		}

		string lookupOnDemandMetadata(string path, string rootDriveId) {
			if (!databaseLock.tryLock()) {
				return `{"status":"busy"}`;
			}
			scope(exit) databaseLock.unlock();
			if (!databaseInitialised || db.inTransaction()) {
				return `{"status":"busy"}`;
			}
			Item item;
			if (!resolveNamespaceItem(path, rootDriveId, item)) {
				return `{"status":"not_found"}`;
			}
			return JSONValue([
				"status": JSONValue("ok"),
				"driveId": JSONValue(item.driveId),
				"id": JSONValue(item.id),
				"parentId": JSONValue(item.parentId),
				"name": JSONValue(item.name),
				"type": JSONValue(to!string(item.type)),
				"remoteType": JSONValue(to!string(item.remoteType)),
				"mtime": JSONValue(item.mtime.toISOExtString()),
				"mtimeSeconds": JSONValue(item.mtime.toUnixTime()),
				"size": JSONValue(item.size),
				"hydrationState": JSONValue(cast(int) item.hydrationState)
			]).toString();
		}

		// SQLite's connection is shared with the sync engine and exclusively locked.
		// total_changes() detects even rolled-back writes conservatively; data_version
		// additionally detects commits by other connections on SQLite that exposes it.
		private string namespaceRevision(string sql) {
			auto statement = db.prepare(sql);
			scope(exit) statement.finalise();
			auto rows = statement.execStrictRead();
			return rows.empty ? null : rows.front[0].idup;
		}

		// A bounded page releases the database lock before any IPC wait. Reject a
		// changed revision rather than emitting an inconsistent successful listing.
		string listOnDemandChildren(string path, string rootDriveId, ref OnDemandListingCursor cursor,
			bool continuation, size_t byteBudget) {
			if (!databaseLock.tryLock()) {
				cursor = OnDemandListingCursor.init;
				return `{"status":"busy"}`;
			}
			scope(exit) databaseLock.unlock();
			bool keepCursor = false;
			scope(exit) { if (!keepCursor) cursor = OnDemandListingCursor.init; }
			if (!databaseInitialised || db.inTransaction()) return `{"status":"busy"}`;
			auto changes = namespaceRevision("SELECT total_changes()");
			auto dataVersion = namespaceRevision("PRAGMA data_version");
			if (changes.empty) return `{"status":"unavailable"}`;
			if (continuation) {
				if (!cursor.active || cursor.path != path || cursor.rootDriveId != rootDriveId) return `{"status":"busy"}`;
				if (cursor.changes != changes || cursor.dataVersion != dataVersion ||
					cursor.vacuumGeneration != namespaceVacuumGeneration) return `{"status":"busy"}`;
			} else {
				cursor = OnDemandListingCursor.init;
				Item item;
				if (!resolveNamespaceItem(path, rootDriveId, item) || (item.type != ItemType.dir && item.type != ItemType.root))
					return `{"status":"not_found"}`;
				cursor.path = path;
				cursor.rootDriveId = rootDriveId;
				cursor.driveId = item.driveId;
				cursor.parentId = item.id;
				cursor.changes = changes;
				cursor.dataVersion = dataVersion;
				cursor.vacuumGeneration = namespaceVacuumGeneration;
			}

			// The existing (driveId,parentId) index also orders the matching row IDs.
			// A keyset seek avoids an OFFSET scan or re-sorting all children per page.
			auto query = db.prepare(continuation ?
				"SELECT rowid,name,length(CAST(name AS BLOB)) FROM item INDEXED BY item_children_idx WHERE driveId=?1 AND parentId=?2 AND rowid>CAST(?3 AS INTEGER) AND type='file' AND hydrationState=2 ORDER BY rowid LIMIT 129" :
				"SELECT rowid,name,length(CAST(name AS BLOB)) FROM item INDEXED BY item_children_idx WHERE driveId=?1 AND parentId=?2 AND type='file' AND hydrationState=2 ORDER BY rowid LIMIT 129");
			scope(exit) query.finalise();
			query.bind(1, cursor.driveId);
			query.bind(2, cursor.parentId);
			if (continuation) query.bind(3, cursor.lastRowId);
			string lastRowId = cursor.lastRowId;
			string reply = `{"status":"ok","names":[`;
			immutable string moreSuffix = `],"more":false}`;
			size_t count;
			string directory = path == "." ? "/" : path[1 .. $];
			auto rows = query.execStrictRead();
			while (!rows.empty && count < 128) {
				auto name = rows.front[1];
				// The SQLite text wrapper exposes C strings. Detect embedded NUL
				// explicitly via the original byte length before using the name.
				if (name.length != to!size_t(rows.front[2]) || !validOnDemandNamespaceChild(directory, name)) {
					addLogEntry("WARNING: On-demand directory contains a filename that cannot be represented locally: " ~ path, ["info"]);
					return `{"status":"unrepresentable"}`;
				}
				string encoded = JSONValue(name.idup).toString();
				if (reply.length + (count ? 1 : 0) + encoded.length + moreSuffix.length > byteBudget) {
					if (!count) return `{"status":"response_too_large"}`;
					break;
				}
				if (count) reply ~= ",";
				reply ~= encoded;
				lastRowId = rows.front[0].idup;
				++count;
				rows.step();
			}
			bool more = !rows.empty;
			query.finalise();
			if (namespaceRevision("PRAGMA data_version") != dataVersion ||
				namespaceRevision("SELECT total_changes()") != changes) return `{"status":"busy"}`;
			cursor.lastRowId = lastRowId;
			cursor.active = more;
			keepCursor = more;
			return reply ~ (more ? `],"more":true}` : moreSuffix);
		}

	}

	// same as selectByPath() but it does not traverse remote folders, returns the remote element if that is what is required
	bool selectByPathIncludingRemoteItems(const(char)[] path, string rootDriveId, out Item item) {
		synchronized(databaseLock) {
			Item currItem = { driveId: rootDriveId };

			// Issue https://github.com/abraunegg/onedrive/issues/578
			path = "root/" ~ (startsWith(path, "./") || path == "." ? path.chompPrefix(".") : path);

			auto s = db.prepare("SELECT * FROM item WHERE name IS ?1 AND driveId IS ?2 AND parentId IS ?3");
			scope(exit) s.finalise(); // Ensure that the prepared statement is finalised after execution.

			try {
				foreach (name; pathSplitter(path)) {
					s.bind(1, name);
					s.bind(2, currItem.driveId);
					s.bind(3, currItem.id);
					auto r = s.exec();
					if (r.empty) return false;
					currItem = buildItem(r);
				}

				if (currItem.type == ItemType.remote) {
					if (debugLogging) {addLogEntry("Record selected is a Remote Object: " ~ to!string(currItem), ["debug"]);}
				}

				item = currItem;
				return true;
			} catch (SqliteException exception) {
				// Handle the error appropriately
				detailSQLErrorMessage(exception);
				return false;
			}
		}
	}

	void deleteById(const(char)[] driveId, const(char)[] id) {
		synchronized(databaseLock) {
			auto p = db.prepare(deleteItemByIdStmt);
			scope(exit) p.finalise(); // Ensure that the prepared statement is finalised after execution.
			try {
				p.bind(1, driveId);
				p.bind(2, id);
				p.exec();
			} catch (SqliteException exception) {
				// Handle the error appropriately
				detailSQLErrorMessage(exception);
			}
		}
	}

	// Retire a successfully deleted shared-folder shortcut and its owner-side tracking
	// in a single SQLite statement. An interruption must not leave the owner-side row
	// without its shortcut association, as a subsequent delete could target the owner.
	void deleteSharedFolderShortcut(const ref Item sharedFolder, const ref Item shortcut) {
		synchronized(databaseLock) {
			auto p = db.prepare("
				DELETE FROM item
				WHERE (driveId = ?1 AND id = ?2)
				   OR (driveId = ?3 AND id = ?4)
				   OR (driveId = ?1 AND id = ?5 AND type = 'root'
				       AND NOT EXISTS (SELECT 1 FROM item AS child
				                       WHERE child.driveId = ?1 AND child.parentId = ?5 AND child.id <> ?2)
				       AND NOT EXISTS (SELECT 1 FROM item AS link
				                       WHERE link.type = 'remote' AND link.remoteDriveId = ?1 AND link.remoteId = ?5))
			");
			scope(exit) p.finalise();
			try {
				p.bind(1, sharedFolder.driveId);
				p.bind(2, sharedFolder.id);
				p.bind(3, shortcut.driveId);
				p.bind(4, shortcut.id);
				p.bind(5, sharedFolder.parentId);
				p.exec();
			} catch (SqliteException exception) {
				detailSQLErrorMessage(exception);
			}
		}
	}

	private void bindItem(const ref Item item, ref Statement stmt) {
		with (stmt) with (item) {
			bind(1, driveId);
			bind(2, id);
			bind(3, name);
			bind(4, remoteName);
			// type handling
			string typeStr = null;
			final switch (type) with (ItemType) {
				case file:    typeStr = "file";    break;
				case dir:     typeStr = "dir";     break;
				case remote:  typeStr = "remote";  break;
				case root:    typeStr = "root";    break;
				case unknown: typeStr = "unknown"; break;
				case none:    typeStr = null; break;
			}
			bind(5, typeStr);
			bind(6, eTag);
			bind(7, cTag);
			bind(8, mtime.toISOExtString());
			bind(9, parentId);
			bind(10, quickXorHash);
			bind(11, sha256Hash);
			bind(12, remoteDriveId);
			bind(13, remoteParentId);
			bind(14, remoteId);
			// remoteType handling
			string remoteTypeStr = null;
			final switch (remoteType) with (ItemType) {
				case file:    remoteTypeStr = "file";    break;
				case dir:     remoteTypeStr = "dir";     break;
				case remote:  remoteTypeStr = "remote";  break;
				case root:    remoteTypeStr = "root";    break;
				case unknown: remoteTypeStr = "unknown"; break;
				case none:    remoteTypeStr = null; break;
			}
			bind(15, remoteTypeStr);
			bind(16, syncStatus);
			bind(17, size);
			bind(18, relocDriveId);
			bind(19, relocParentId);
			bind(20, to!string(cast(int) hydrationState));
		}
	}

	private Item buildItem(Statement.Result result) {
		assert(!result.empty, "The DB result must not be empty");

		// SELECT * must match the physical item table layout defined by ItemDatabaseColumn.
		// If this invariant is broken, do not continue synchronisation because the
		// database row can no longer be mapped safely into an Item structure.
		if (result.front.length != itemDatabaseColumnCount) {
			addLogEntry();
			addLogEntry("FATAL: The local item database does not match the database schema expected by this version of the application.", ["info", "notify"]);
			addLogEntry("Expected database columns: " ~ to!string(itemDatabaseColumnCount));
			addLogEntry("Actual database columns: " ~ to!string(result.front.length));
			addLogEntry("A --resync is required to rebuild the local item database.");
			addLogEntry("Re-run the client with '--resync' appended to your normal '--sync' or '--monitor' command.");
			addLogEntry();
			forceExit(EXIT_RESYNC_REQUIRED);
		}
		
		// Make one owned copy of the DB row before extracting fields.
		// On OpenBSD, avoid repeatedly evaluating result.front[] while
		// also parsing timestamp fields during high-churn monitor activity.
		auto dbRow = result.front;

		// Check the DB record timestamp entry. Rather than assert(), use forceExit() and exit in a more graceful manner
		// - empty values
		// - 2024-11-23T01:16:14\x80Z
		// - ��Ϣc (#3014)
		// - ����� (#2876)
		// - non timestamp formatted strings such as 'CurlEngine curlEngin' (#2813)
		string dbMtime = dbRow[ItemDatabaseColumn.mtime].dup;
		SysTime parsedDbMtime;

		if (!parseUTCDateTime(dbMtime, parsedDbMtime)) {
			addLogEntry();
			addLogEntry("FATAL: The DB record mtime entry is not a valid ISO timestamp entry. Please attempt a --resync to fix the local database.");
			addLogEntry("FATAL: Invalid DB mtime value: " ~ dbMtime);
			addLogEntry("FATAL: DB item driveId: " ~ dbRow[ItemDatabaseColumn.driveId].idup);
			addLogEntry("FATAL: DB item id: " ~ dbRow[ItemDatabaseColumn.id].idup);
			addLogEntry("FATAL: DB item name: " ~ dbRow[ItemDatabaseColumn.name].idup);
			addLogEntry("FATAL: DB item parentId: " ~ dbRow[ItemDatabaseColumn.parentId].idup);
			addLogEntry();
			// Must force exit here, allow logging to be done
			forceExit();
		}
		
		Item item = {
			driveId: dbRow[ItemDatabaseColumn.driveId].dup,
			id: dbRow[ItemDatabaseColumn.id].dup,
			name: dbRow[ItemDatabaseColumn.name].dup,
			remoteName: dbRow[ItemDatabaseColumn.remoteName].dup,
			// type is configured below
			eTag: dbRow[ItemDatabaseColumn.eTag].dup,
			cTag: dbRow[ItemDatabaseColumn.cTag].dup,
			mtime: parsedDbMtime,
			parentId: dbRow[ItemDatabaseColumn.parentId].dup,
			quickXorHash: dbRow[ItemDatabaseColumn.quickXorHash].dup,
			sha256Hash: dbRow[ItemDatabaseColumn.sha256Hash].dup,
			remoteDriveId: dbRow[ItemDatabaseColumn.remoteDriveId].dup,
			remoteParentId: dbRow[ItemDatabaseColumn.remoteParentId].dup,
			remoteId: dbRow[ItemDatabaseColumn.remoteId].dup,
			// remoteType is configured below
			// deltaLink is database metadata and is not part of Item
			syncStatus: dbRow[ItemDatabaseColumn.syncStatus].dup,
			size: dbRow[ItemDatabaseColumn.size].dup,
			relocDriveId: dbRow[ItemDatabaseColumn.relocDriveId].dup,
			relocParentId: dbRow[ItemDatabaseColumn.relocParentId].dup,
		};
		
		// Configure item.type
		switch (dbRow[ItemDatabaseColumn.type]) {
			case "file":    item.type = ItemType.file;    break;
			case "dir":     item.type = ItemType.dir;     break;
			case "remote":  item.type = ItemType.remote;  break;
			case "root":    item.type = ItemType.root;    break;
			default: assert(0, "Invalid item type");
		}
		
		// Configure item.remoteType
		switch (dbRow[ItemDatabaseColumn.remoteType]) {
			// We only care about 'dir' and 'file' for 'remote' items
			case "file":    item.remoteType = ItemType.file;    break;
			case "dir":     item.remoteType = ItemType.dir;     break;
			default: item.remoteType = ItemType.none;    break; // Default to ItemType.none
		}
		
		// Decode only recognised persistent residency states.
		switch (dbRow[ItemDatabaseColumn.hydrationState]) {
			case "0": item.hydrationState = HydrationState.unknown;   break;
			case "1": item.hydrationState = HydrationState.hydrated;  break;
			case "2": item.hydrationState = HydrationState.cloudOnly; break;
			default:
				addLogEntry("FATAL: Invalid DB hydrationState value: " ~ dbRow[ItemDatabaseColumn.hydrationState].idup);
				addLogEntry("A --resync is required to rebuild the local item database.");
				forceExit(EXIT_RESYNC_REQUIRED);
				break;
		}

		// Return item
		return item;
	}

	// Computes the relative path of the given item ID as stored in the OneDrive item database.
	//
	// The path is reconstructed by traversing the item's parent hierarchy via parentId,
	// optionally resolving relocation fields (relocDriveId and relocParentId) if present.
	// The returned path is relative to the configured sync directory, e.g. "Music/Turbo Killer.mp3".
	//
	// Behaviour includes:
	// - Handling normal items and directory structures
	// - Supporting relocated shared folder roots via relocDriveId and relocParentId
	// - Skipping inclusion of any item with ItemType.root to avoid adding "root" as a path segment
	// - Ensuring folders named "root" (with ItemType.dir) are still correctly included
	//
	// Note: The returned path does not end with a trailing slash, even for directories.
	string computePath(const(char)[] driveIdInput, const(char)[] itemIdInput) {
		synchronized(databaseLock) {
			assert(driveIdInput && itemIdInput);

			string path;
			string driveId = driveIdInput.idup;
			string id = itemIdInput.idup;
			Item item;

			// Remember the highest non-root node we saw in this drive
			string anchorCandidateDriveId;
			string anchorCandidateItemId;

			// DB Statements
			// Path reconstruction needs only seven fields. Database structure is
			// validated at startup; the timestamp is retained here so corrupt
			// database records still trigger the existing fatal error path.
			auto s = db.prepare("SELECT id, name, type, mtime, parentId, relocDriveId, relocParentId "
			                    ~ "FROM item WHERE driveId = ?1 AND id = ?2");
			auto s2 = db.prepare("SELECT driveId, id FROM item WHERE remoteDriveId = ?1 AND remoteId = ?2");

			scope(exit) {
				s.finalise(); // Ensure that the prepared statement is finalised after execution.
				s2.finalise(); // Ensure that the prepared statement is finalised after execution.
			}
			
			// Attempt to compute the path based on the elements provided
			try {
				while (true) {
					s.bind(1, driveId);
					s.bind(2, id);
					auto r = s.exec();

					if (!r.empty) {
						// Do not construct a full Item (or duplicate hashes, tags and
						// remote metadata) for each ancestor of every computed path.
						// Keep the same type, timestamp and relocation checks as buildItem().
						auto dbRow = r.front;
						assert(dbRow.length == 7, "Unexpected computePath projection width");
						item.id = dbRow[0].dup;
						item.name = dbRow[1].dup;
						switch (dbRow[2]) {
							case "file":   item.type = ItemType.file;   break;
							case "dir":    item.type = ItemType.dir;    break;
							case "remote": item.type = ItemType.remote; break;
							case "root":   item.type = ItemType.root;   break;
							default: assert(0, "Invalid item type");
						}
						item.parentId = dbRow[4].dup;
						item.relocDriveId = dbRow[5].dup;
						item.relocParentId = dbRow[6].dup;

						string dbMtime = dbRow[3].dup;
						if (!parseUTCDateTime(dbMtime, item.mtime)) {
							addLogEntry();
							addLogEntry("FATAL: The DB record mtime entry is not a valid ISO timestamp entry. Please attempt a --resync to fix the local database.");
							addLogEntry("FATAL: Invalid DB mtime value: " ~ dbMtime);
							addLogEntry("FATAL: DB item driveId: " ~ driveId);
							addLogEntry("FATAL: DB item id: " ~ item.id);
							addLogEntry("FATAL: DB item name: " ~ item.name);
							addLogEntry("FATAL: DB item parentId: " ~ item.parentId);
							addLogEntry();
							forceExit();
						}

						// Track the highest non-root row we encounter
						if (item.type != ItemType.root) {
							anchorCandidateDriveId = driveId;
							anchorCandidateItemId  = item.id;
						}

						// Build path: Skip only if name == "root" AND item.type == ItemType.root
						const bool skipAppend = (item.name == "root") && (item.type == ItemType.root);
						if (!skipAppend) {
							if (item.type == ItemType.remote) {
								// replace first segment with remote name
								auto idx = indexOf(path, '/');
								path = (idx >= 0) ? item.name ~ path[idx .. $] : item.name;
							} else {
								path = path.length ? item.name ~ "/" ~ path : item.name;
							}
						}

						// Move up one level (within the same drive)
						id = item.parentId;

						// Check for relocation and handle the relocation.
						//
						// For Personal Shared Folders, a single remote drive root can be represented
						// locally by multiple shared-folder shortcut mount points. In that case the
						// root row's relocDriveId/relocParentId is not specific enough: it can point
						// at a sibling shortcut location and cause computePath() to reconstruct the
						// child path under the wrong logical parent.
						//
						// Prefer resolving via the highest non-root remote item we saw before the
						// root. This maps the remote shared-folder root back to the exact local
						// shortcut row. If no such mount point exists, fall back to the legacy root
						// relocation fields.
						if (item.type == ItemType.root && item.relocDriveId !is null && item.relocParentId !is null) {
							bool relocatedViaRemoteAnchor = false;

							if (anchorCandidateItemId.length) {
								s2.bind(1, anchorCandidateDriveId);
								s2.bind(2, anchorCandidateItemId);
								auto r2 = s2.exec();

								if (!r2.empty) {
									// Jump into the drive that contains the exact shared-folder mount point
									// for the remote item that anchored this generated path.
									driveId = r2.front[0].dup;
									id      = r2.front[1].dup;
									relocatedViaRemoteAnchor = true;

									// Avoid reusing the remote-drive anchor after crossing back into the
									// local logical hierarchy.
									anchorCandidateDriveId = "";
									anchorCandidateItemId = "";
								}
							}

							if (!relocatedViaRemoteAnchor) {
								driveId = item.relocDriveId;
								id = item.relocParentId;
							}
						}
					} else {
						// We fell off the top (id == null). Try to jump to the anchor (mount point).
						if (id == null) {
							// Use the top-most NON-ROOT we saw, not the root we just processed
							if (anchorCandidateItemId.length) {
								s2.bind(1, anchorCandidateDriveId);  // remoteDriveId
								s2.bind(2, anchorCandidateItemId);   // remoteId (top-most folder)
								auto r2 = s2.exec();
								if (r2.empty) {
									break; // no anchor -> done
								} else {
									// Jump into the drive that contains the remote mount point
									driveId = r2.front[0].dup;
									id      = r2.front[1].dup;
									// loop continues; next iteration will fetch the 'remote' row
								}
							} else {
								// no candidate (single item or broken tree)
								break;
							}
						} else {
							// broken database tree
							addLogEntry("The following generated a broken database tree query:");
							addLogEntry("Drive ID: " ~ to!string(driveId));
							addLogEntry("Item ID: " ~ to!string(id));
							assert(0);
						}
					}
				}
			} catch (SqliteException exception) {
				// Handle the error appropriately
				detailSQLErrorMessage(exception);
			}

			if (path.length == 0) {
				path = ".";
			}
			
			// Return the computed path
			return path;
		}
	}

	Item[] selectRemoteItems() {
		synchronized(databaseLock) {
			Item[] items;
			auto stmt = db.prepare("SELECT * FROM item WHERE remoteDriveId IS NOT NULL");
			scope (exit) stmt.finalise(); // Ensure that the prepared statement is finalised after execution.

			try {
				auto res = stmt.exec();
				while (!res.empty) {
					items ~= buildItem(res);
					res.step();
				}
			} catch (SqliteException exception) {
				// Handle the error appropriately
				detailSQLErrorMessage(exception);
			}
			return items;
		}
	}

	string getDeltaLink(const(char)[] driveId, const(char)[] id) {
		synchronized(databaseLock) {
			// Log what we received
			if (debugLogging) {
				addLogEntry("DeltaLink Query (driveId): " ~ to!string(driveId), ["debug"]);
				addLogEntry("DeltaLink Query (id):      " ~ to!string(id), ["debug"]);
			}
			// assert if these are null
			assert(driveId && id);
			
			auto stmt = db.prepare("SELECT deltaLink FROM item WHERE driveId = ?1 AND id = ?2");
			scope(exit) stmt.finalise(); // Ensure that the prepared statement is finalised after execution.

			try {
				stmt.bind(1, driveId);
				stmt.bind(2, id);
				auto res = stmt.exec();
				if (res.empty) return null;
				return res.front[0].dup;
			} catch (SqliteException exception) {
				// Handle the error appropriately
				detailSQLErrorMessage(exception);
				return null;
			}
		}
	}
	
	void setDeltaLink(const(char)[] driveId, const(char)[] id, const(char)[] deltaLink) {
		synchronized(databaseLock) {
			assert(driveId && id);
			assert(deltaLink);
			
			auto stmt = db.prepare("UPDATE item SET deltaLink = ?3 WHERE driveId = ?1 AND id = ?2");
			scope(exit) stmt.finalise(); // Ensure that the prepared statement is finalised after execution.
			
			try {
				stmt.bind(1, driveId);
				stmt.bind(2, id);
				stmt.bind(3, deltaLink);
				stmt.exec();
			} catch (SqliteException exception) {
				// Handle the error appropriately
				detailSQLErrorMessage(exception);
			}
		}
	}
	
	// Issue #4001: legacy generated reconciliation marked the entire selected subtree N
	// before querying /children. If enumeration was interrupted, a later local_first
	// startup could consume those persisted N records as deletions before querying online.
	//
	// N cannot distinguish an interrupted enumeration from a genuine online deletion.
	// Restore all legacy N rows to the tracked baseline (Y), retaining their identities
	// and metadata. This is not proof that the items still exist online; a subsequent
	// applicable reconciliation must establish absence again before authorising deletion.
	// Do not reset D, which represents a previously completed generated reconciliation.
	// Called only for sync/monitor (dry-run uses its existing database copy).
	void recoverLegacyReconciliationState() {
		synchronized(databaseLock) {
			try {
				// Avoid acquiring a write transaction on every startup when no legacy N rows exist.
				// EXISTS always returns one row: an empty result (including SQLITE_BUSY in
				// Statement.Result.step()) is a failed check, not proof that recovery is unnecessary.
				{
					auto stmt = db.prepare("SELECT EXISTS(SELECT 1 FROM item WHERE syncStatus = 'N')");
					scope(exit) stmt.finalise();
					auto result = stmt.exec();
					if (result.empty || result.front.length != 1 || (result.front[0] != "0" && result.front[0] != "1")) {
						throw new SqliteException(-1, "Unable to determine whether legacy reconciliation state requires recovery");
					}
					if (result.front[0] == "0") return;
				}
				// The read statement has been finalised before attempting the recovery write.
				db.exec("UPDATE item SET syncStatus = 'Y' WHERE syncStatus = 'N'");
			} catch (SqliteException exception) {
				addLogEntry("ERROR: Unable to recover legacy reconciliation state: " ~ exception.msg, ["error", "notify"]);
				forceExit();
			}
		}
	}

	// Persist only the remaining identities from a successfully completed generated
	// /children reconciliation, scoped to the enumerated drive. The caller must first
	// complete enumeration and submitted JSON processing without a database error or
	// exit request. D authorises subsequent consistency processing, not immediate deletion.
	//
	// Use a strict transaction rather than the best-effort batching helpers: a partial
	// confirmation must not be left behind on failure. Retain the performance rationale
	// from issue #3788: synchronous=FULL must not flush one transaction per item.
	// Only the syncStatus column is updated; already confirmed D rows are not rewritten.
	void confirmGeneratedAbsence(const(char)[] driveId, const string[] ids) {
		if (ids.length == 0) return;
		synchronized(databaseLock) {
			assert(driveId);
			try {
				if (db.inTransaction()) throw new SqliteException(-1, "Unexpected open transaction during generated absence confirmation");
				db.exec("BEGIN TRANSACTION;");
				if (!db.inTransaction()) throw new SqliteException(-1, "Unable to begin generated absence confirmation");
				{
					auto stmt = db.prepare("UPDATE item SET syncStatus = 'D' WHERE driveId = ?1 AND id = ?2 AND syncStatus IS NOT 'D'");
					scope(exit) stmt.finalise();
					foreach (id; ids) {
						stmt.bind(1, driveId);
						stmt.bind(2, id);
						stmt.exec();
					}
				}
				db.exec("COMMIT;");
			} catch (SqliteException exception) {
				if (db.inTransaction()) rollbackTransaction();
				addLogEntry("ERROR: Unable to commit confirmed generated absence: " ~ exception.msg, ["error", "notify"]);
				forceExit();
			}
		}
	}

	// https://github.com/abraunegg/onedrive/issues/3937
	//
	// When a tracked item is retained during generated /delta reconciliation (including
	// .nosync protection), clear any prior absence status. Normally it is already Y,
	// as provisional candidates are no longer marked N before enumeration.
	// Only the 'syncStatus' column is written, and only when it is not already 'Y', so the indexed columns of the record are left untouched.
	// Updating the full record here would also maintain every secondary index holding that record, even
	// though only the presence flag has changed.
	void upgradeSyncStatusFlag(const(char)[] driveId, const(char)[] id) {
		synchronized(databaseLock) {
			assert(driveId);

			auto stmt = db.prepare("UPDATE item SET syncStatus = 'Y' WHERE driveId = ?1 AND id = ?2 AND syncStatus IS NOT 'Y'");
			scope(exit) {
				stmt.finalise(); // Ensure that the prepared statement is finalised after execution.
			}

			try {
				stmt.bind(1, driveId);
				stmt.bind(2, id);
				stmt.exec();
			} catch (SqliteException exception) {
				// Handle the error appropriately
				detailSQLErrorMessage(exception);
			}
		}
	}

	// The 4 generated /delta operational modes are:
	// - National Cloud Deployments do not support /delta as a query
	// - When using --single-directory
	// - When using --download-only --cleanup-local-files for an authoritative pass
	// - When scanning a Shared Folder
	//
	// The generated /children response has no deletion tombstones. Select only items
	// marked D after a completed generated reconciliation for this drive, so the
	// existing database consistency and integrity check can apply its deletion safeguards.
	// Legacy N values are never deletion-eligible: an incomplete inventory is not proof
	// of absence. This remains true even before legacy recovery has been performed.
	Item[] selectOutOfSyncItems(const(char)[] driveId) {
		synchronized(databaseLock) {
			assert(driveId);
			Item[] items;
			auto stmt = db.prepare("SELECT * FROM item WHERE syncStatus = 'D' AND driveId = ?1");
			scope(exit) stmt.finalise(); // Ensure that the prepared statement is finalised after execution.
			
			try {
				stmt.bind(1, driveId);
				auto res = stmt.exec();
				while (!res.empty) {
					items ~= buildItem(res);
					res.step();
				}
			} catch (SqliteException exception) {
				// Handle the error appropriately
				detailSQLErrorMessage(exception);
			}
			return items;
		}
	}

	// OneDrive Business Folders are stored in the database potentially without a root | parentRoot link
	// Select items associated with the provided driveId
	Item[] selectByDriveId(const(char)[] driveId) {
		synchronized(databaseLock) {
			assert(driveId);
			Item[] items;
			auto stmt = db.prepare("SELECT * FROM item WHERE driveId = ?1 AND parentId IS NULL");
			scope(exit) stmt.finalise(); // Ensure that the prepared statement is finalised after execution.

			try {
				stmt.bind(1, driveId);
				auto res = stmt.exec();
				while (!res.empty) {
					items ~= buildItem(res);
					res.step();
				}
			} catch (SqliteException exception) {
				// Handle the error appropriately
				detailSQLErrorMessage(exception);
			}
			return items;
		}
	}

	// Perform a vacuum on the database, commit WAL / SHM to file
	void performVacuum() {
		synchronized(databaseLock) {
			// Log what we are attempting to do
			addLogEntry("Attempting to perform a database vacuum to optimise database");
			
			try {
				// Check the current DB Status - we have to be in a clean state here
				db.checkStatus();
				
				// Are there any open statements that need to be closed?
				if (db.count_open_statements() > 0) {
					// Dump open statements
					db.dump_open_statements(); // dump open statements so we know what the are
					
					// SIGINT (CTRL-C), SIGTERM (kill) handling
					if (exitHandlerTriggered) {
						// The SQLITE_INTERRUPT result code indicates that an operation was interrupted - which if we have open statements, most likely a SIGINT scenario
						throw new SqliteException(9, "Open SQL Statements due to interrupted operations");
					} else {
						// Try and close open statements
						db.close_open_statements();
					}
				}
				
				// Ensure there are no pending operations by performing a PASSIVE checkpoint
				db.exec("PRAGMA wal_checkpoint(PASSIVE);");
				
				// VACUUM may renumber row IDs without changing total_changes().
				version (OnDemand) { ++namespaceVacuumGeneration; }
				// Prepare and execute VACUUM statement
				Statement stmt = db.prepare("VACUUM;");
				scope(exit) stmt.finalise();  // Ensure the statement is finalised when we exit
				stmt.exec();
				addLogEntry("Database vacuum is complete");
			} catch (SqliteException exception) {
				addLogEntry();
				addLogEntry("ERROR: Unable to perform a database vacuum: " ~ exception.msg);
				addLogEntry();
			}
		}
	}
	
	// Perform a checkpoint (either TRUNCATE or PASSIVE) by writing the data into to the database from the WAL file
	void performCheckpoint(string checkpointType) {
		synchronized(databaseLock) {
			// Log what we are attempting to do
			if (debugLogging) {addLogEntry("Attempting to perform a database checkpoint to merge temporary data", ["debug"]);}
			
			try {
				// Check the current DB Status - we have to be in a clean state here
				db.checkStatus();
				
				// Are there any open statements that need to be closed?
				if (db.count_open_statements() > 0) {
					// Dump open statements
					db.dump_open_statements(); // dump open statements so we know what the are
					
					// SIGINT (CTRL-C), SIGTERM (kill) handling
					if (exitHandlerTriggered) {
						// The SQLITE_INTERRUPT result code indicates that an operation was interrupted - which if we have open statements, most likely a SIGINT scenario
						throw new SqliteException(9, "Open SQL Statements due to interrupted operations");
					} else {
						// Try and close open statements
						db.close_open_statements();
					}
				}
				
				// Ensure there are no pending operations by performing a checkpoint
				string databaseCommand = format("PRAGMA wal_checkpoint(%s);" , checkpointType);
				db.exec(databaseCommand);
				if (debugLogging) {addLogEntry("Database checkpoint is complete", ["debug"]);}
				
			} catch (SqliteException exception) {
				addLogEntry();
				addLogEntry("ERROR: Unable to perform a database checkpoint: " ~ exception.msg);
				addLogEntry();
			}
		}
	}
	
	// Begin a database transaction, so that a batch of related changes is committed as a single
	// unit of work rather than each individual change being committed on its own.
	//
	// Without an explicit transaction, SQLite operates in autocommit mode, meaning every write
	// is its own transaction. As 'synchronous' is set to FULL, each of those transactions must
	// be flushed to physical media before the next can proceed. On storage that honours flush
	// semantics this is the dominant cost of processing a large /delta response.
	// https://github.com/abraunegg/onedrive/issues/3788
	void beginTransaction() {
		synchronized(databaseLock) {
			// SQLite does not support nesting transactions, so do not begin another if one is
			// already in progress
			if (db.inTransaction()) {
				if (debugLogging) {addLogEntry("A database transaction is already in progress - not beginning another", ["debug"]);}
				return;
			}

			try {
				if (debugLogging) {addLogEntry("Beginning a database transaction", ["debug"]);}
				db.exec("BEGIN TRANSACTION;");
			} catch (SqliteException exception) {
				// If the transaction cannot be started, the database remains in autocommit mode.
				// Ordinary writes can continue, less efficiently, but record the failure so a
				// generated authoritative pass cannot confirm absence on this basis.
				addLogEntry();
				databaseFailureCount++;
				addLogEntry("ERROR: Unable to begin a database transaction: " ~ exception.msg);
				addLogEntry();
			}
		}
	}

	// Commit the currently open database transaction, writing all of the changes made since the
	// transaction was begun
	// https://github.com/abraunegg/onedrive/issues/3788
	void commitTransaction() {
		synchronized(databaseLock) {
			// If no transaction is open there is nothing to commit
			if (!db.inTransaction()) {
				if (debugLogging) {addLogEntry("No database transaction is in progress - there is nothing to commit", ["debug"]);}
				return;
			}

			try {
				if (debugLogging) {addLogEntry("Committing the database transaction", ["debug"]);}
				db.exec("COMMIT;");
			} catch (SqliteException exception) {
				addLogEntry();
				databaseFailureCount++;
				addLogEntry("ERROR: Unable to commit the database transaction: " ~ exception.msg);
				addLogEntry();
			}
		}
	}

	// Roll back the currently open database transaction, discarding all of the changes made since
	// the transaction was begun. Any discarded data is re-obtained the next time the relevant
	// /delta response is requested, as the delta link is not advanced until processing completes.
	// https://github.com/abraunegg/onedrive/issues/3788
	void rollbackTransaction() {
		synchronized(databaseLock) {
			// If no transaction is open there is nothing to roll back
			if (!db.inTransaction()) {
				if (debugLogging) {addLogEntry("No database transaction is in progress - there is nothing to roll back", ["debug"]);}
				return;
			}

			try {
				if (debugLogging) {addLogEntry("Rolling back the database transaction", ["debug"]);}
				db.exec("ROLLBACK;");
			} catch (SqliteException exception) {
				addLogEntry();
				databaseFailureCount++;
				addLogEntry("ERROR: Unable to roll back the database transaction: " ~ exception.msg);
				addLogEntry();
			}
		}
	}

	// Select distinct driveId items from database
	string[] selectDistinctDriveIds() {
		synchronized(databaseLock) {
			string[] driveIdArray;
			auto stmt = db.prepare("SELECT DISTINCT driveId FROM item;");
			scope(exit) stmt.finalise(); // Ensure that the prepared statement is finalised after execution.
			
			try {
				auto res = stmt.exec();
				if (res.empty) return driveIdArray;
				while (!res.empty) {
					driveIdArray ~= res.front[0].dup;
					res.step();
				}
			} catch (SqliteException exception) {
				// Handle the error appropriately
				detailSQLErrorMessage(exception);
			}
			return driveIdArray;
		}
	}
	
	// Function to get the total number of rows in a table
	int getTotalRowCount() {
		synchronized(databaseLock) {
			int rowCount = 0;
			auto stmt = db.prepare("SELECT COUNT(*) FROM item;");
			scope(exit) stmt.finalise(); // Ensure that the prepared statement is finalised after execution.

			try {
				auto res = stmt.exec();
				if (!res.empty) {
					rowCount = res.front[0].to!int;
				}
			} catch (SqliteException exception) {
				// Handle the error appropriately
				detailSQLErrorMessage(exception);
			}
			
			return rowCount;
		}
	}
}
