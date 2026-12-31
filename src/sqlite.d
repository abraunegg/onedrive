// What is this module called?
module sqlite;

// What does this module require to function?
import std.stdio;
import etc.c.sqlite3;
import std.string: fromStringz, toStringz;
import core.stdc.stdlib;
import std.conv;
import std.format;
import std.file;

// What other modules that we have created do we need to import?
import log;
import util;

extern (C) immutable(char)* sqlite3_errstr(int); // missing from the std library

// Callback function to check if table exists
extern (C) int tableExistsCallback(void* data, int argc, char** argv, char** colNames) {
    // Set `tableExists` to 1 if at least one row is returned
    int* tableExists = cast(int*) data;
    *tableExists = 1;
    return 0; // Continue processing
}

static this() {
	if (sqlite3_libversion_number() < 3006019) {
		throw new SqliteException(-1, "SQLite 3.6.19 or newer is required");
	}
}

private string ifromStringz(const(char)* cstr) {
	return fromStringz(cstr).idup;
}

class SqliteException: Exception {
	int errorCode; // Add an errorCode member to store the SQLite error code
	@safe pure nothrow this(int errorCode, string msg, string file = __FILE__, size_t line = __LINE__, Throwable next = null) {
        super(msg, file, line, next);
		this.errorCode = errorCode; // Set the errorCode
    }

    @safe pure nothrow this(int errorCode, string msg, Throwable next, string file = __FILE__, size_t line = __LINE__) {
        super(msg, file, line, next);
		this.errorCode = errorCode; // Set the errorCode
    }
}

struct Database {
	private sqlite3* pDb;

	this(const(char)[] filename) {
		open(filename);
	}

	~this() {
		close();
	}

	int db_checkpoint() {
		return sqlite3_wal_checkpoint(pDb, null);
	}

	// Is a transaction currently open on this database connection?
	// SQLite does not support nesting transactions, so this is used to avoid issuing a
	// BEGIN when one is already in progress, or a COMMIT when there is nothing to commit.
	// https://www.sqlite.org/c3ref/get_autocommit.html
	bool inTransaction() {
		// If there is no database handle, there cannot be a transaction in progress
		if (pDb is null) {
			return false;
		}
		// sqlite3_get_autocommit() returns zero whilst a transaction is open
		return (sqlite3_get_autocommit(pDb) == 0);
	}

	// Dump open statements
	void dump_open_statements() {
		if (debugLogging) {addLogEntry("Dumping open SQL statements:", ["debug"]);}
		auto p = sqlite3_next_stmt(pDb, null);
		while (p != null) {
			if (debugLogging) {addLogEntry(" Still Open: " ~ to!string(ifromStringz(sqlite3_sql(p))), ["debug"]);}
			p = sqlite3_next_stmt(pDb, p);
		}
	}
	
	// Close open statements
	void close_open_statements() {
		if (debugLogging) {addLogEntry("Closing open SQL statements:", ["debug"]);}
		auto p = sqlite3_next_stmt(pDb, null);
		while (p != null) {
			// The sqlite3_finalize() function is called to delete a prepared statement
			sqlite3_finalize(p);
			addLogEntry(" Finalised:  " ~ to!string(ifromStringz(sqlite3_sql(p))));
			p = sqlite3_next_stmt(pDb, p);
		}
	}
	
	// Count open statements
	int count_open_statements() {
		if (debugLogging) {addLogEntry("Counting open SQL statements", ["debug"]);}
		int openStatementCount = 0;
		auto p = sqlite3_next_stmt(pDb, null);
		while (p != null) {
			openStatementCount++;
			p = sqlite3_next_stmt(pDb, p);
		}
		return openStatementCount;
	}
	
	// Check DB Status
	void checkStatus() {
        int rc = sqlite3_errcode(pDb);
        if (rc != SQLITE_OK) {
            throw new SqliteException(rc, getErrorMessage());
        }
    }
	
	// Open the database file
	void open(const(char)[] filename) {
		// https://www.sqlite.org/c3ref/open.html
		// Safest multithreaded way to open the database
		
		// Does the file we need to open actually exist?
		if (exists(filename)) {
			if (debugLogging) {addLogEntry("Database file EXISTS on disk", ["debug"]);}
		} else {
			if (debugLogging) {addLogEntry("Database file DOES NOT EXIST on disk", ["debug"]);}
		}
		
		int rc = sqlite3_open_v2(
			toStringz(filename), /* Database filename (UTF-8) */
			&pDb,                /* OUT: SQLite db handle */
			SQLITE_OPEN_READWRITE | SQLITE_OPEN_CREATE | SQLITE_OPEN_FULLMUTEX,  /* Flags */
			null                 /* Optional: Name of the VFS module to use */
		);
		
		if (rc != SQLITE_OK) {
			string errorMsg;
			if (rc == SQLITE_CANTOPEN) {
				// Database cannot be opened
				errorMsg = "The database cannot be opened. Please check the permissions of " ~ to!string(filename);
			} else {
				// Some other error
				errorMsg = "A database access error occurred: " ~ getErrorMessage();
			}
			
			// Log why we could not open the database file
			addLogEntry();
			addLogEntry(errorMsg);
			addLogEntry();
			
			close();
			throw new SqliteException(rc, getErrorMessage());
		}
		
		// Opened database file OK
		// Flag to always use extended result codes for errors
		sqlite3_extended_result_codes(pDb, 1);
	}

	void exec(const(char)[] sql) {
		// https://www.sqlite.org/c3ref/exec.html
		if (pDb !is null) {
			int rc = sqlite3_exec(pDb, toStringz(sql), null, null, null);
			if (rc != SQLITE_OK) {
				// Get error message and print it, then exit
				string errorMessage = getErrorMessage();
				close();
				// Throw sqlite error
				throw new SqliteException(rc, errorMessage);
			}
		}
	}
	
	// Check if the table exists before dropping it
	void dropTableIfExists(const(char)[] tableName) {
		string checkTableQuery = "SELECT name FROM sqlite_master WHERE type='table' AND name='" ~ to!string(tableName) ~ "';";
		int tableExists = 0;
		
		// Execute query with callback to check if table exists
		int rc = sqlite3_exec(pDb, toStringz(checkTableQuery), &tableExistsCallback, &tableExists, null);

		// Only proceed if the query executed successfully
		if (rc == SQLITE_OK) {
			// If the table exists, drop it
			if (tableExists == 1) {
				exec("DROP TABLE " ~ tableName);
			} else {
				// Optionally log that the table does not exist
				addLogEntry(format("WARNING: Table '%s' does not exist, skipping table drop.", to!string(tableName)));
			}
		} else {
			// Log or handle the error if `sqlite3_exec` fails
			addLogEntry(format("ERROR: Failed to execute table existence check for '%s'.", to!string(tableName)));
		}
	}
	
	// Get DB Version
	int getVersion() {
		int userVersion;
		extern (C) int callback(void* user_version, int count, char** column_text, char** column_name) {
			import core.stdc.stdlib: atoi;
			*(cast(int*) user_version) = atoi(*column_text);
			return 0;
		}
		int rc = sqlite3_exec(pDb, "PRAGMA user_version", &callback, &userVersion, null);
		if (rc != SQLITE_OK) {
			throw new SqliteException(rc, getErrorMessage());
		}
		return userVersion;
	}
	
	// Get the threadsafe value
	int getThreadsafeValue() {
		return sqlite3_threadsafe();
	}

	// Get sqlite error message
	string getErrorMessage() {
		return ifromStringz(sqlite3_errmsg(pDb));
	}
	
	void setVersion(int userVersion) {
		exec("PRAGMA user_version=" ~ to!string(userVersion));
	}

	Statement prepare(const(char)[] zSql) {
		Statement s;
		// https://www.sqlite.org/c3ref/prepare.html
		if (pDb !is null) {
			int rc = sqlite3_prepare_v2(pDb, zSql.ptr, cast(int) zSql.length, &s.pStmt, null);
			if (rc != SQLITE_OK) {
				throw new SqliteException(rc, getErrorMessage());
			}
		}
		return s;
	}

	void close() {
		// https://www.sqlite.org/c3ref/close.html
		if (pDb !is null) {
			sqlite3_close_v2(pDb);
			pDb = null;
		}
	}
}

struct Statement {
	struct Result {
		private sqlite3_stmt* pStmt;
		private const(char)[][] row;

		private bool strictRead = false;

		private this(sqlite3_stmt* pStmt, bool strictRead = false) {
			this.strictRead = strictRead;
			this.pStmt = pStmt;
			step(); // initialize the range
		}

		@property bool empty() {
			return row.length == 0;
		}

		@property auto front() {
			return row;
		}

		alias step popFront;

		void step() {
			// https://www.sqlite.org/c3ref/step.html
			int rc = sqlite3_step(pStmt);
			if (rc == SQLITE_BUSY) {
				if (strictRead) {
					throw new SqliteException(rc, getErrorMessage());
				}
				// Database is locked by another onedrive process
				addLogEntry("The database is currently locked by another process - cannot sync");
				return;
			}
			if (rc == SQLITE_DONE) {
				// Drop this result's last row reference on completion.
				row = [];
			} else if (rc == SQLITE_ROW) {
				// https://www.sqlite.org/c3ref/data_count.html
				int count = 0;
				count = sqlite3_data_count(pStmt);
				// Reuse the column-header array within this Result. Each
				// column's TEXT data is still borrowed from SQLite and
				// must be copied before the next step if retained.
				if (row.length != count) {
					row = new const(char)[][count];
				}
				foreach (size_t i, ref column; row) {
					// https://www.sqlite.org/c3ref/column_blob.html
					column = fromStringz(sqlite3_column_text(pStmt, to!int(i)));
				}
			} else {
				string errorMessage = getErrorMessage();
				// Must force exit here, allow logging to be done
				throw new SqliteException(rc, errorMessage);
			}
		}
		
		string getErrorMessage() {
			return ifromStringz(sqlite3_errmsg(sqlite3_db_handle(pStmt)));
		}	
	}

	private sqlite3_stmt* pStmt;

	~this() {
		// Finalise any prepared statement
		finalise();
	}
	
	// https://www.sqlite.org/c3ref/finalize.html
	void finalise() {
		if (pStmt !is null) {
			// The sqlite3_finalize() function is called to delete a prepared statement
			sqlite3_finalize(pStmt);
			pStmt = null;
		}
	}

	void bind(int index, const(char)[] value) {
		reset();
		// https://www.sqlite.org/c3ref/bind_blob.html
		int rc = sqlite3_bind_text(pStmt, index, value.ptr, cast(int) value.length, SQLITE_STATIC);
		if (rc != SQLITE_OK) {
			throw new SqliteException(rc, getErrorMessage());
		}
	}

	Result exec() {
		reset();
		return Result(pStmt);
	}

	// Namespace queries must distinguish SQLITE_BUSY from an empty result.
	Result execStrictRead() {
		reset();
		return Result(pStmt, true);
	}
	
	private void reset() {
		// https://www.sqlite.org/c3ref/reset.html
		int rc = sqlite3_reset(pStmt);
		if (rc != SQLITE_OK) {
			throw new SqliteException(rc, getErrorMessage());
		}
	}
	
	string getErrorMessage() {
		return ifromStringz(sqlite3_errmsg(sqlite3_db_handle(pStmt)));
	}
}