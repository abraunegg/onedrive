// What is this module called?
module onedrive;

// What does this module require to function?
import core.stdc.stdlib: EXIT_SUCCESS, EXIT_FAILURE, exit;
import core.stdc.errno : ENAMETOOLONG;
import core.sys.posix.unistd : pathconf, _PC_NAME_MAX;
import core.memory;
import core.thread;
import core.time;
import core.sync.mutex;
import std.stdio;
import std.process;
import std.string;
import std.utf;
import std.file;
import std.exception;
import std.regex;
import std.json;
import std.algorithm;
import std.net.curl;
import std.datetime;
import std.path;
import std.conv;
import std.math;
import std.uri;
import std.array;

// Required for webhooks
import std.uuid;

// What other modules that we have created do we need to import?
import config;
import log;
import util;
import curlEngine;
import intune;
import localAuth;

// Downloads use a deterministic, same-directory '.partial' staging pathname. Multiple
// reconciliation workers can legitimately reach the download subsystem in parallel,
// however only one download transaction may own a given canonical pathname at a time.
// Keep that ownership enforcement here so sync.d does not need to know anything about
// the transport staging filename or its lifecycle.
private class DownloadPathLockEntry {
	Mutex mutex;
	size_t users;

	this() {
		mutex = new Mutex();
	}
}

private __gshared Mutex downloadPathRegistryMutex;
private __gshared DownloadPathLockEntry[string] downloadPathLocks;

shared static this() {
	downloadPathRegistryMutex = new Mutex();
}

private DownloadPathLockEntry acquireDownloadPathLock(string canonicalPath) {
	DownloadPathLockEntry entry;

	downloadPathRegistryMutex.lock();
	try {
		auto existingEntry = canonicalPath in downloadPathLocks;
		if (existingEntry is null) {
			entry = new DownloadPathLockEntry();
			downloadPathLocks[canonicalPath] = entry;
		} else {
			entry = *existingEntry;
		}
		entry.users++;
	} finally {
		downloadPathRegistryMutex.unlock();
	}

	entry.mutex.lock();
	return entry;
}

private void releaseDownloadPathLock(string canonicalPath, DownloadPathLockEntry entry) {
	entry.mutex.unlock();

	downloadPathRegistryMutex.lock();
	try {
		if (entry.users > 0) {
			entry.users--;
		}
		if (entry.users == 0) {
			downloadPathLocks.remove(canonicalPath);
		}
	} finally {
		downloadPathRegistryMutex.unlock();
	}
}

// Return a deterministic staging path without imposing the staging suffix's byte
// length on the canonical filename. Keep the legacy name whenever it fits so
// existing interrupted downloads remain resumable.
private string buildDownloadStagingPath(string filename) {
	enum string suffix = ".partial";
	enum string reservedPrefix = "~$";
	string parentPath = dirName(filename);
	string name = baseName(filename);

	// Query the destination directory, not the current working directory:
	// nested mount points can have different filename component limits.
	auto nameLimit = pathconf(parentPath.toStringz, _PC_NAME_MAX);
	size_t maxNameBytes = nameLimit > 0 ? cast(size_t) nameLimit : 255;
	if (name.length + suffix.length <= maxNameBytes) {
		return filename ~ suffix;
	}

	// '~$' is reserved by the existing Microsoft naming restrictions and is
	// also covered by the default skip_file rules. It separates the hashed
	// staging namespace from the legacy staging names of valid remote files.
	// Hash the complete, unmodified UTF-8 basename, not a truncated prefix.
	SHA256StreamHasher hasher;
	hasher.start();
	hasher.update(cast(const(ubyte)[]) name);
	string digest = hasher.finishHex();

	// Preserve at least 128 bits of the digest even on unusually restrictive
	// filesystems; never substitute a collision-prone short staging name.
	if (maxNameBytes < reservedPrefix.length + 32 + suffix.length) {
		throw new FileException(filename, ENAMETOOLONG);
	}
	size_t digestLength = min(digest.length, maxNameBytes - reservedPrefix.length - suffix.length);
	return buildPath(parentPath, reservedPrefix ~ digest[0 .. digestLength] ~ suffix);
}

// Neutral facts about a completed download staging file. onedrive.d owns the staging
// pathname and therefore generates any on-disk hashes that sync.d needs for integrity
// inspection. The decision whether those values are acceptable remains exclusively in
// sync.d; this structure intentionally contains no Graph comparison or policy result.
struct DownloadCommitInfo {
	long size;
	SysTime transferEndTime;
	bool hasStreamedQuickXorHash;
	string streamedQuickXorHash;
	string generatedQuickXorHash;
	string generatedSHA256Hash;
}

// Define the 'OneDriveException' class
class OneDriveException : Exception {
	// https://docs.microsoft.com/en-us/onedrive/developer/rest-api/concepts/errors
	int httpStatusCode;
	const CurlResponse response;
	private JSONValue _error;

	// Public property to access the JSON error
	@property JSONValue error() const {
		return _error;
	}

	this(int httpStatusCode, string reason, const CurlResponse response, string file = __FILE__, size_t line = __LINE__) {
		this.httpStatusCode = httpStatusCode;
		this.response = response;
		this._error = response.json();

		string msg;
		if (this.httpStatusCode == 9999) {
			msg = format(
				"OneDrive operation failed before a valid HTTP response status was available (%s)\n%s",
				reason,
				toJSON(_error, true)
			);
		} else {
			msg = format(
				"HTTP request returned status code %d (%s)\n%s",
				httpStatusCode,
				reason,
				toJSON(_error, true)
			);
		}

		super(msg, file, line);
	}

	this(int httpStatusCode, string reason, string file = __FILE__, size_t line = __LINE__) {
		this.httpStatusCode = httpStatusCode;
		this.response = null;

		string msg;
		if (this.httpStatusCode == 9999) {
			msg = format(
				"OneDrive operation failed before a valid HTTP response status was available (%s)",
				reason
			);
		} else {
			msg = format(
				"HTTP request returned status code %d (%s)",
				httpStatusCode,
				reason
			);
		}

		super(msg, file, line);
	}
}

// Authentication failures from the resource token endpoint are not upload-session
// failures (in particular, a token endpoint 404 must not recreate an upload session).
private class SharePointAuthenticationException : OneDriveException {
	this(string reason) { super(401, reason); }
}

// Only HTTPS SharePoint Online transfer URLs without a legacy URL credential
// require the additional bearer token. Do not infer the resource from a drive ID.
private string sharePointTransferResource(string url, string suffix) {
	if (!url.startsWith("https://")) return "";
	auto slash = url[8 .. $].indexOf('/');
	if (slash < 0) return "";
	auto pathStart = cast(size_t)(slash + 8);
	string host = url[8 .. pathStart].toLower();
	if (suffix.empty || !host.endsWith(suffix) || host.length <= suffix.length) return "";
	string tenant = host[0 .. $ - suffix.length];
	foreach (char c; tenant) {
		if (!((c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '-')) return "";
	}
	if (tenant[0] == '-' || tenant[$ - 1] == '-') return "";
	// Reject userinfo, ports, fragments and ambiguous URL representations.
	foreach (char c; url) {
		if (c <= 0x20 || c == 0x7f || c == '\\' || c == '#') return "";
	}
	auto queryStart = url.indexOf('?');
	if (queryStart < 0 || cast(size_t) queryStart < pathStart) return "";
	string path = url[pathStart .. queryStart];
	if (!path.endsWith("/_layouts/15/download.aspx") && !path.endsWith("/uploadSession")) return "";
	foreach (string parameter; url[queryStart + 1 .. $].split("&")) {
		auto equals = parameter.indexOf('=');
		string name = equals < 0 ? parameter : parameter[0 .. equals];
		// Preserve legacy authentication when the URL already carries a credential.
		if (name.toLower() == "tempauth" || name.toLower() == "access_token") return "";
	}
	return "https://" ~ host;
}


// Define the 'OneDriveError' class
class OneDriveError: Error {
	this(string msg) {
		super(msg);
	}
}

// Define the 'OneDriveApi' class
class OneDriveApi {
	// Class variables that use other classes
	ApplicationConfig appConfig;
	CurlEngine curlEngine;
	CurlResponse response;

	// API Endpoint Constants
	immutable string defaultDriveUrlAPIEndpoint = "/v1.0/me/drive";
	immutable string defaultDriveByIdUrlAPIEndpoint = "/v1.0/drives/";
	immutable string defaultItemByIdUrlAPIEndpoint = "/v1.0/me/drive/items/";
	immutable string defaultItemByPathUrlAPIEndpoint = "/v1.0/me/drive/root:/";
	immutable string defaultSiteSearchUrlAPIEndpoint = "/v1.0/sites?search";
	immutable string defaultSiteDriveUrlAPIEndpoint = "/v1.0/sites/";
	immutable string defaultSubscriptionUrlAPIEndpoint = "/v1.0/subscriptions";
	immutable string defaultSearchQueryUrlAPIEndpoint = "/v1.0/search/query";

	// Class variables
	string clientId = "";
	string companyName = "";
	string authUrl = "";
	string deviceAuthUrl = "";
	string redirectUrl = "";
	string tokenUrl = "";
	string driveUrl = "";
	string driveByIdUrl = "";
	string itemByIdUrl = "";
	string itemByPathUrl = "";
	string siteSearchUrl = "";
	string siteDriveUrl = "";
	string subscriptionUrl = "";
	string tenantId = "";
	string authScope = "";
	string searchQueryUrl = "";
	const(char)[] refreshToken = "";
	bool dryRun = false;
	bool keepAlive = false;

	this(ApplicationConfig appConfig) {
		// Configure the class variable to consume the application configuration
		this.appConfig = appConfig;
		this.curlEngine = null;
		this.response = null;
		// Configure the major API Query URL's, based on using application configuration
		// These however can be updated by config option 'azure_ad_endpoint', thus handled differently

		// Drive Queries
		driveUrl = appConfig.globalGraphEndpoint ~ defaultDriveUrlAPIEndpoint;
		driveByIdUrl = appConfig.globalGraphEndpoint ~ defaultDriveByIdUrlAPIEndpoint;

		// Item Queries
		itemByIdUrl = appConfig.globalGraphEndpoint ~ defaultItemByIdUrlAPIEndpoint;
		itemByPathUrl = appConfig.globalGraphEndpoint ~ defaultItemByPathUrlAPIEndpoint;

		// Office 365 / SharePoint Queries
		siteSearchUrl = appConfig.globalGraphEndpoint ~ defaultSiteSearchUrlAPIEndpoint;
		siteDriveUrl = appConfig.globalGraphEndpoint ~ defaultSiteDriveUrlAPIEndpoint;

		// Subscriptions
		subscriptionUrl = appConfig.globalGraphEndpoint ~ defaultSubscriptionUrlAPIEndpoint;
		
		// Search Queries
		searchQueryUrl = appConfig.globalGraphEndpoint ~ defaultSearchQueryUrlAPIEndpoint;
	}

	// The destructor should only clean up resources owned directly by this instance
	~this() {
		if (response !is null) {
			object.destroy(response); // calls class CurlResponse destructor
			response = null;
		}

		if (curlEngine !is null) {
			object.destroy(curlEngine); // calls class CurlEngine destructor
			curlEngine = null;
		}

		if (appConfig !is null) {
			appConfig = null;
		}
	}

	// Configure the active CurlEngine using the current application settings
	private void initialiseCurlEngine(CurlEngine engine = null) {
		if (engine is null) engine = curlEngine;
		engine.initialise(appConfig.getValueLong("dns_timeout"), appConfig.getValueLong("connect_timeout"), appConfig.getValueLong("data_timeout"), appConfig.getValueLong("operation_timeout"), appConfig.defaultMaxRedirects, appConfig.getValueBool("debug_https"), appConfig.getValueString("user_agent"), appConfig.getValueBool("force_http_11"), appConfig.getValueLong("rate_limit"), appConfig.getValueLong("ip_protocol_version"), appConfig.getValueLong("max_curl_idle"), keepAlive);
	}

	// Discard the current CurlEngine and replace it with a newly constructed instance
	private void replaceCurlEngine() {
		if (curlEngine !is null) {
			if (debugLogging) {addLogEntry("Discarding CurlEngine instance ID: " ~ curlEngine.internalThreadId, ["debug"]);}

			// Detach the shared response object before destroying the engine.
			// OneDriveApi retains the response so the existing retry delegate can reuse it.
			curlEngine.cleanup();
			object.destroy(curlEngine);
			curlEngine = null;
		}

		// Deliberately bypass the CurlEngine pool: recovery from a CA read failure
		// requires a completely new libcurl handle.
		curlEngine = new CurlEngine;
		initialiseCurlEngine();

		if (debugLogging) {addLogEntry("Replacement CurlEngine instance ID: " ~ curlEngine.internalThreadId, ["debug"]);}
	}

	// Identify libcurl error 77 wording used by supported libcurl versions
	private bool isCurlCACertificateReadError(string errorMessage) {
		return canFind(errorMessage, "Problem with the SSL CA cert (path? access rights?)") ||
			canFind(errorMessage, "Problem with reading the SSL CA cert (path? access rights?)");
	}

	// Initialise the OneDrive API class
	bool initialise(bool keepAlive=true) {
		// Initialise the curl engine
		this.keepAlive = keepAlive;
		if (curlEngine is null) {
			curlEngine = getCurlInstance();
			initialiseCurlEngine();

			// WebSocket capability available in OS cURL version
			if (!appConfig.websocketSupportCheckDone) {
				// Check the underlying cURL capability to support websockets
				if (debugLogging) {addLogEntry("Checking cURL Websocket support ...", ["debug"]);}
				bool websocketSupport = curlSupportsWebSockets();
				if (debugLogging) {addLogEntry("Checked cURL Websocket support = " ~ to!string(websocketSupport), ["debug"]);}

				// Update appConfig flags
				appConfig.curlSupportsWebSockets = websocketSupport;
				appConfig.websocketSupportCheckDone = true;

				// Notify user if cURL version is too old to support websockets, but only if we are in --monitor mode, as this is where this is used
				// Are we doing a --monitor operation?
				if (appConfig.getValueBool("monitor")) {
					if (!websocketSupport) {
						// cURL/libcurl version is too old
						addLogEntry();
						addLogEntry("WARNING: Your libcurl version is too old for WebSocket support. Please upgrade to libcurl 7.86.0 or newer.");
						addLogEntry("         The near real-time processing of online changes cannot be enabled on your system.");
						addLogEntry();
					}
				}
			}
		}

		// Authorised value to return
		bool authorised = false;

		// Did the user specify --dry-run
		dryRun = appConfig.getValueBool("dry_run");

		// Set clientId to use the configured 'application_id'
		clientId = appConfig.getValueString("application_id");
		if (clientId != appConfig.defaultApplicationId) {
			// a custom 'application_id' was set
			companyName = "custom_application";
		}

		// Do we have a custom Azure Tenant ID?
		if (!appConfig.getValueString("azure_tenant_id").empty) {
			// Use the value entered by the user
			tenantId = appConfig.getValueString("azure_tenant_id");
		} else {
			// set to common
			tenantId = "common";
		}

		// Configure the authentication scope
		if (appConfig.getValueBool("read_only_auth_scope")) {
			// read-only authentication scopes has been requested
			if (appConfig.getValueBool("use_device_auth")) {
				authScope = "&scope=Files.Read%20Files.Read.All%20Sites.Read.All%20offline_access";
			} else {
				authScope = "&scope=Files.Read%20Files.Read.All%20Sites.Read.All%20offline_access&response_type=code&prompt=login&redirect_uri=";
			}
		} else {
			// read-write authentication scopes will be used (default)
			if (appConfig.getValueBool("use_device_auth")) {
				authScope = "&scope=Files.ReadWrite%20Files.ReadWrite.All%20Sites.ReadWrite.All%20offline_access";
			} else {
				authScope = "&scope=Files.ReadWrite%20Files.ReadWrite.All%20Sites.ReadWrite.All%20offline_access&response_type=code&prompt=login&redirect_uri=";
			}
		}

		// Configure Azure AD endpoints if 'azure_ad_endpoint' is configured
		string azureConfigValue = appConfig.getValueString("azure_ad_endpoint");
		switch(azureConfigValue) {
			case "":
				if (tenantId == "common") {
					if (!appConfig.apiWasInitialised) addLogEntry("Configuring Global Azure AD Endpoints");
				} else {
					if (!appConfig.apiWasInitialised) addLogEntry("Configuring Global Azure AD Endpoints - Single Tenant Application");
				}
				// Authentication
				authUrl = appConfig.globalAuthEndpoint ~ "/" ~ tenantId ~ "/oauth2/v2.0/authorize";
				deviceAuthUrl = appConfig.globalAuthEndpoint ~ "/" ~ tenantId ~ "/oauth2/v2.0/devicecode";
				tokenUrl = appConfig.globalAuthEndpoint ~ "/" ~ tenantId ~ "/oauth2/v2.0/token";

				// Redirect URL
				if (clientId == appConfig.defaultApplicationId) {
					// application_id == default
					// The default application registration uses the common native-client redirect URI.
					// Do not tenant-substitute this URI when azure_tenant_id is configured.
					redirectUrl = appConfig.globalAuthEndpoint ~ "/common/oauth2/nativeclient";
				} else {
					// custom application_id
					// Preserve existing behaviour for custom application registrations.
					redirectUrl = appConfig.globalAuthEndpoint ~ "/" ~ tenantId ~ "/oauth2/nativeclient";
				}
				
				break;
			case "USL4":
				if (!appConfig.apiWasInitialised) addLogEntry("Configuring Azure AD for US Government Endpoints");
				// Authentication
				authUrl = appConfig.usl4AuthEndpoint ~ "/" ~ tenantId ~ "/oauth2/v2.0/authorize";
				deviceAuthUrl = appConfig.usl4AuthEndpoint ~ "/" ~ tenantId ~ "/oauth2/v2.0/devicecode";
				tokenUrl = appConfig.usl4AuthEndpoint ~ "/" ~ tenantId ~ "/oauth2/v2.0/token";
				if (clientId == appConfig.defaultApplicationId) {
					// application_id == default
					if (debugLogging) {addLogEntry("USL4 AD Endpoint but default application_id, redirectUrl needs to be aligned to globalAuthEndpoint", ["debug"]);}
					redirectUrl = appConfig.globalAuthEndpoint ~ "/" ~ tenantId ~ "/oauth2/nativeclient";
				} else {
					// custom application_id
					redirectUrl = appConfig.usl4AuthEndpoint ~ "/" ~ tenantId ~ "/oauth2/nativeclient";
				}

				// Drive Queries
				driveUrl = appConfig.usl4GraphEndpoint ~ defaultDriveUrlAPIEndpoint;
				driveByIdUrl = appConfig.usl4GraphEndpoint ~ defaultDriveByIdUrlAPIEndpoint;
				// Item Queries
				itemByIdUrl = appConfig.usl4GraphEndpoint ~ defaultItemByIdUrlAPIEndpoint;
				itemByPathUrl = appConfig.usl4GraphEndpoint ~ defaultItemByPathUrlAPIEndpoint;
				// Office 365 / SharePoint Queries
				siteSearchUrl = appConfig.usl4GraphEndpoint ~ defaultSiteSearchUrlAPIEndpoint;
				siteDriveUrl = appConfig.usl4GraphEndpoint ~ defaultSiteDriveUrlAPIEndpoint;
				// Subscriptions
				subscriptionUrl = appConfig.usl4GraphEndpoint ~ defaultSubscriptionUrlAPIEndpoint;
				// Search Queries
				searchQueryUrl = appConfig.usl4GraphEndpoint ~ defaultSearchQueryUrlAPIEndpoint;
				break;
			case "USL5":
				if (!appConfig.apiWasInitialised) addLogEntry("Configuring Azure AD for US Government Endpoints (DOD)");
				// Authentication
				authUrl = appConfig.usl5AuthEndpoint ~ "/" ~ tenantId ~ "/oauth2/v2.0/authorize";
				deviceAuthUrl = appConfig.usl5AuthEndpoint ~ "/" ~ tenantId ~ "/oauth2/v2.0/devicecode";
				tokenUrl = appConfig.usl5AuthEndpoint ~ "/" ~ tenantId ~ "/oauth2/v2.0/token";
				if (clientId == appConfig.defaultApplicationId) {
					// application_id == default
					if (debugLogging) {addLogEntry("USL5 AD Endpoint but default application_id, redirectUrl needs to be aligned to globalAuthEndpoint", ["debug"]);}
					redirectUrl = appConfig.globalAuthEndpoint ~ "/" ~ tenantId ~ "/oauth2/nativeclient";
				} else {
					// custom application_id
					redirectUrl = appConfig.usl5AuthEndpoint ~ "/" ~ tenantId ~ "/oauth2/nativeclient";
				}

				// Drive Queries
				driveUrl = appConfig.usl5GraphEndpoint ~ defaultDriveUrlAPIEndpoint;
				driveByIdUrl = appConfig.usl5GraphEndpoint ~ defaultDriveByIdUrlAPIEndpoint;
				// Item Queries
				itemByIdUrl = appConfig.usl5GraphEndpoint ~ defaultItemByIdUrlAPIEndpoint;
				itemByPathUrl = appConfig.usl5GraphEndpoint ~ defaultItemByPathUrlAPIEndpoint;
				// Office 365 / SharePoint Queries
				siteSearchUrl = appConfig.usl5GraphEndpoint ~ defaultSiteSearchUrlAPIEndpoint;
				siteDriveUrl = appConfig.usl5GraphEndpoint ~ defaultSiteDriveUrlAPIEndpoint;
				// Subscriptions
				subscriptionUrl = appConfig.usl5GraphEndpoint ~ defaultSubscriptionUrlAPIEndpoint;
				// Search Queries
				searchQueryUrl = appConfig.usl5GraphEndpoint ~ defaultSearchQueryUrlAPIEndpoint;
				break;
			case "DE":
				if (!appConfig.apiWasInitialised) addLogEntry("Configuring Azure AD Germany");
				// Authentication
				authUrl = appConfig.deAuthEndpoint ~ "/" ~ tenantId ~ "/oauth2/v2.0/authorize";
				deviceAuthUrl = appConfig.deAuthEndpoint ~ "/" ~ tenantId ~ "/oauth2/v2.0/devicecode";
				tokenUrl = appConfig.deAuthEndpoint ~ "/" ~ tenantId ~ "/oauth2/v2.0/token";
				if (clientId == appConfig.defaultApplicationId) {
					// application_id == default
					if (debugLogging) {addLogEntry("DE AD Endpoint but default application_id, redirectUrl needs to be aligned to globalAuthEndpoint", ["debug"]);}
					redirectUrl = appConfig.globalAuthEndpoint ~ "/" ~ tenantId ~ "/oauth2/nativeclient";
				} else {
					// custom application_id
					redirectUrl = appConfig.deAuthEndpoint ~ "/" ~ tenantId ~ "/oauth2/nativeclient";
				}

				// Drive Queries
				driveUrl = appConfig.deGraphEndpoint ~ defaultDriveUrlAPIEndpoint;
				driveByIdUrl = appConfig.deGraphEndpoint ~ defaultDriveByIdUrlAPIEndpoint;
				// Item Queries
				itemByIdUrl = appConfig.deGraphEndpoint ~ defaultItemByIdUrlAPIEndpoint;
				itemByPathUrl = appConfig.deGraphEndpoint ~ defaultItemByPathUrlAPIEndpoint;
				// Office 365 / SharePoint Queries
				siteSearchUrl = appConfig.deGraphEndpoint ~ defaultSiteSearchUrlAPIEndpoint;
				siteDriveUrl = appConfig.deGraphEndpoint ~ defaultSiteDriveUrlAPIEndpoint;
				// Subscriptions
				subscriptionUrl = appConfig.deGraphEndpoint ~ defaultSubscriptionUrlAPIEndpoint;
				// Search Queries
				searchQueryUrl = appConfig.deGraphEndpoint ~ defaultSearchQueryUrlAPIEndpoint;
				break;
			case "CN":
				if (!appConfig.apiWasInitialised) addLogEntry("Configuring AD China operated by VNET");
				// Authentication
				authUrl = appConfig.cnAuthEndpoint ~ "/" ~ tenantId ~ "/oauth2/v2.0/authorize";
				deviceAuthUrl = appConfig.cnAuthEndpoint ~ "/" ~ tenantId ~ "/oauth2/v2.0/devicecode";
				tokenUrl = appConfig.cnAuthEndpoint ~ "/" ~ tenantId ~ "/oauth2/v2.0/token";
				if (clientId == appConfig.defaultApplicationId) {
					// application_id == default
					if (debugLogging) {addLogEntry("CN AD Endpoint but default application_id, redirectUrl needs to be aligned to globalAuthEndpoint", ["debug"]);}
					redirectUrl = appConfig.globalAuthEndpoint ~ "/" ~ tenantId ~ "/oauth2/nativeclient";
				} else {
					// custom application_id
					redirectUrl = appConfig.cnAuthEndpoint ~ "/" ~ tenantId ~ "/oauth2/nativeclient";
				}

				// Drive Queries
				driveUrl = appConfig.cnGraphEndpoint ~ defaultDriveUrlAPIEndpoint;
				driveByIdUrl = appConfig.cnGraphEndpoint ~ defaultDriveByIdUrlAPIEndpoint;
				// Item Queries
				itemByIdUrl = appConfig.cnGraphEndpoint ~ defaultItemByIdUrlAPIEndpoint;
				itemByPathUrl = appConfig.cnGraphEndpoint ~ defaultItemByPathUrlAPIEndpoint;
				// Office 365 / SharePoint Queries
				siteSearchUrl = appConfig.cnGraphEndpoint ~ defaultSiteSearchUrlAPIEndpoint;
				siteDriveUrl = appConfig.cnGraphEndpoint ~ defaultSiteDriveUrlAPIEndpoint;
				// Subscriptions
				subscriptionUrl = appConfig.cnGraphEndpoint ~ defaultSubscriptionUrlAPIEndpoint;
				// Search Queries
				searchQueryUrl = appConfig.cnGraphEndpoint ~ defaultSearchQueryUrlAPIEndpoint;
				break;
			// Default - all other entries
			default:
				if (!appConfig.apiWasInitialised) addLogEntry("Unknown Azure AD Endpoint request - using Global Azure AD Endpoints");
		}

		// Apply a configured 'drive_id' after endpoint selection so national-cloud
		// endpoint setup cannot overwrite the explicitly configured drive target.
		if (!appConfig.getValueString("drive_id").empty) {
			// Update base URL's
			driveUrl = driveByIdUrl ~ appConfig.getValueString("drive_id");
			itemByIdUrl = driveUrl ~ "/items";
			itemByPathUrl = driveUrl ~ "/root:/";
		}

		// Has the application been authenticated?
		// How do we authenticate - provided auth command, standard method or via Intune?
		if (appConfig.getValueBool("use_intune_sso") || !appConfig.getValueString("auth_token_command").empty) {
			// Authenticate via Intune or auth command
			if (appConfig.accessToken.empty) {
				// No authentication via intune or auth command yet
				authorised = authorise();
			} else {
				// We are already authenticated
				authorised = true;
			}
		} else {
			// Authenticate via standard method
			if (!exists(appConfig.refreshTokenFilePath)) {
				if (debugLogging) {addLogEntry("Application has no 'refresh_token' thus needs to be authenticated", ["debug"]);}
				authorised = authorise();
			} else {
				// Try and read the value from the appConfig if it is set, rather than trying to read the value from disk
				if (!appConfig.refreshToken.empty) {
					if (debugLogging) {addLogEntry("Read token from appConfig memory space", ["debug"]);}
					refreshToken = strip(appConfig.refreshToken);
					authorised = true;
				} else {
					// Try and read the file from disk
					try {
						refreshToken = strip(readText(appConfig.refreshTokenFilePath));
						// is the refresh_token empty?
						if (refreshToken.empty) {
							addLogEntry("RefreshToken file exists but is empty: " ~ appConfig.refreshTokenFilePath);
							authorised = authorise();
						} else {
							// Existing token not empty
							authorised = true;
							// update appConfig.refreshToken
							appConfig.refreshToken = refreshToken;
						}
					} catch (FileException exception) {
						authorised = authorise();
					} catch (std.utf.UTFException exception) {
						// path contains characters which generate a UTF exception
						addLogEntry("Cannot read refreshToken from: " ~ appConfig.refreshTokenFilePath);
						addLogEntry("  Error Reason:" ~ exception.msg);
						authorised = false;
					}
				}

				if (refreshToken.empty) {
					// PROBLEM ... CODING TO DO ??????????
					if (debugLogging) {addLogEntry("DEBUG: refreshToken is empty !!!!!!!!!!", ["debug"]);}
				}
			}
		}

		// Return if we are authorised
		if (debugLogging) {addLogEntry("Authorised State: " ~ to!string(authorised), ["debug"]);}
		return authorised;
	}

	// If the API has been configured correctly, print the items that been configured
	void debugOutputConfiguredAPIItems() {
		// Debug output of configured URL's
		// Application Identification
		if (debugLogging) {
			addLogEntry("Configured clientId           " ~ clientId, ["debug"]);
			addLogEntry("Configured userAgent          " ~ appConfig.getValueString("user_agent"), ["debug"]);
			// Authentication
			addLogEntry("Configured authScope:         " ~ authScope, ["debug"]);
			addLogEntry("Configured authUrl:           " ~ authUrl, ["debug"]);
			addLogEntry("Configured redirectUrl:       " ~ redirectUrl, ["debug"]);
			addLogEntry("Configured tokenUrl:          " ~ tokenUrl, ["debug"]);
			// Drive Queries
			addLogEntry("Configured driveUrl:          " ~ driveUrl, ["debug"]);
			addLogEntry("Configured driveByIdUrl:      " ~ driveByIdUrl, ["debug"]);
			// Item Queries
			addLogEntry("Configured itemByIdUrl:       " ~ itemByIdUrl, ["debug"]);
			addLogEntry("Configured itemByPathUrl:     " ~ itemByPathUrl, ["debug"]);
			// SharePoint Queries
			addLogEntry("Configured siteSearchUrl:     " ~ siteSearchUrl, ["debug"]);
			addLogEntry("Configured siteDriveUrl:      " ~ siteDriveUrl, ["debug"]);
			// Search Queries
			addLogEntry("Configured searchQueryUrl:    " ~ searchQueryUrl, ["debug"]);
		}
	}

	// Release CurlEngine bask to the Curl Engine Pool
	void releaseCurlEngine() {
		// Log that this was called
		if ((debugLogging) && (debugHTTPSResponse)) {addLogEntry("OneDrive API releaseCurlEngine() Called", ["debug"]);}

		// Release curl instance back to the pool
		if (curlEngine !is null) {
			curlEngine.releaseEngine();
			curlEngine = null;
		}
		// Release the response
		response = null;
	}

	// Explicit read-only Graph scopes for both silent and interactive broker requests.
	// A null list retains the broker's existing read-write request.
	private string[] graphBrokerScopes() {
		if (appConfig.getValueBool("read_only_auth_scope")) {
			if (debugLogging) {addLogEntry("SSO Graph requested scopes: Files.Read Files.Read.All Sites.Read.All", ["debug"]);}
			return ["Files.Read", "Files.Read.All", "Sites.Read.All"];
		}
		if (debugLogging) {addLogEntry("SSO Graph requested scopes: Files.ReadWrite Files.ReadWrite.All Sites.ReadWrite.All", ["debug"]);}
		return null;
	}

	// Authenticate this client against Microsoft OneDrive API using one of the 4 authentication methods this client supports
	bool authorise() {
		// Set this function name
		string thisFunctionName = format("%s.%s", strip(__MODULE__) , strip(getFunctionName!({})));

		// Has the client been configured to use Intune SSO via Microsoft Identity Broker (microsoft-identity-broker) dbus session
		if (appConfig.getValueBool("use_intune_sso")) {
			// The client is configured to use Intune SSO via Microsoft Identity Broker dbus session
			if (appConfig.intuneAccountDetails.empty) {
				if (exists(appConfig.intuneAccountDetailsFilePath)) {
					try {
						appConfig.intuneAccountDetails = strip(readText(appConfig.intuneAccountDetailsFilePath));
					} catch (FileException exception) {
						displayFileSystemErrorMessage(exception.msg, "OneDriveApi.generateNewAccessToken", appConfig.intuneAccountDetailsFilePath);
					}
				}
				if (appConfig.intuneAccountDetails.empty) {
					appConfig.intuneAccountDetails = recoverIntuneAccountDataFromBroker(true);
				}
			}
			// Do we have a saved account file?
			if (!exists(appConfig.intuneAccountDetailsFilePath)) {
				// No file exists locally
				auto intuneAuthResult = acquire_token_interactive(clientId, redirectUrl, authUrl, graphBrokerScopes());
				JSONValue intuneBrokerJSONData = intuneAuthResult.brokerTokenResponse;

				// Is the response JSON data valid?
				if ((intuneBrokerJSONData.type() == JSONType.object)) {
					// Does the JSON data have the required authentication elements:
					// - accessToken
					// - account
					// - expiresOn
					if ((hasAccessTokenData(intuneBrokerJSONData)) && (hasUsableIntuneAccountData(intuneBrokerJSONData)) && (hasExpiresOn(intuneBrokerJSONData))) {
						// Details exist
						processIntuneResponse(intuneBrokerJSONData);
						// Return that we are authenticated
						return true;
					} else {
						// no ... expected values not available
						addLogEntry("Required JSON elements are not present in the broker JSON response");
						return false;
					}
				} else {
					// Not a valid JSON response
					addLogEntry("Invalid broker JSON response when attempting access authentication");
					return false;
				}
			} else {
				// The account information is available in a saved file. Read this file in and attempt a silent authentication
				try {
					appConfig.intuneAccountDetails = strip(readText(appConfig.intuneAccountDetailsFilePath));

					// Is the 'intune_account' empty?
					if (appConfig.intuneAccountDetails.empty) {
						addLogEntry("The 'intune_account' file exists but is empty: " ~ appConfig.intuneAccountDetailsFilePath);
						// No .. remove the file and perform the interactive authentication
						safeRemove(appConfig.intuneAccountDetailsFilePath);
						if (exists(appConfig.intuneAccountDetailsFilePath)) {
							addLogEntry("Unable to remove the invalid 'intune_account' file: " ~ appConfig.intuneAccountDetailsFilePath);
							return false;
						}
						// Attempt interactive authentication
						return authorise();
					} else {
						// We have loaded some Intune Account details, try and use them
						auto intuneAuthResult = acquire_token_silently(appConfig.intuneAccountDetails, clientId, redirectUrl, authUrl, graphBrokerScopes());
						JSONValue intuneBrokerJSONData = intuneAuthResult.brokerTokenResponse;
						// Is the JSON data valid?
						if ((intuneBrokerJSONData.type() == JSONType.object)) {
							// Does the JSON data have the required authentication elements:
							// - accessToken
							// - account (embedded or recoverable via broker)
							// - expiresOn
							if ((hasAccessTokenData(intuneBrokerJSONData)) && (hasUsableIntuneAccountData(intuneBrokerJSONData)) && (hasExpiresOn(intuneBrokerJSONData))) {
								// Details exist
								processIntuneResponse(intuneBrokerJSONData);
								// Return that we are authenticated
								return true;
							} else {
								// Broker 3.x can return an error payload for silent auth even when account details are valid.
								// Fall back to the interactive broker flow rather than hard failing.
								if (debugLogging) {addLogEntry("Cached SSO silent authentication failed or returned an incomplete broker token response - falling back to interactive SSO authentication", ["debug"]);}
								auto interactiveAuthResult = acquire_token_interactive(clientId, redirectUrl, authUrl, graphBrokerScopes());
								JSONValue interactiveBrokerJSONData = interactiveAuthResult.brokerTokenResponse;
								if ((interactiveBrokerJSONData.type() == JSONType.object)) {
									if ((hasAccessTokenData(interactiveBrokerJSONData)) && (hasUsableIntuneAccountData(interactiveBrokerJSONData)) && (hasExpiresOn(interactiveBrokerJSONData))) {
										processIntuneResponse(interactiveBrokerJSONData);
										return true;
									} else {
										addLogEntry("Required JSON elements are not present in the broker JSON response");
										return false;
									}
								} else {
									addLogEntry("Invalid broker JSON response when attempting fallback interactive authentication");
									return false;
								}
							}
						} else {
							// No .. remove the file and perform the interactive authentication
							safeRemove(appConfig.intuneAccountDetailsFilePath);
							if (exists(appConfig.intuneAccountDetailsFilePath)) {
								addLogEntry("Unable to remove the invalid 'intune_account' file: " ~ appConfig.intuneAccountDetailsFilePath);
								return false;
							}
							// Attempt interactive authentication
							return authorise();
						}
					}
				} catch (FileException exception) {
					return false;
				} catch (std.utf.UTFException exception) {
					// path contains characters which generate a UTF exception
					addLogEntry("Cannot read 'intune_account' file on disk from: " ~ appConfig.intuneAccountDetailsFilePath);
					addLogEntry("  Error Reason:" ~ exception.msg);
					return false;
				}
			}
		} else if (!appConfig.getValueString("auth_token_command").empty) {
			// Has the client been configured to authenticate by running an arbitrary command
			return runAuthTokenCommand();
		} else {
			// There are 2 options here for normal authentication flow
			// 1. Use OAuth2 Device Authorisation Flow
			// 2. Use OAuth2 Interactive Authorisation Flow (application default)
			string authoriseApplicationRequest = "Please authorise this application by visiting the following URL:\n";

			if (appConfig.getValueBool("use_device_auth")) {
				// Use OAuth2 Device Authorisation Flow
				// * deviceAuthUrl: Should already be configured based on client configuration
				// * tokenUrl: Should already be configured based on client configuration
				// * authScope: Should already be configured with the correct auth scopes
				string deviceAuthPostData = "client_id=" ~ clientId ~ authScope;

				// Initiating Device Code Request
				JSONValue deviceAuthResponse = initiateDeviceAuthorisation(deviceAuthPostData);

				// Was a valid JSON response provided?
				if (deviceAuthResponse.type() == JSONType.object) {
					// A valid JSON was returned
					// Extract required values
					string deviceCode = deviceAuthResponse["device_code"].str;
					string deviceAuthUrl = deviceAuthResponse["verification_uri"].str;
					string userCode = deviceAuthResponse["user_code"].str;
					long expiresIn = deviceAuthResponse["expires_in"].integer;
					long pollInterval = deviceAuthResponse["interval"].integer;
					SysTime expiresAt = Clock.currTime + dur!"seconds"(expiresIn);
					expiresAt.fracSecs = Duration.zero;

					// Display the required items for the user to action
					addLogEntry();
					addLogEntry(authoriseApplicationRequest, ["consoleOnly"]);
					addLogEntry(deviceAuthUrl ~ "\n", ["consoleOnly"]);
					addLogEntry("Enter the following code when prompted: " ~ userCode, ["consoleOnly"]);
					addLogEntry();
					addLogEntry("This code expires at: " ~ to!string(expiresAt), ["consoleOnly"]);
					addLogEntry();

					// JSON value to store the poll response data
					JSONValue deviceAuthPollResponse;

					// Construct the polling post submission data
					string pollPostData = format(
						"client_id=%s&grant_type=urn%%3Aietf%%3Aparams%%3Aoauth%%3Agrant-type%%3Adevice_code&device_code=%s",
						clientId,
						deviceCode
					);

					// Poll Microsoft API for authentication to be performed, until the expiry of this device authentication request
					while (Clock.currTime < expiresAt) {
						// Try the post to poll if the authentication has been done
						try {
							deviceAuthPollResponse = post(tokenUrl, pollPostData, null, true, "application/x-www-form-urlencoded");
							// No error ... break out of the loop so the returned data can be processed
							break;
						} catch (OneDriveException e) {
							// Get the polling error JSON response
							JSONValue errorResponse = e.error;
							string errorType;

							if ("error" in errorResponse) {
								errorType = errorResponse["error"].str;

								if (errorType == "authorization_pending") {
									// Calculate remaining time
									Duration timeRemaining = expiresAt - Clock.currTime;
									long minutes = timeRemaining.total!"minutes"();
									long seconds = timeRemaining.total!"seconds"() % 60;

									// Log countdown and status
									addLogEntry(format("[%02dm %02ds remaining] Still pending authorisation ...", minutes, seconds));
								} else if (errorType == "authorization_declined") {
									addLogEntry("Authorisation was declined by the user.");
									// return false if we get to this point
									// set 'use_device_auth' to false to fall back to interactive authentication flow
									appConfig.setValueBool("use_device_auth" , false);
									return false;
								} else if (errorType == "expired_token") {
									addLogEntry("Device code expired before authorisation was completed.");
									// return false if we get to this point
									// set 'use_device_auth' to false to fall back to interactive authentication flow
									appConfig.setValueBool("use_device_auth" , false);
									return false;
								} else {
									addLogEntry("Unhandled error during polling: " ~ errorType);
									// return false if we get to this point
									// set 'use_device_auth' to false to fall back to interactive authentication flow
									appConfig.setValueBool("use_device_auth" , false);
									return false;
								}
							} else {
								addLogEntry("Unexpected error response from token polling.");
								// return false if we get to this point
								// set 'use_device_auth' to false to fall back to interactive authentication flow
								appConfig.setValueBool("use_device_auth" , false);
								return false;
							}
						}

						// Sleep until next polling interval
						Thread.sleep(dur!"seconds"(pollInterval));
					}

					// Broken out of the polling loop
					// Was a valid JSON response provided?
					if (deviceAuthPollResponse.type() == JSONType.object) {
						// is the required 'access_token' available?
						if ("access_token" in deviceAuthPollResponse) {
							// We got the applicable access token
							addLogEntry("Access token acquired!");
							// Process this JSON data
							processAuthenticationJSON(deviceAuthPollResponse);
							// Return that we are authorised
							return true;
						}
					}

					// return false if we get to this point
					// set 'use_device_auth' to false to fall back to interactive authentication flow
					appConfig.setValueBool("use_device_auth" , false);
					return false;
				} else {
					// No valid JSON response was returned
					// set 'use_device_auth' to false to fall back to interactive authentication flow
					appConfig.setValueBool("use_device_auth" , false);
					return false;
				}
			} else {
				// Do we display the admin consent URL or the normal OAuth2 URL
				if (!appConfig.getValueBool("display_admin_consent_url")) {
					// Use OAuth2 Interactive Authorisation Flow (application default)
					char[] response;
					// What URL should be presented to the user to access
					string url = authUrl ~ "?client_id=" ~ clientId ~ authScope ~ redirectUrl;
					// Configure automated authentication if --auth-files authUrlFilePath:responseUrlFilePath is being used
					string authFilesString = appConfig.getValueString("auth_files");
					string authResponseString = appConfig.getValueString("auth_response");

					if (!authResponseString.empty) {
						// read the response from authResponseString
						response = cast(char[]) authResponseString;
					} else if (authFilesString != "") {
						string[] authFiles = authFilesString.split(":");
						string authUrlFilePath = authFiles[0];
						string responseUrlFilePath = authFiles[1];

						try {
							auto authUrlFile = File(authUrlFilePath, "w");
							authUrlFile.write(url);
							authUrlFile.close();
						} catch (FileException exception) {
							// There was a file system error
							// display the error message
							displayFileSystemErrorMessage(exception.msg, thisFunctionName, authUrlFilePath);
							// Must force exit here, allow logging to be done
							forceExit();
						} catch (ErrnoException exception) {
							// There was a file system error
							// display the error message
							displayFileSystemErrorMessage(exception.msg, thisFunctionName, authUrlFilePath);
							// Must force exit here, allow logging to be done
							forceExit();
						}

						// Log we are now waiting
						addLogEntry("Client requires authentication before proceeding. Waiting for --auth-files elements to be available.");

						while (!exists(responseUrlFilePath)) {
							Thread.sleep(dur!("msecs")(100));
						}

						// read response from provided from OneDrive
						try {
							response = cast(char[]) read(responseUrlFilePath);
						} catch (OneDriveException exception) {
							// exception generated
							displayOneDriveErrorMessage(exception.msg, thisFunctionName);
							return false;
						}

						// try to remove auth files one at a time
						try {
							std.file.remove(authUrlFilePath);

						} catch (FileException exception) {
							addLogEntry("Cannot remove --auth-files elements - details below");
							// There was a file system error - display the error message
							displayFileSystemErrorMessage(exception.msg, thisFunctionName, authUrlFilePath);
							return false;
						}

						try {
							std.file.remove(responseUrlFilePath);
						} catch (FileException exception) {
							addLogEntry("Cannot remove --auth-files elements - details below");
							// There was a file system error - display the error message
							displayFileSystemErrorMessage(exception.msg, thisFunctionName, responseUrlFilePath);
							return false;
						}
					} else {
						// If we are not running in --dry-run mode, prompt the user to authorise the application
						if (!appConfig.getValueBool("dry_run")) {
							// Prefer local loopback browser authentication when we are running under a GUI.
							// If this cannot be used, preserve the existing manual paste workflow.
							if (shouldAttemptLocalBrowserAuth(appConfig)) {
								string originalRedirectUrl = redirectUrl;
								ushort localAuthPort = findAvailableLocalAuthPort();
								// Only when a callback port is available, generate a unique, cryptographically secure OAuth 'state'
								// value for this authentication attempt. The value is used to validate the loopback redirect.
								string localAuthState = "";
								if (localAuthPort != 0) {
									try {
										localAuthState = generateCryptographicallySecureHexString(16);
									} catch (Exception e) {
										// Without a secure state value the local listener must not be used - use the manual workflow
										addLogEntry("Unable to generate a secure OAuth state value: " ~ e.msg, ["debug"]);
									}
								}
								if ((localAuthPort != 0) && !localAuthState.empty) {
									redirectUrl = buildLocalAuthRedirectUri(localAuthPort);
									url = authUrl ~ "?client_id=" ~ clientId ~ authScope ~ encodeComponent(redirectUrl) ~ "&state=" ~ localAuthState;
									addLogEntry();
									addLogEntry("Opening the Microsoft authorisation URL in your default browser ...", ["consoleOnly"]);
									addLogEntry("Waiting for the Microsoft authorisation response on " ~ redirectUrl, ["consoleOnly"]);
									// Sponsorship is displayed following successful graphical authentication,
									// including explicit --reauth.
									bool displaySponsorship = true;
									LocalAuthResponse localAuthResponse = performLocalBrowserAuth(url, localAuthPort, localAuthState, displaySponsorship,
										(string authCode) {
											return redeemToken(authCode, true);
										}
									);
									if (localAuthResponse.success) {
										appConfig.applicationAuthoriseResponseURIReceived = true;
										return true;
									}
									if (localAuthResponse.received && !localAuthResponse.code.empty && localAuthResponse.error.empty) {
										addLogEntry("Local browser authentication failed while completing OAuth token processing.", ["consoleOnly"]);
										return false;
									}
									addLogEntry("Local browser authentication did not complete successfully; falling back to manual redirect URI entry.", ["consoleOnly"]);
									if (!localAuthResponse.error.empty) {
										addLogEntry("Local browser authentication detail: " ~ localAuthResponse.error, ["debug"]);
									}
								}
								redirectUrl = originalRedirectUrl;
								url = authUrl ~ "?client_id=" ~ clientId ~ authScope ~ redirectUrl;
							}

							// Notify the user of the next step: visit the URL to authorise the client
							addLogEntry();
							addLogEntry(authoriseApplicationRequest, ["consoleOnly"]);
							addLogEntry(url ~ "\n", ["consoleOnly"]);

							// Prompt the user to paste the full redirect URI (copied from the browser after login)
							addLogEntry("After completing the authorisation in your browser, copy the full redirect URI (from the address bar) and paste it below.\n", ["consoleOnly"]);
							addLogEntry("Paste redirect URI here: ", ["consoleOnlyNoNewLine"]);

							// Read the user's pasted response URI
							readln(response);
							// Flag that a response URI has been received - at this point could be valid or invalid
							appConfig.applicationAuthoriseResponseURIReceived = true;
						} else {
							// The application cannot be authorised when using --dry-run as we have to write out the authentication data, which negates the whole 'dry-run' process
							addLogEntry();
							addLogEntry("The application requires authorisation, which involves saving authentication data on your system. Application authorisation cannot be completed when using the '--dry-run' option.");
							addLogEntry();
							addLogEntry("To authorise the application please use your original command without '--dry-run'.");
							addLogEntry();
							addLogEntry("To exclusively authorise the application without performing any additional actions, do not add '--sync' or '--monitor' to your command line.");
							addLogEntry();
							forceExit();
						}
					}

					// match the authorisation code
					auto c = matchFirst(strip(response), r"(?:[?&]code=)([^&]+)");

					if (c.empty) {
						addLogEntry("An empty or invalid response uri was entered");
						return false;
					}
					c.popFront(); // skip the whole match
					string authCode = decodeComponent(c.front);
					redeemToken(authCode);
					return true;
				} else {
					// Display the Microsoft Entra ID administrator consent URL for the configured tenant
					// https://login.microsoftonline.com/<azure_tenant_id>/v2.0/adminconsent?client_id=d50ca740-c83f-4d1b-b616-12c519384f0c&redirect_uri=https://login.microsoftonline.com/common/oauth2/nativeclient

					// Tenant Check
					if ((tenantId != "common") && (!appConfig.getValueString("azure_tenant_id").empty)) {
						// Tenant OK
					} else {
						// Tenant has not been configured
						addLogEntry();
						addLogEntry("ERROR: Unable to determine Microsoft Entra ID tenant. Please configure 'azure_tenant_id' with your tenant identifier.");
						addLogEntry();
						return false;
					}

					// Configure the authentication scope
					if (appConfig.getValueBool("read_only_auth_scope")) {
						// read-only authentication scopes has been requested
						authScope = "&scope=Files.Read%20Files.Read.All%20Sites.Read.All%20offline_access";
					} else {
						// read-write authentication scopes will be used (default)
						authScope = "&scope=Files.ReadWrite%20Files.ReadWrite.All%20Sites.ReadWrite.All%20offline_access";
					}

					// Build the required consent URL
					string consent_url = "https://login.microsoftonline.com/" ~ tenantId ~ "/v2.0/adminconsent?client_id=" ~ clientId ~ authScope ~ "&redirect_uri=https://login.microsoftonline.com/common/oauth2/nativeclient";

					// Display the required URL
					addLogEntry();
					addLogEntry("Please authorise this application by visiting the following Microsoft Entra ID admin consent URL: ");
					addLogEntry();
					addLogEntry(consent_url);
					addLogEntry();
					addLogEntry("Open this URL as a Microsoft Entra ID administrator to grant tenant-wide consent. Nothing from this process needs to be pasted back into this application.");
					addLogEntry();
					addLogEntry("After administrator consent has been granted, run the normal authentication process again.");
					return false;
				}
			}
		}
	}

	// Does the Intune broker JSON already contain an 'account' object, or can we recover one from the broker?
	bool hasUsableIntuneAccountData(JSONValue intuneBrokerJSONData) {
		// Existing broker response already contains an account object
		if (intuneBrokerJSONData.type() == JSONType.object) {
			if (("account" in intuneBrokerJSONData.object) !is null) {
				auto accountPtr = "account" in intuneBrokerJSONData.object;
				if (accountPtr !is null) {
					if ((*accountPtr).type() == JSONType.object) {
						return true;
					}
				}
			}
		}

		// Attempt to recover account details from the broker
		string recoveredAccountJson = recoverIntuneAccountDataFromBroker();
		return !recoveredAccountJson.empty;
	}

	// Recover broker account details for reuse when brokerTokenResponse does not embed "account"
	string recoverIntuneAccountDataFromBroker(bool forceBrokerRefresh = false) {
		// If requested, always refresh account details from the live broker state
		if (!forceBrokerRefresh) {
			// If we already have valid cached account details in memory, reuse them
			JSONValue cachedAccount;
			if (!appConfig.intuneAccountDetails.empty &&
				try_parse_json_response(appConfig.intuneAccountDetails, cachedAccount) && cachedAccount.type == JSONType.object) {
				return appConfig.intuneAccountDetails;
			}
		}

		// Ask the broker for the cached account
		string recoveredAccountJson = get_first_broker_account_json(appConfig.getValueString("application_id"));
		if (!recoveredAccountJson.empty) {
			if (debugLogging) {
				if (forceBrokerRefresh) {
					addLogEntry("Refreshed broker account details from identity broker", ["debug"]);
				} else {
					addLogEntry("Recovered broker account details from identity broker", ["debug"]);
				}
			}
			appConfig.intuneAccountDetails = recoveredAccountJson;
			return recoveredAccountJson;
		}

		return "";
	}

	// Inspect scope metadata only; never decode or log a bearer token or broker response.
	// Brokers may return the scope list as a string or an array. Missing or malformed
	// metadata is not evidence that a token has read-only permissions.
	private string[] observeTokenScopes(const ref JSONValue data, string resource, bool broker) {
		string[] observed;
		bool malformed = false;
		if (data.type == JSONType.object) {
			string[] fields = broker ? ["grantedScopes", "scope", "scopes"] : ["scope"];
			foreach (field; fields) {
				if (!(field in data)) continue;
				auto value = data[field];
				if (value.type == JSONType.string) {
					observed ~= value.str.split();
				} else if (value.type == JSONType.array) {
					foreach (const JSONValue entry; value.array) {
						if (entry.type != JSONType.string) { malformed = true; break; }
						observed ~= entry.str.split();
					}
				} else {
					malformed = true;
				}
			}
		}
		// Restrict diagnostic output to short, scope-shaped identifiers, not arbitrary JSON.
		foreach (name; observed) {
			if (name.empty || name.length > 160) { malformed = true; break; }
			foreach (char c; name) {
				if (!((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
					(c >= '0' && c <= '9') || c == '.' || c == '_' || c == '-' || c == ':' || c == '/')) {
					malformed = true;
					break;
				}
			}
		}
		if (malformed || observed.empty) {
			if (debugLogging) {addLogEntry(resource ~ " returned scope metadata: unavailable or invalid", ["debug"]);}
			return null;
		}
		if (debugLogging) {addLogEntry(resource ~ " returned scope metadata: " ~ observed.join(" "), ["debug"]);}
		return observed;
	}

	// Apply read-only Graph enforcement before installing a broker access token.
	// Do not accept unknown or broader permissions as proof of read-only access.
	private void validateGraphBrokerScopes(const ref JSONValue data) {
		auto observed = observeTokenScopes(data, "SSO Graph", true);
		if (!appConfig.getValueBool("read_only_auth_scope")) return;
		bool hasReadScope = false;
		bool permitted = !observed.empty;
		foreach (name; observed) {
			string permission = name.toLower();
			foreach (endpoint; [appConfig.globalGraphEndpoint, appConfig.usl4GraphEndpoint,
				appConfig.usl5GraphEndpoint, appConfig.deGraphEndpoint, appConfig.cnGraphEndpoint]) {
				if (permission.startsWith(endpoint ~ "/")) {
					permission = permission[endpoint.length + 1 .. $];
					break;
				}
			}
			switch (permission) {
				case "files.read", "files.read.all", "sites.read.all":
					hasReadScope = true;
					break;
				case "openid", "profile", "email", "offline_access", "user.read":
					break;
				default:
					permitted = false;
					break;
			}
		}
		if (!permitted || !hasReadScope) {
			addLogEntry("ERROR: Unable to verify read-only SSO Graph authentication scopes; existing consent or missing scope metadata may require investigation");
			releaseCurlEngine();
			forceExit();
		}
	}

	// Process Intune JSON response data
	void processIntuneResponse(JSONValue intuneBrokerJSONData) {
		validateGraphBrokerScopes(intuneBrokerJSONData);
		// Set this function name
		string thisFunctionName = format("%s.%s", strip(__MODULE__) , strip(getFunctionName!({})));

		// Use the provided JSON data and configure elements, save JSON data to disk for reuse
		long expiresOnMs = intuneBrokerJSONData["expiresOn"].integer();
		// Convert to SysTime
		SysTime expiryTime = SysTime.fromUnixTime(expiresOnMs / 1000);

		// Store in appConfig (to match standard flow)
		appConfig.accessTokenExpiration = expiryTime;
		addLogEntry("SSO access token expires at: " ~ to!string(appConfig.accessTokenExpiration));

		// Configure the 'accessToken' based on Intune response
		appConfig.accessToken = "bearer " ~ strip(intuneBrokerJSONData["accessToken"].str);

		// Do we print the current access token
		debugOutputAccessToken();

		// In order to support silent renewal of the access token, store the Intune account data.
		// Broker 3.0.1 interactive responses may not embed an "account" object, so recover it from the broker if needed.
		if (("account" in intuneBrokerJSONData.object) !is null && intuneBrokerJSONData["account"].type == JSONType.object) {
			appConfig.intuneAccountDetails = to!string(intuneBrokerJSONData["account"]);
			if (debugLogging) {
				addLogEntry("Using embedded broker account details from brokerTokenResponse", ["debug"]);
			}
		} else {
			if (debugLogging) {
				addLogEntry("No embedded broker account details present in brokerTokenResponse - recovering from identity broker", ["debug"]);
			}
			appConfig.intuneAccountDetails = recoverIntuneAccountDataFromBroker(true);
		}

		// If we still do not have account details, do not write an empty file
		if (appConfig.intuneAccountDetails.empty) {
			addLogEntry("Unable to recover broker account details required for future silent authentication");
			return;
		}

		// try and update the 'intune_account' file on disk for reuse later
		try {
			if (debugLogging) {addLogEntry("Updating 'intune_account' on disk", ["debug"]);}
			std.file.write(appConfig.intuneAccountDetailsFilePath, appConfig.intuneAccountDetails);
			if (debugLogging) {addLogEntry("Setting file permissions for: " ~ appConfig.intuneAccountDetailsFilePath, ["debug"]);}
			appConfig.intuneAccountDetailsFilePath.setAttributes(appConfig.returnSecureFilePermission());
		} catch (FileException exception) {
			// display the error message
			displayFileSystemErrorMessage(exception.msg, thisFunctionName, appConfig.intuneAccountDetailsFilePath);
		}
	}

	// Initiate OAuth2 Device Authorisation
	JSONValue initiateDeviceAuthorisation(string deviceAuthPostData) {
		// Device OAuth2 Device Authorisation requires a HTTP POST
		return post(deviceAuthUrl, deviceAuthPostData, null, true, "application/x-www-form-urlencoded");
	}

	// Do we print the current access token
	void debugOutputAccessToken() {
		if (appConfig.verbosityCount > 1) {
			if (appConfig.getValueBool("debug_https")) {
				if (appConfig.getValueBool("print_token")) {
					// This needs to be highly restricted in output ....
					if (debugLogging) {addLogEntry("CAUTION - KEEP THIS SAFE: Current access token: " ~ to!string(appConfig.accessToken), ["debug"]);}
				}
			}
		}
	}

	// https://docs.microsoft.com/en-us/onedrive/developer/rest-api/api/drive_get
	JSONValue getDefaultDriveDetails() {
		string url;
		url = driveUrl;
		return get(url);
	}

	// https://docs.microsoft.com/en-us/onedrive/developer/rest-api/api/driveitem_get
	JSONValue getDefaultRootDetails() {
		string url;
		url = driveUrl ~ "/root";
		return get(url);
	}

	// https://docs.microsoft.com/en-us/onedrive/developer/rest-api/api/driveitem_get
	JSONValue getDriveIdRoot(string driveId) {
		string url;
		url = driveByIdUrl ~ driveId ~ "/root";
		return get(url);
	}

	// https://docs.microsoft.com/en-us/onedrive/developer/rest-api/api/drive_get
	JSONValue getDriveQuota(string driveId) {
		string url;
		url = driveByIdUrl ~ driveId ~ "/";
		url ~= "?select=quota";
		return get(url);
	}

	// Return the details of the specified path, by giving the path we wish to query
	// https://docs.microsoft.com/en-us/onedrive/developer/rest-api/api/driveitem_get
	JSONValue getPathDetails(string path) {
		string url;
		if ((path == ".")||(path == "/")) {
			url = driveUrl ~ "/root/";
		} else {
			url = itemByPathUrl ~ encodeComponent(path) ~ ":/";
		}
		// Add select clause
		url ~= "?select=id,name,eTag,cTag,deleted,file,folder,root,fileSystemInfo,remoteItem,parentReference,size,createdBy,lastModifiedBy,package";
		return get(url);
	}

	// Return the details of the specified item based on its driveID and itemID
	// https://docs.microsoft.com/en-us/onedrive/developer/rest-api/api/driveitem_get
	JSONValue getPathDetailsById(string driveId, string id) {
		string url;
		url = driveByIdUrl ~ driveId ~ "/items/" ~ id;
		url ~= "?select=id,name,eTag,cTag,deleted,file,folder,root,fileSystemInfo,remoteItem,parentReference,size,createdBy,lastModifiedBy,webUrl,lastModifiedDateTime,package";
		return get(url);
	}

	// Return a JSON structure simulating the depreciated 'sharedWithMe' API response data
	JSONValue getSharedWithMe() {
		addLogEntry("Using Microsoft Graph Search API to enumerate OneDrive Business Shared Files", ["verbose"]);

		JSONValue sharedWithMeCompatibleResponse = [
			"value": JSONValue(JSONValue[].init)
		];

		JSONValue[] candidateItems;
		JSONValue[] sharedItems;
		bool[string] candidateIds;

		string ownOneDriveWebUrl = "";
		string ownDisplayName = "";
		string ownEmail = "";

		JSONValue defaultRootDetails = getDefaultRootDetails();
		if (("webUrl" in defaultRootDetails) && (defaultRootDetails["webUrl"].type == JSONType.string)) {
			ownOneDriveWebUrl = defaultRootDetails["webUrl"].str;
		}
		defaultRootDetails = null;

		JSONValue defaultDriveDetails = getDefaultDriveDetails();
		if (("owner" in defaultDriveDetails) &&
			(defaultDriveDetails["owner"].type == JSONType.object) &&
			("user" in defaultDriveDetails["owner"]) &&
			(defaultDriveDetails["owner"]["user"].type == JSONType.object)) {

			if (("displayName" in defaultDriveDetails["owner"]["user"]) &&
				(defaultDriveDetails["owner"]["user"]["displayName"].type == JSONType.string)) {
				ownDisplayName = defaultDriveDetails["owner"]["user"]["displayName"].str;
			}

			if (("email" in defaultDriveDetails["owner"]["user"]) &&
				(defaultDriveDetails["owner"]["user"]["email"].type == JSONType.string)) {
				ownEmail = defaultDriveDetails["owner"]["user"]["email"].str;
			}
		}

		// Required owner metadata has been copied into strings.
		defaultDriveDetails = null;

		string searchQueryString = buildBusinessSharedItemsSearchQuery(ownOneDriveWebUrl, ownDisplayName, ownEmail);

		if (debugLogging) {
			addLogEntry("Microsoft Graph Search API queryString: " ~ searchQueryString, ["debug"]);
		}

		uint from = 0;
		immutable uint pageSize = 100;
		bool moreResultsAvailable = true;

		while (moreResultsAvailable) {
			JSONValue searchRequest = [
				"requests": JSONValue([
					JSONValue([
						"entityTypes": JSONValue([
							JSONValue("driveItem")
						]),
						"query": JSONValue([
							"queryString": JSONValue(searchQueryString)
						]),
						"from": JSONValue(from),
						"size": JSONValue(pageSize),
						"fields": JSONValue([
							JSONValue("id"),
							JSONValue("name"),
							JSONValue("webUrl"),
							JSONValue("createdBy"),
							JSONValue("lastModifiedBy"),
							JSONValue("createdDateTime"),
							JSONValue("lastModifiedDateTime"),
							JSONValue("size"),
							JSONValue("file"),
							JSONValue("folder"),
							JSONValue("fileSystemInfo"),
							JSONValue("parentReference")
						])
					])
				])
			];

			JSONValue searchResponse = post(searchQueryUrl, searchRequest.toString());

			moreResultsAvailable = false;

			if (!("value" in searchResponse)) {
				searchRequest = null;
				searchResponse = null;
				break;
			}

			foreach (searchResult; searchResponse["value"].array) {
				if (!("hitsContainers" in searchResult)) continue;

				foreach (hitsContainer; searchResult["hitsContainers"].array) {
					if (("moreResultsAvailable" in hitsContainer) &&
						(hitsContainer["moreResultsAvailable"].type == JSONType.true_)) {
						moreResultsAvailable = true;
					}

					if (!("hits" in hitsContainer)) continue;

					foreach (hit; hitsContainer["hits"].array) {
						if (!("resource" in hit)) continue;

						JSONValue resource = hit["resource"];

						if (!isValidSearchDriveItem(resource, ownOneDriveWebUrl, ownDisplayName, ownEmail)) {
							if (debugLogging) {
								addLogEntry("Skipping Graph Search result because it is not a valid Business Shared File/Folder candidate: " ~ to!string(resource), ["debug"]);
							}
							continue;
						}

						string remoteDriveId = resource["parentReference"]["driveId"].str;
						string remoteItemId = resource["id"].str;
						string uniqueKey = remoteDriveId ~ ":" ~ remoteItemId;

						if (uniqueKey in candidateIds) {
							continue;
						}

						candidateIds[uniqueKey] = true;
						candidateItems ~= parseJSON(resource.toString());
					}
				}
			}

			// This search page has been fully normalised into candidateItems.
			searchRequest = null;
			searchResponse = null;
			from += pageSize;
		}

		foreach (resource; candidateItems) {
			if (isGraphSearchDescendantItem(resource, candidateIds)) {
				if (debugLogging) {
					addLogEntry("Skipping Graph Search descendant item: " ~ resource["name"].str, ["debug"]);
				}
				continue;
			}

			sharedItems ~= convertSearchDriveItemToSharedWithMeItem(resource);
		}

		sharedWithMeCompatibleResponse["value"] = JSONValue(sharedItems);

		if (debugLogging) {
			addLogEntry("Microsoft Graph Search API candidate item count: " ~ to!string(candidateItems.length), ["debug"]);
			addLogEntry("Microsoft Graph Search API normalised shared item count: " ~ to!string(sharedItems.length), ["debug"]);
		}

		// The return object now retains the normalised result array.
		candidateItems = [];
		sharedItems = [];

		return sharedWithMeCompatibleResponse;
	}

	private string buildBusinessSharedItemsSearchQuery(string ownOneDriveWebUrl, string ownDisplayName, string ownEmail) {
		string queryString = "(IsDocument:true OR IsDocument:false)";

		if (ownDisplayName != "") {
			queryString ~= ` AND NOT(CreatedBy:"` ~ escapeKqlString(ownDisplayName) ~ `")`;
		}

		if (ownEmail != "") {
			queryString ~= ` AND NOT(CreatedBy:"` ~ escapeKqlString(ownEmail) ~ `")`;
		}

		if (ownOneDriveWebUrl != "") {
			queryString ~= ` AND NOT(path:"` ~ escapeKqlString(ownOneDriveWebUrl) ~ `")`;
		}

		return queryString;
	}

	private string escapeKqlString(string value) {
		return value.replace(`\`, `\\`).replace(`"`, `\"`);
	}

	private bool isValidSearchDriveItem(JSONValue resource, string ownOneDriveWebUrl, string ownDisplayName, string ownEmail) {
		if (resource.type != JSONType.object) return false;

		if (!("id" in resource) || resource["id"].type != JSONType.string) return false;
		if (!("name" in resource) || resource["name"].type != JSONType.string) return false;

		if (!("parentReference" in resource) || resource["parentReference"].type != JSONType.object) return false;
		if (!("driveId" in resource["parentReference"]) || resource["parentReference"]["driveId"].type != JSONType.string) return false;

		if (resource["parentReference"]["driveId"].str == appConfig.defaultDriveId) return false;

		if (!searchResultRepresentsFile(resource) && !searchResultRepresentsFolder(resource)) return false;

		if (("webUrl" in resource) &&
			(resource["webUrl"].type == JSONType.string) &&
			(ownOneDriveWebUrl != "") &&
			resource["webUrl"].str.startsWith(ownOneDriveWebUrl)) {
			return false;
		}

		if (wasCreatedByCurrentUser(resource, ownDisplayName, ownEmail)) {
			return false;
		}

		string itemName = resource["name"].str;

		string[] blockedNames = [
			"__siteIcon__.png",
			"__siteIcon__.jpg",
			"PointPublishing.aspx",
			"VideoEmbedHost.aspx"
		];

		foreach (blockedName; blockedNames) {
			if (itemName == blockedName) return false;
		}

		if (("createdBy" in resource) &&
			(resource["createdBy"].type == JSONType.object) &&
			("user" in resource["createdBy"]) &&
			(resource["createdBy"]["user"].type == JSONType.object) &&
			("displayName" in resource["createdBy"]["user"]) &&
			(resource["createdBy"]["user"]["displayName"].type == JSONType.string) &&
			(resource["createdBy"]["user"]["displayName"].str == "System Account")) {
			return false;
		}

		return true;
	}

	private bool searchResultRepresentsFolder(JSONValue resource) {
		if (("folder" in resource) !is null) {
			return true;
		}

		if (("file" in resource) is null) {
			return false;
		}

		if (resource["file"].type != JSONType.object) {
			return false;
		}

		if (!("mimeType" in resource["file"]) ||
			resource["file"]["mimeType"].type != JSONType.string) {
			return false;
		}

		if (resource["file"]["mimeType"].str != "application/octet-stream") {
			return false;
		}

		if (!("size" in resource)) {
			return false;
		}

		return jsonNumberIsZero(resource["size"]);
	}

	private bool searchResultRepresentsFile(JSONValue resource) {
		if (searchResultRepresentsFolder(resource)) {
			return false;
		}

		return (("file" in resource) !is null);
	}

	private bool jsonNumberIsZero(JSONValue value) {
		if (value.type == JSONType.integer) {
			return value.integer == 0;
		}

		if (value.type == JSONType.uinteger) {
			return value.uinteger == 0;
		}

		if (value.type == JSONType.float_) {
			return value.floating == 0;
		}

		return false;
	}

	private bool wasCreatedByCurrentUser(JSONValue resource, string ownDisplayName, string ownEmail) {
		if (!("createdBy" in resource)) return false;
		if (resource["createdBy"].type != JSONType.object) return false;
		if (!("user" in resource["createdBy"])) return false;
		if (resource["createdBy"]["user"].type != JSONType.object) return false;

		if ((ownDisplayName != "") &&
			("displayName" in resource["createdBy"]["user"]) &&
			(resource["createdBy"]["user"]["displayName"].type == JSONType.string) &&
			(resource["createdBy"]["user"]["displayName"].str == ownDisplayName)) {
			return true;
		}

		if ((ownEmail != "") &&
			("email" in resource["createdBy"]["user"]) &&
			(resource["createdBy"]["user"]["email"].type == JSONType.string) &&
			(resource["createdBy"]["user"]["email"].str == ownEmail)) {
			return true;
		}

		return false;
	}

	private bool isGraphSearchDescendantItem(JSONValue resource, bool[string] candidateIds) {
		if (!("parentReference" in resource)) return false;
		if (resource["parentReference"].type != JSONType.object) return false;

		if (!("driveId" in resource["parentReference"])) return false;
		if (resource["parentReference"]["driveId"].type != JSONType.string) return false;

		if (!("id" in resource["parentReference"])) return false;
		if (resource["parentReference"]["id"].type != JSONType.string) return false;

		string parentKey = resource["parentReference"]["driveId"].str ~ ":" ~ resource["parentReference"]["id"].str;

		return (parentKey in candidateIds) !is null;
	}

	private JSONValue convertSearchDriveItemToSharedWithMeItem(JSONValue resource) {
		JSONValue sharedItem = parseJSON("{}");
		JSONValue remoteItem = parseJSON("{}");

		string[] directFields = [
			"id",
			"name",
			"size",
			"webUrl",
			"createdDateTime",
			"lastModifiedDateTime",
			"parentReference"
		];

		foreach (fieldName; directFields) {
			if ((fieldName in resource) && (resource[fieldName].type != JSONType.null_)) {
				sharedItem[fieldName] = parseJSON(resource[fieldName].toString());
				remoteItem[fieldName] = parseJSON(resource[fieldName].toString());
			}
		}

		bool isFile = searchResultRepresentsFile(resource);
		bool isFolder = searchResultRepresentsFolder(resource);

		if (isFile) {
			sharedItem["file"] = parseJSON(resource["file"].toString());
			remoteItem["file"] = parseJSON(resource["file"].toString());
		}

		if (isFolder) {
			sharedItem["folder"] = parseJSON("{}");
			remoteItem["folder"] = parseJSON("{}");
		}

		if ("fileSystemInfo" in resource) {
			sharedItem["fileSystemInfo"] = parseJSON(resource["fileSystemInfo"].toString());
			remoteItem["fileSystemInfo"] = parseJSON(resource["fileSystemInfo"].toString());
		}

		JSONValue sharedFacet = buildSearchSharedFacet(resource);

		sharedItem["shared"] = parseJSON(sharedFacet.toString());
		remoteItem["shared"] = parseJSON(sharedFacet.toString());

		sharedItem["remoteItem"] = remoteItem;

		return sharedItem;
	}

	private JSONValue buildSearchSharedFacet(JSONValue resource) {
		JSONValue sharedFacet = parseJSON(`{"sharedBy":{"user":{}}}`);

		string displayName = "";
		string email = "";

		if (("createdBy" in resource) &&
			(resource["createdBy"].type == JSONType.object) &&
			("user" in resource["createdBy"]) &&
			(resource["createdBy"]["user"].type == JSONType.object)) {

			if (("displayName" in resource["createdBy"]["user"]) &&
				(resource["createdBy"]["user"]["displayName"].type == JSONType.string)) {
				displayName = resource["createdBy"]["user"]["displayName"].str;
			}

			if (("email" in resource["createdBy"]["user"]) &&
				(resource["createdBy"]["user"]["email"].type == JSONType.string)) {
				email = resource["createdBy"]["user"]["email"].str;
			}
		}

		if (displayName == "") {
			displayName = "Unknown";
		}

		sharedFacet["sharedBy"]["user"]["displayName"] = JSONValue(displayName);

		if (email != "") {
			sharedFacet["sharedBy"]["user"]["email"] = JSONValue(email);
		}

		if (("createdDateTime" in resource) &&
			(resource["createdDateTime"].type == JSONType.string)) {
			sharedFacet["sharedDateTime"] = JSONValue(resource["createdDateTime"].str);
		}

		return sharedFacet;
	}

	// Create a shareable link for an existing file on OneDrive based on the accessScope JSON permissions
	// https://docs.microsoft.com/en-us/onedrive/developer/rest-api/api/driveitem_createlink
	JSONValue createShareableLink(string driveId, string id, JSONValue accessScope) {
		string url;
		url = driveByIdUrl ~ driveId ~ "/items/" ~ id ~ "/createLink";
		return post(url, accessScope.toString());
	}

	// Return the requested details of the specified path on the specified drive id and path
	// https://docs.microsoft.com/en-us/onedrive/developer/rest-api/api/driveitem_get
	JSONValue getPathDetailsByDriveId(string driveId, string path) {
		string url;
		// https://learn.microsoft.com/en-us/onedrive/developer/rest-api/concepts/addressing-driveitems?view=odsp-graph-online
		// Required format: /drives/{drive-id}/root:/{item-path}:
		url = driveByIdUrl ~ driveId ~ "/root:/" ~ encodeComponent(path) ~ ":";
		url ~= "?select=id,name,eTag,cTag,deleted,file,folder,root,fileSystemInfo,remoteItem,parentReference,size,createdBy,lastModifiedBy,package";
		return get(url);
	}

	// Track changes for a given driveId
	// https://docs.microsoft.com/en-us/onedrive/developer/rest-api/api/driveitem_delta
	//   Your app begins by calling delta without any parameters. The service starts enumerating the drive's hierarchy, returning pages of items and either an @odata.nextLink or an @odata.deltaLink, as described below.
	//   Your app should continue calling with the @odata.nextLink until you no longer see an @odata.nextLink returned, or you see a response with an empty set of changes.
	//   After you have finished receiving all the changes, you may apply them to your local state. To check for changes in the future, call delta again with the @odata.deltaLink from the previous successful response.
	JSONValue getChangesByItemId(string driveId, string id, string deltaLink) {
		string[string] requestHeaders;

		// From March 1st 2025, this needs to be added to ensure that Shared Folders are sent in the Delta Query Response
		if (appConfig.accountType == "personal") {
			// OneDrive Personal Account
			addIncludeFeatureRequestHeader(&requestHeaders);
		} else {
			// Business or SharePoint Library
			// Only add if configured to do so
			if (appConfig.getValueBool("sync_business_shared_items")) {
				// Feature enabled, add headers
				addIncludeFeatureRequestHeader(&requestHeaders);
			}
		}

		string url;
		// configure deltaLink to query
		if (deltaLink.empty) {
			url = driveByIdUrl ~ driveId ~ "/items/" ~ id ~ "/delta";
			// Reduce what we ask for in the response - which reduces the data transferred back to us, and reduces what is held in memory during initial JSON processing
			url ~= "?select=id,name,eTag,cTag,deleted,file,folder,root,fileSystemInfo,remoteItem,parentReference,size,createdBy,lastModifiedBy,package";
		} else {
			url = deltaLink;
		}

		// get the response
		return get(url, false, requestHeaders);
	}

	// https://docs.microsoft.com/en-us/onedrive/developer/rest-api/api/driveitem_list_children
	JSONValue listChildren(string driveId, string id, string nextLink) {
		string[string] requestHeaders;

		// From March 1st 2025, this needs to be added to ensure that Shared Folders are sent in the Delta Query Response
		if (appConfig.accountType == "personal") {
			// OneDrive Personal Account
			addIncludeFeatureRequestHeader(&requestHeaders);
		} else {
			// Business or SharePoint Library
			// Only add if configured to do so
			if (appConfig.getValueBool("sync_business_shared_items")) {
				// Feature enabled, add headers
				addIncludeFeatureRequestHeader(&requestHeaders);
			}
		}

		string url;
		// configure URL to query
		if (nextLink.empty) {
			url = driveByIdUrl ~ driveId ~ "/items/" ~ id ~ "/children";
			url ~= "?select=id,name,eTag,cTag,deleted,file,folder,root,fileSystemInfo,remoteItem,parentReference,size,createdBy,lastModifiedBy,package";
		} else {
			url = nextLink;
		}
		return get(url, false, requestHeaders);
	}

	// https://learn.microsoft.com/en-us/onedrive/developer/rest-api/api/driveitem_search
	JSONValue searchDriveForPath(string driveId, string path) {
		// OData string literal escaping: a single quote inside a '...' literal becomes doubled.
		// Then URL-encode for safe transport
		auto odataSafe = path.replace("'", "''");
		auto encoded   = encodeComponent(odataSafe);
		string url;
		url = driveByIdUrl ~ driveId ~ "/root/search(q='" ~ encoded ~ "')";
		return get(url);
	}

	// https://docs.microsoft.com/en-us/onedrive/developer/rest-api/api/driveitem_update
	JSONValue updateById(const(char)[] driveId, const(char)[] id, JSONValue data, const(char)[] eTag = null) {
		string[string] requestHeaders;
		const(char)[] url = driveByIdUrl ~ driveId ~ "/items/" ~ id;
		if (eTag) requestHeaders["If-Match"] = to!string(eTag);
		return patch(url, data.toString(), false, requestHeaders);
	}

	// https://docs.microsoft.com/en-us/onedrive/developer/rest-api/api/driveitem_delete
	void deleteById(const(char)[] driveId, const(char)[] id, const(char)[] eTag = null) {
		// string[string] requestHeaders;
		const(char)[] url = driveByIdUrl ~ driveId ~ "/items/" ~ id;
		// Issue #4030 / PR #4031: Conditional DELETE using If-Match was investigated and is intentionally disabled.
		// Cached eTags caused legitimate deletions to fail with HTTP 412 across all tested account types.
		// Even an immediately retrieved eTag was rejected; the subsequent GET returned a different eTag.
		// Blindly refreshing the eTag bypasses protection against remotely modified, renamed or moved items.
		// A cTag cannot reliably detect renames or moves and may be unavailable for directories.
		// Retain identity-based deletion. Do not enable If-Match or retry a rejected conditional DELETE without it.
		// See https://github.com/abraunegg/onedrive/issues/4030 for the full investigation and E2E evidence.
		// if (eTag) requestHeaders["If-Match"] = eTag;
		performDelete(url);
	}

	// https://learn.microsoft.com/en-us/graph/api/driveitem-permanentdelete?view=graph-rest-1.0
	void permanentDeleteById(const(char)[] driveId, const(char)[] id, const(char)[] eTag = null) {
		// string[string] requestHeaders;
		const(char)[] url = driveByIdUrl ~ driveId ~ "/items/" ~ id ~ "/permanentDelete";
		// Conditional permanent deletion remains disabled due to historically observed HTTP 412 responses.
		// Issue #4030 / PR #4031 investigated ordinary DELETE requests, not conditional permanentDelete POST requests.
		// Do not enable If-Match here based on that investigation.
		// See https://github.com/abraunegg/onedrive/issues/4030 for the related conditional deletion findings.
		// if (eTag) requestHeaders["If-Match"] = eTag;
		// as per documentation, a permanentDelete needs to be a HTTP POST
		performPermanentDelete(url);
	}

	// https://docs.microsoft.com/en-us/onedrive/developer/rest-api/api/driveitem_post_children
	JSONValue createById(string parentDriveId, string parentId, JSONValue item) {
		string url = driveByIdUrl ~ parentDriveId ~ "/items/" ~ parentId ~ "/children";
		return post(url, item.toString());
	}

	// https://docs.microsoft.com/en-us/onedrive/developer/rest-api/api/driveitem_put_content
	JSONValue simpleUpload(string localPath, string parentDriveId, string parentId, string filename) {
		string url = driveByIdUrl ~ parentDriveId ~ "/items/" ~ parentId ~ ":/" ~ encodeComponent(filename) ~ ":/content";
		return put(url, localPath, false, null, 0, 0, true, true);
	}

	// https://docs.microsoft.com/en-us/onedrive/developer/rest-api/api/driveitem_put_content
	JSONValue simpleUploadReplace(string localPath, string driveId, string id) {
		string url = driveByIdUrl ~ driveId ~ "/items/" ~ id ~ "/content";
		return put(url, localPath, false, null, 0, 0, true, true);
	}

	// https://docs.microsoft.com/en-us/onedrive/developer/rest-api/api/driveitem_createuploadsession
	//JSONValue createUploadSession(string parentDriveId, string parentId, string filename, string eTag = null, JSONValue item = null) {
	JSONValue createUploadSession(string parentDriveId, string parentId, string filename, const(char)[] eTag = null, JSONValue item = null, string targetItemId = null) {
		string[string] requestHeaders;
		string url = targetItemId.empty ?
			driveByIdUrl ~ parentDriveId ~ "/items/" ~ parentId ~ ":/" ~ encodeComponent(filename) ~ ":/createUploadSession" :
			driveByIdUrl ~ parentDriveId ~ "/items/" ~ targetItemId ~ "/createUploadSession";
		// eTag If-Match header addition commented out for the moment
		// At some point, post the creation of this upload session the eTag is being 'updated' by OneDrive, thus when uploadFragment() is used
		// this generates a 412 Precondition Failed and then a 416 Requested Range Not Satisfiable
		// This needs to be investigated further as to why this occurs

		if (eTag) requestHeaders["If-Match"] = to!string(eTag);
		return post(url, item.toString(), requestHeaders);
	}

	// https://learn.microsoft.com/en-us/graph/api/driveitem-createuploadsession?view=graph-rest-1.0#upload-bytes-to-the-upload-session
	JSONValue uploadFragment(string uploadUrl, string filepath, long offset, long offsetSize, long fileSize, UploadSourceIdentity expectedSource) {
		// If we upload a modified file, with the current known online eTag, this gets changed when the session is started - thus, the tail end of uploading
		// a fragment fails with a 412 Precondition Failed and then a 416 Requested Range Not Satisfiable
		// For the moment, comment out adding the If-Match header in createUploadSession, which then avoids this issue
		string contentRange = "bytes " ~ to!string(offset) ~ "-" ~ to!string(offset + offsetSize - 1) ~ "/" ~ to!string(fileSize);
		if (debugLogging) {
			addLogEntry("fragment contentRange: " ~ contentRange, ["debug"]);
		}

		// Before we submit this 'HTTP PUT' request, pre-emptively check token expiry to avoid future 401s during long uploads
		checkAccessTokenExpired();

		// Perform the HTTP PUT action to upload the file fragment
		bool startUploadStreamHash = (offset == 0);
		bool finishUploadStreamHash = ((offset + offsetSize) == fileSize);
		return put(uploadUrl, filepath, true, contentRange, offset, offsetSize, startUploadStreamHash, finishUploadStreamHash, expectedSource);
	}

	// https://learn.microsoft.com/en-us/graph/api/driveitem-createuploadsession?view=graph-rest-1.0#cancel-the-upload-session
	void cancelUploadSession(string uploadUrl) {
		bool validateJSONResponse = false;
		oneDriveErrorHandlerWrapper((CurlResponse response) {
			connect(HTTP.Method.del, uploadUrl, true, response);
			return curlEngine.execute();
		}, validateJSONResponse, __FUNCTION__, __LINE__);
	}

	// https://learn.microsoft.com/en-us/graph/api/driveitem-createuploadsession?view=graph-rest-1.0#resuming-an-in-progress-upload
	JSONValue requestUploadStatus(string uploadUrl) {
		return get(uploadUrl, true);
	}

	// https://docs.microsoft.com/en-us/onedrive/developer/rest-api/api/site_search?view=odsp-graph-online
	JSONValue o365SiteSearch(string nextLink) {
		string url;
		// configure URL to query
		if (nextLink.empty) {
			url = siteSearchUrl ~ "=*";
		} else {
			url = nextLink;
		}
		return get(url);
	}

	// https://docs.microsoft.com/en-us/onedrive/developer/rest-api/api/drive_list?view=odsp-graph-online
	JSONValue o365SiteDrives(string site_id, string nextLink){
		string url;
		// configure URL to query
		if (nextLink.empty) {
			url = siteDriveUrl ~ site_id ~ "/drives";
		} else {
			url = nextLink;
		}
		return get(url);
	}

	// Create Webhook Subscription
	JSONValue createSubscription(string notificationUrl, SysTime expirationDateTime) {
		string driveId;
		string url = subscriptionUrl;

		// What do we set for driveId
		if (appConfig.getValueString("drive_id").length) {
			// Use the 'config' file option
			driveId = appConfig.getValueString("drive_id");
		} else {
			// use appConfig.defaultDriveId
			driveId = appConfig.defaultDriveId;
		}

		// Create a resource item based on if we have a driveId now configured
		string resourceItem;
		if (driveId.length) {
				resourceItem = "/drives/" ~ driveId ~ "/root";
		} else {
				resourceItem = "/me/drive/root";
		}

		// create JSON request to create webhook subscription
		const JSONValue request = [
			"changeType": "updated",
			"notificationUrl": notificationUrl,
			"resource": resourceItem,
			"expirationDateTime": expirationDateTime.toISOExtString(),
			"clientState": randomUUID().toString()
		];
		return post(url, request.toString());
	}

	// Renew Webhook Subscription
	JSONValue renewSubscription(string subscriptionId, SysTime expirationDateTime) {
		string url;
		url = subscriptionUrl ~ "/" ~ subscriptionId;
		const JSONValue request = [
			"expirationDateTime": expirationDateTime.toISOExtString()
		];
		return patch(url, request.toString(), true);
	}

	// Delete Webhook subscription
	void deleteSubscription(string subscriptionId) {
		string url;
		url = subscriptionUrl ~ "/" ~ subscriptionId;
		performDelete(url);
	}

	// Obtain the Websocket Notification URL
	JSONValue obtainWebSocketNotificationURL() {
		// Build the endpoint from the tenant-aware Drive URL and the resolved account Drive ID
		string websocketEndpoint = driveByIdUrl ~ appConfig.defaultDriveId ~ "/root/subscriptions/socketIo";
		if (debugLogging) {addLogEntry("Request a Socket.IO Subscription Endpoint: " ~ websocketEndpoint, ["debug"]);}
		return get(websocketEndpoint);
	}

	// https://docs.microsoft.com/en-us/onedrive/developer/rest-api/api/driveitem_get_content
	CurlResponse downloadById(const(char)[] driveId, const(char)[] itemId, string saveToPath, long fileSize, JSONValue onlineHash, out string promotedFromPath, long resumeOffset = 0, bool delegate(DownloadCommitInfo) inspectDownloadBeforeCommit = null) {
		// Set this function name
		string thisFunctionName = format("%s.%s", strip(__MODULE__) , strip(getFunctionName!({})));

		// We pass through to 'downloadFile()'
		// - resumeOffset
		// - onlineHash
		// - driveId
		// - itemId
		// Create the required local parental path structure if this does not exist
		string parentalPath = dirName(saveToPath);

		// Does the parental path exist locally?
		try {
			if (!exists(parentalPath)) {
				// Path does not exist
				if (debugLogging) {addLogEntry("Requested local parental path does not exist, creating directory structure: " ~ parentalPath, ["debug"]);}
				mkdirRecurse(parentalPath);
				// Has the user disabled the setting of filesystem permissions?
				if (!appConfig.getValueBool("disable_permission_set")) {
					// Configure the applicable permissions for the folder
					if (debugLogging) {addLogEntry("Setting directory permissions for: " ~ parentalPath, ["debug"]);}
					parentalPath.setAttributes(appConfig.returnRequiredDirectoryPermissions());
				} else {
					// Use inherited permissions
					if (debugLogging) {addLogEntry("Using inherited filesystem permissions for: " ~ parentalPath, ["debug"]);}
				}
			}
		} catch (FileException exception) {
			// display the error message
			displayFileSystemErrorMessage(exception.msg, thisFunctionName, parentalPath);
		}

		// Create the URL to download the file
		const(char)[] url = driveByIdUrl ~ driveId ~ "/items/" ~ itemId ~ "/content?AVOverride=1";

		// Download file using the URL created above
		CurlResponse downloadResponse = downloadFile(driveId, itemId, url, saveToPath, fileSize, onlineHash, promotedFromPath, resumeOffset, inspectDownloadBeforeCommit);
		if (downloadResponse !is null) {
			if (debugLogging) {
				addLogEntry("downloadById() downloadResponse.hasStreamedQuickXorHash = " ~ to!string(downloadResponse.hasStreamedQuickXorHash), ["debug"]);
				addLogEntry("downloadById() downloadResponse.streamedQuickXorHash = " ~ downloadResponse.streamedQuickXorHash, ["debug"]);
			}
		}

		// A successful downloadById() call means the complete private staging transaction
		// has finished and the canonical file now exists. The actual '.partial' source
		// is returned only for expected filesystem move bookkeeping.
		try {
			if ((downloadResponse !is null) && exists(saveToPath)) {
				// Has the user disabled the setting of filesystem permissions?
				if (!appConfig.getValueBool("disable_permission_set")) {
					// File was downloaded successfully - configure the applicable permissions for the file
					if (debugLogging) {addLogEntry("Setting file permissions for: " ~ saveToPath, ["debug"]);}
					saveToPath.setAttributes(appConfig.returnRequiredFilePermissions());
				} else {
					// Use inherited permissions
					if (debugLogging) {addLogEntry("Using inherited filesystem permissions for: " ~ saveToPath, ["debug"]);}
				}
			}
		} catch (FileException exception) {
			// display the error message
			displayFileSystemErrorMessage(exception.msg, thisFunctionName, saveToPath);
		}

		// Return the CurlResponse from the completed download so callers can inspect
		// any metadata populated by curlEngine.download(), such as streamed hashes.
		return downloadResponse;
	}

	// Return the actual siteSearchUrl being used and/or requested when performing 'siteQuery = onedrive.o365SiteSearch(nextLink);' call
	string getSiteSearchUrl() {
		return siteSearchUrl;
	}

	// Private OneDrive API Functions
	private void addIncludeFeatureRequestHeader(string[string]* headers) {
		if (appConfig.accountType == "personal") {
			// Add logging message for OneDrive Personal Accounts
			if (debugLogging) {addLogEntry("Adding 'Include-Feature=AddToOneDrive' API request header for OneDrive Personal Account Type", ["debug"]);}
		} else {
			// Add logging message for OneDrive Business Accounts
			if (debugLogging) {addLogEntry("Adding 'Include-Feature=AddToOneDrive' API request header as 'sync_business_shared_items' config option is enabled", ["debug"]);}
		}
		// Add feature to request headers
		(*headers)["Prefer"] = "Include-Feature=AddToOneDrive";
	}

	private bool redeemToken(string authCode, bool returnOnAuthenticationFailure = false) {
		string postData =
			"client_id=" ~ clientId ~
			"&redirect_uri=" ~ encodeComponent(redirectUrl) ~
			"&code=" ~ encodeComponent(authCode) ~
			"&grant_type=authorization_code";
		return acquireToken(postData.dup, returnOnAuthenticationFailure);
	}

	private bool acquireToken(char[] postData, bool returnOnAuthenticationFailure = false) {
		// Set this function name
		string thisFunctionName = format("%s.%s", strip(__MODULE__) , strip(getFunctionName!({})));

		// Configure the response JSON
		JSONValue response;

		// Log what we are doing
		if (debugLogging) {
			addLogEntry("acquireToken: requesting new access token using refresh token (value redacted)", ["debug"]);
		}

		// Try and process the 'postData' content
		try {
			response = post(tokenUrl, postData, null, true, "application/x-www-form-urlencoded");
		} catch (OneDriveException exception) {
			// an error was generated
			if ((exception.httpStatusCode == 400) || (exception.httpStatusCode == 401)) {
				// Release curl engine
				releaseCurlEngine();
				// Handle an unauthorised client
				handleClientUnauthorised(exception.httpStatusCode, exception.error);
				if (returnOnAuthenticationFailure) {
					return false;
				}
				// Must force exit here, allow logging to be done
				forceExit();
			} else {
				if (exception.httpStatusCode >= 500) {
					// There was a HTTP 5xx Server Side Error - retry
					if (returnOnAuthenticationFailure) {
						return acquireToken(postData, true);
					}
					acquireToken(postData);
				} else {
					displayOneDriveErrorMessage(exception.msg, thisFunctionName);
					if (returnOnAuthenticationFailure) {
						return false;
					}
				}
			}
		}

		if (response.type() == JSONType.object) {
			// Debug the provided response
			if (debugLogging) {
				string scopes = ("scope" in response) ? response["scope"].str() : "<none>";
				string tokenType = ("token_type" in response) ? response["token_type"].str() : "<none>";
				long expiresIn = ("expires_in" in response) ? response["expires_in"].integer() : -1;
				addLogEntry("acquireToken post response: token_type=" ~ tokenType ~ ", expires_in=" ~ to!string(expiresIn) ~ ", scope=" ~ scopes, ["debug"]);
			}

			// Has the client been configured to use read_only_auth_scope
			if (appConfig.getValueBool("read_only_auth_scope")) {
				// read_only_auth_scope has been configured
				if ("scope" in response){
					string effectiveScopes = response["scope"].str();
					// Display the effective authentication scopes
					addLogEntry();
					if (verboseLogging) {addLogEntry("Effective API Authentication Scopes: " ~ effectiveScopes, ["verbose"]);}

					// if we have any write scopes, we need to tell the user to update an remove online prior authentication and exit application
					if (canFind(effectiveScopes, "Write")) {
						// effective scopes contain write scopes .. so not a read-only configuration
						addLogEntry();
						addLogEntry("ERROR: You have authentication scopes that allow write operations. You need to remove your existing application access consent");
						addLogEntry();
						addLogEntry("Please login to https://account.live.com/consent/Manage and remove your existing application access consent");
						addLogEntry();
						// force exit
						releaseCurlEngine();
						if (returnOnAuthenticationFailure) {
							return false;
						}
						// Must force exit here, allow logging to be done
						forceExit();
					}
				}
			}

			if ("access_token" in response) {
				if (returnOnAuthenticationFailure) {
					try {
						if (strip(response["access_token"].str).empty || !("refresh_token" in response) || strip(response["refresh_token"].str).empty || !("expires_in" in response)) {
							addLogEntry("Invalid authentication response from OneDrive. Required authentication token data was missing.");
							return false;
						}
					} catch (JSONException exception) {
						addLogEntry("Invalid authentication response from OneDrive. Required authentication token data could not be processed.");
						return false;
					}
				}
				// Process the response JSON
				return processAuthenticationJSON(response);
			} else {
				// Release curl engine
				releaseCurlEngine();
				// Log error message
				addLogEntry("\nInvalid authentication response from OneDrive. Please check the response uri\n");
				if (returnOnAuthenticationFailure) {
					return false;
				}
				// re-authorize
				authorise();
				return false;
			}
		} else {
			// Release curl engine
			releaseCurlEngine();
			addLogEntry("Invalid response from the Microsoft Graph API. Unable to initialise OneDrive API instance.");
			if (returnOnAuthenticationFailure) {
				return false;
			}
			// Must force exit here, allow logging to be done
			forceExit();
		}

		return false;
	}

	// Process the authentication JSON
	private bool processAuthenticationJSON(JSONValue response) {
		// Set this function name
		string thisFunctionName = format("%s.%s", strip(__MODULE__) , strip(getFunctionName!({})));

		// Use 'access_token' and set in the application configuration
		appConfig.accessToken = "bearer " ~ strip(response["access_token"].str);

		// Do we print the current access token
		debugOutputAccessToken();

		// Obtain the 'refresh_token' and its expiry
		refreshToken = strip(response["refresh_token"].str);
		appConfig.accessTokenExpiration = Clock.currTime() + dur!"seconds"(response["expires_in"].integer());

		// Debug this response
		if (debugLogging) {addLogEntry("appConfig.accessTokenExpiration = " ~ to!string(appConfig.accessTokenExpiration), ["debug"]);}

		bool authenticationStatePersisted = true;

		if (!dryRun) {
			// Update the refreshToken in appConfig so that we can reuse it
			if (appConfig.refreshToken.empty) {
				// The access token is empty
				if (debugLogging) {addLogEntry("Updating appConfig.refreshToken with new refreshToken as appConfig.refreshToken is empty", ["debug"]);}
				appConfig.refreshToken = refreshToken;
			} else {
				// Is the access token different?
				if (appConfig.refreshToken != refreshToken) {
					// Update the memory version
					if (debugLogging) {addLogEntry("Updating appConfig.refreshToken with updated refreshToken", ["debug"]);}
					appConfig.refreshToken = refreshToken;
				}
			}

			// try and update the 'refresh_token' file on disk
			string temporaryRefreshTokenFilePath = buildPath(
				dirName(appConfig.refreshTokenFilePath),
				"." ~ baseName(appConfig.refreshTokenFilePath) ~ "." ~ randomUUID().toString() ~ ".tmp"
			);
			try {
				if (debugLogging) {addLogEntry("Updating 'refresh_token' on disk", ["debug"]);}
				std.file.write(temporaryRefreshTokenFilePath, "");
				if (debugLogging) {addLogEntry("Setting file permissions for: " ~ temporaryRefreshTokenFilePath, ["debug"]);}
				temporaryRefreshTokenFilePath.setAttributes(appConfig.returnSecureFilePermission());
				std.file.write(temporaryRefreshTokenFilePath, refreshToken);
				rename(temporaryRefreshTokenFilePath, appConfig.refreshTokenFilePath);
			} catch (FileException exception) {
				try {
					if (exists(temporaryRefreshTokenFilePath)) remove(temporaryRefreshTokenFilePath);
				} catch (FileException cleanupException) {
					if (debugLogging) {addLogEntry("Unable to clean temporary refresh token file: " ~ cleanupException.msg, ["debug"]);}
				}
				// display the error message
				displayFileSystemErrorMessage(exception.msg, thisFunctionName, appConfig.refreshTokenFilePath);
				authenticationStatePersisted = false;
			}
		}

		return authenticationStatePersisted;
	}

	private void generateNewAccessToken() {
		if (debugLogging) {addLogEntry("Need to generate a new access token for Microsoft OneDrive", ["debug"]);}
		// Has the client been configured to use Intune SSO via Microsoft Identity Broker (microsoft-identity-broker) dbus session
		if (appConfig.getValueBool("use_intune_sso")) {
			// The client is configured to use Intune SSO via Microsoft Identity Broker dbus session
			auto intuneAuthResult = acquire_token_silently(appConfig.intuneAccountDetails, clientId, redirectUrl, authUrl, graphBrokerScopes());
			JSONValue intuneBrokerJSONData = intuneAuthResult.brokerTokenResponse;
			// Is the JSON data valid?
			if ((intuneBrokerJSONData.type() == JSONType.object)) {
				// Does the JSON data have the required renewal elements:
				// - accessToken
				// - account (embedded or recoverable via broker)
				// - expiresOn
				if ((hasAccessTokenData(intuneBrokerJSONData)) && (hasUsableIntuneAccountData(intuneBrokerJSONData)) && (hasExpiresOn(intuneBrokerJSONData))) {
					// Details exist
					processIntuneResponse(intuneBrokerJSONData);
				} else {
					// Broker 3.x can return an error payload for silent renewal; fall back to interactive broker auth.
					if (debugLogging) {addLogEntry("Silent SSO access token renewal failed or returned an incomplete broker token response - falling back to interactive SSO authentication", ["debug"]);}
					auto interactiveAuthResult = acquire_token_interactive(clientId, redirectUrl, authUrl, graphBrokerScopes());
					JSONValue interactiveBrokerJSONData = interactiveAuthResult.brokerTokenResponse;
					if ((interactiveBrokerJSONData.type() == JSONType.object)) {
						if ((hasAccessTokenData(interactiveBrokerJSONData)) && (hasUsableIntuneAccountData(interactiveBrokerJSONData)) && (hasExpiresOn(interactiveBrokerJSONData))) {
							processIntuneResponse(interactiveBrokerJSONData);
						} else {
							addLogEntry("Required JSON elements are not present in the broker JSON response");
						}
					} else {
						addLogEntry("Invalid broker JSON response when attempting fallback interactive access token renewal");
					}
				}
			} else {
				// Not a valid JSON response
				addLogEntry("Invalid broker JSON response when attempting access token renewal");
			}
		} else if (!appConfig.getValueString("auth_token_command").empty) {
			if (!runAuthTokenCommand()) {
				addLogEntry("ERROR: Failed to generate a new access token using 'auth_token_command'");
				forceExit();
			}
		} else {
			// Normal authentication method
			auto postData = appender!(string)();
			postData ~= "client_id=" ~ clientId;
			postData ~= "&redirect_uri=" ~ redirectUrl;
			postData ~= "&refresh_token=" ~ to!string(refreshToken);
			postData ~= "&grant_type=refresh_token";
			acquireToken(postData.data.dup);
		}
	}

	// Check if the existing access token has expired, if it has, generate a new one
	private void checkAccessTokenExpired() {
		if (Clock.currTime() >= appConfig.accessTokenExpiration) {
			if (debugLogging) {addLogEntry("Microsoft OneDrive OAuth2 Access Token has expired. Must generate a new Microsoft OneDrive OAuth2 Access Token", ["debug"]);}
			generateNewAccessToken();
		} else {
			if (debugLogging) {addLogEntry("Microsoft OneDrive OAuth2 Access Token Valid Until (Local): " ~ to!string(appConfig.accessTokenExpiration), ["debug"]);}
		}
	}

	// Obtain an access token by running the configured 'auth_token_command'
	// The command must print a JSON object containing 'access_token' and either 'expires_in' or 'expires_at' to stdout
	private bool runAuthTokenCommand() {
		// The command must complete within this time, otherwise it is terminated
		Duration commandTimeout = dur!"seconds"(30);
		// The command may include arguments, so split these out and expand any '~' in the executable path
		string[] commandArguments = appConfig.getValueString("auth_token_command").split();
		commandArguments[0] = expandTilde(commandArguments[0]);

		// Start the command, capturing stdout and stderr
		ProcessPipes commandPipes;
		try {
			commandPipes = pipeProcess(commandArguments, Redirect.stdin | Redirect.stdout | Redirect.stderr);
		} catch (ProcessException exception) {
			addLogEntry("ERROR: 'auth_token_command' could not be started: " ~ exception.msg);
			return false;
		}
		// The command is not interactive, so close stdin immediately
		commandPipes.stdin.close();

		// Wait for the command to exit, terminating it if the timeout is reached
		auto commandDeadline = MonoTime.currTime + commandTimeout;
		auto commandStatus = tryWait(commandPipes.pid);
		while (!commandStatus.terminated) {
			if (MonoTime.currTime >= commandDeadline) {
				// Timeout reached - terminate the command
				kill(commandPipes.pid);
				wait(commandPipes.pid);
				addLogEntry("ERROR: 'auth_token_command' timed out after " ~ to!string(commandTimeout));
				return false;
			}
			Thread.sleep(dur!"msecs"(50));
			commandStatus = tryWait(commandPipes.pid);
		}

		// Read the command output
		string stdoutText = readAllFromFile(commandPipes.stdout);
		string stderrText = strip(readAllFromFile(commandPipes.stderr));

		// The command must exit successfully and produce output
		if (commandStatus.status != 0) {
			addLogEntry(format("ERROR: 'auth_token_command' exited with code %d: %s", commandStatus.status, stderrText));
			return false;
		} else if (stdoutText.empty) {
			addLogEntry("ERROR: 'auth_token_command' ran successfully but produced no output: " ~ appConfig.getValueString("auth_token_command"));
			return false;
		}

		// Parse and validate the command output
		try {
			JSONValue commandResponse = parseJSON(stdoutText);
			if (commandResponse.type != JSONType.object) {
				addLogEntry("ERROR: 'auth_token_command' output is not a JSON object");
				return false;
			}

			// Never log the JSON itself as it contains the access token
			auto accessTokenValue = "access_token" in commandResponse;
			if (accessTokenValue is null || accessTokenValue.type != JSONType.string || strip(accessTokenValue.str).empty) {
				addLogEntry("ERROR: 'auth_token_command' output has a missing or empty access_token");
				return false;
			}

			// Calculate when the access token expires
			SysTime expiryTime;
			if (auto expiresInValue = "expires_in" in commandResponse) {
				// 'expires_in' must be an integer number of seconds from now
				if (expiresInValue.type != JSONType.integer && expiresInValue.type != JSONType.uinteger) {
					addLogEntry("ERROR: 'auth_token_command' output has an invalid expires_in value: " ~ expiresInValue.toString());
					logAuthTokenExpiryFormats();
					return false;
				}
				expiryTime = Clock.currTime(UTC()) + dur!"seconds"(expiresInValue.get!long);
			} else if (auto expiresAtValue = "expires_at" in commandResponse) {
				// 'expires_at' must be an ISO 8601 string or an integer number of Unix epoch seconds
				try {
					if (expiresAtValue.type == JSONType.string) {
						// ISO 8601 string
						expiryTime = SysTime.fromISOExtString(expiresAtValue.str);
					} else if (expiresAtValue.type == JSONType.integer || expiresAtValue.type == JSONType.uinteger) {
						// Unix epoch seconds
						expiryTime = SysTime.fromUnixTime(expiresAtValue.get!long, UTC());
					} else {
						// Any other JSON type is not supported
						throw new DateTimeException("unsupported JSON type");
					}
				} catch (DateTimeException exception) {
					addLogEntry("ERROR: 'auth_token_command' output has an invalid expires_at value: " ~ expiresAtValue.toString());
					logAuthTokenExpiryFormats();
					return false;
				}
			} else {
				// No expiry was provided
				addLogEntry("ERROR: 'auth_token_command' output has no expires_in or expires_at");
				logAuthTokenExpiryFormats();
				return false;
			}

			// Store in appConfig (to match standard flow)
			appConfig.accessTokenExpiration = expiryTime;
			appConfig.accessToken = "bearer " ~ strip(accessTokenValue.str);
			addLogEntry("Access token from 'auth_token_command' expires at: " ~ to!string(expiryTime.toLocalTime()), ["verbose"]);
			return true;
		} catch (Exception exception) {
			// JSONException or DateTimeException
			addLogEntry("ERROR: 'auth_token_command' output could not be parsed: " ~ exception.msg);
			return false;
		}
	}

	// Log the accepted expiry formats for 'auth_token_command' output so that the user can correct their command
	private void logAuthTokenExpiryFormats() {
		addLogEntry("Accepted expiry formats in 'auth_token_command' output (one is required):");
		addLogEntry("  \"expires_in\": 3599                    - integer seconds from now");
		addLogEntry("  \"expires_at\": \"2026-12-26T14:00:00Z\"  - ISO 8601 string");
		addLogEntry("  \"expires_at\": 1798293600              - integer Unix epoch seconds");
	}

	// Read all data from the provided file until EOF
	private string readAllFromFile(File inputFile) {
		string fileContents;
		foreach (chunk; inputFile.byChunk(4096)) {
			fileContents ~= cast(const(char)[]) chunk;
		}
		return fileContents;
	}

	private string getAccessToken() {
		checkAccessTokenExpired();
		return to!string(appConfig.accessToken);
	}

	private void addAccessTokenHeader(string[string]* requestHeaders) {
		(*requestHeaders)["Authorization"] = getAccessToken();
	}

	// Return an empty header for URLs that must retain the existing handling.
	private string getSharePointTransferAuthorization(string url) {
		string resource = sharePointTransferResource(url, appConfig.getConfiguredSharePointDomainSuffix());
		if (resource.empty) return "";

		// Use the same account's runtime cache across parallel transfer workers.
		// Serialize token acquisition to avoid a token request per file.
		string permission = ".default";
		string cacheKey = tokenUrl ~ "|" ~ clientId ~ "|" ~ resource ~ "|" ~ permission;
		synchronized (appConfig) {
			auto cached = cacheKey in appConfig.sharePointTokens;
			if (cached !is null && Clock.currTime() < cached.expiry) {
				if (debugLogging) {addLogEntry("SharePoint OAuth2 Access Token Renewal Threshold (Local): " ~ to!string(cached.expiry) ~ " for " ~ resource, ["debug"]);}
				return cached.authorization;
			}
			if (cached !is null && debugLogging) {addLogEntry("SharePoint OAuth2 Access Token renewal required for " ~ resource, ["debug"]);}

			// Broker-managed accounts must acquire the SharePoint token through the broker.
			// Do not process this response as a Graph token or modify the broker account state.
			if (appConfig.getValueBool("use_intune_sso")) {
				if (appConfig.intuneAccountDetails.empty) {
					throw new SharePointAuthenticationException("No SSO account available for SharePoint resource authentication");
				}
				if (debugLogging) {addLogEntry("Requesting SharePoint access token via SSO for " ~ resource ~ " (" ~ permission ~ ")", ["debug"]);}
				auto brokerResult = acquire_token_silently(appConfig.intuneAccountDetails, clientId, redirectUrl, authUrl, [resource ~ "/" ~ permission]);
				JSONValue brokerData = brokerResult.brokerTokenResponse;
				if (broker_token_response_has_error(brokerData) || !hasAccessTokenData(brokerData) || !hasExpiresOn(brokerData)) {
					throw new SharePointAuthenticationException("Silent SSO SharePoint token acquisition failed or returned an invalid response; verify broker support and SharePoint consent");
				}
				string brokerAuthorization = "bearer " ~ strip(brokerData["accessToken"].str);
				if (brokerAuthorization == "bearer " || canFind(brokerAuthorization, '\r') || canFind(brokerAuthorization, '\n') || brokerAuthorization == appConfig.accessToken) {
					throw new SharePointAuthenticationException("Invalid SharePoint SSO bearer credential");
				}
				observeTokenScopes(brokerData, "SSO SharePoint", true);
				// Broker expiry is an absolute Unix timestamp in milliseconds.
				SysTime brokerExpiry = SysTime.fromUnixTime(brokerData["expiresOn"].integer / 1000);
				SysTime brokerAcquiredAt = Clock.currTime();
				if (brokerExpiry <= brokerAcquiredAt) {
					throw new SharePointAuthenticationException("SharePoint SSO access token has expired");
				}
				SysTime brokerRenewalTime = brokerExpiry - brokerAcquiredAt > dur!"seconds"(60) ? brokerExpiry - dur!"seconds"(60) : brokerExpiry;
				appConfig.sharePointTokens[cacheKey] = ApplicationConfig.SharePointToken(brokerAuthorization, brokerRenewalTime);
				if (debugLogging) {
					addLogEntry("SharePoint access token acquired via SSO for " ~ resource, ["debug"]);
					addLogEntry("SharePoint OAuth2 Access Token Valid Until (Local): " ~ to!string(brokerExpiry) ~ " for " ~ resource, ["debug"]);
					addLogEntry("SharePoint OAuth2 Access Token Renewal Threshold (Local): " ~ to!string(brokerRenewalTime) ~ " for " ~ resource, ["debug"]);
				}
				return brokerAuthorization;
			}

			const(char)[] currentRefreshToken = appConfig.refreshToken.empty ? refreshToken : appConfig.refreshToken;
			if (currentRefreshToken.empty) {
				throw new SharePointAuthenticationException("No refresh token available for SharePoint resource authentication");
			}

			string postData = "client_id=" ~ encodeComponent(clientId) ~
				"&grant_type=refresh_token&refresh_token=" ~ encodeComponent(to!string(currentRefreshToken)) ~
				"&scope=" ~ encodeComponent(resource ~ "/" ~ permission) ~
				"&redirect_uri=" ~ encodeComponent(redirectUrl);

			// Use a separate transport: the active download or upload engine may already
			// own callbacks, a file descriptor and an incremental upload hash.
			auto tokenEngine = new CurlEngine();
			scope(exit) object.destroy(tokenEngine);
			initialiseCurlEngine(tokenEngine);
			tokenEngine.connect(HTTP.Method.post, tokenUrl);
			tokenEngine.disableRedirectsForRequest();
			tokenEngine.setContent("application/x-www-form-urlencoded", postData);
			if (debugLogging) {addLogEntry("Requesting SharePoint access token for " ~ resource ~ " (" ~ permission ~ ")", ["debug"]);}
			CurlResponse tokenResponse;
			try {
				tokenResponse = tokenEngine.execute();
			} catch (CurlException exception) {
				throw new SharePointAuthenticationException("Unable to contact the SharePoint resource token endpoint");
			}
			auto data = tokenResponse.json();
			if (tokenResponse.statusLine.code != 200 || data.type != JSONType.object) {
				string reason = "SharePoint token acquisition failed (HTTP " ~ to!string(tokenResponse.statusLine.code) ~ ")";
				// Return only numeric Entra error codes, not the raw token response.
				if (data.type == JSONType.object && ("error_codes" in data) && data["error_codes"].type == JSONType.array) {
					foreach (const JSONValue code; data["error_codes"].array) {
						if (code.type == JSONType.integer) reason ~= " AADSTS" ~ to!string(code.integer);
					}
				}
				throw new SharePointAuthenticationException(reason ~ "; verify SharePoint delegated permission and consent");
			}
			if (!("access_token" in data) || data["access_token"].type != JSONType.string ||
				data["access_token"].str.empty || !("token_type" in data) ||
				data["token_type"].type != JSONType.string || data["token_type"].str.toLower() != "bearer" ||
				!("expires_in" in data) || data["expires_in"].type != JSONType.integer || data["expires_in"].integer <= 0) {
				throw new SharePointAuthenticationException("Invalid SharePoint resource token response");
			}
			string authorization = "bearer " ~ strip(data["access_token"].str);
			if (authorization == "bearer " || canFind(authorization, '\r') || canFind(authorization, '\n')) {
				throw new SharePointAuthenticationException("Invalid SharePoint bearer credential");
			}
			observeTokenScopes(data, "OAuth SharePoint", false);
			// Renew a little before expiry, independently of the Graph token. Do not
			// replace the existing refresh-token file during this resource-specific flow.
			long lifetime = data["expires_in"].integer;
			SysTime acquiredAt = Clock.currTime();
			SysTime expiry = acquiredAt + dur!"seconds"(lifetime);
			SysTime renewalTime = acquiredAt + dur!"seconds"(lifetime > 60 ? lifetime - 60 : lifetime);
			appConfig.sharePointTokens[cacheKey] = ApplicationConfig.SharePointToken(authorization, renewalTime);
			if (debugLogging) {
				addLogEntry("SharePoint access token acquired for " ~ resource, ["debug"]);
				addLogEntry("SharePoint OAuth2 Access Token Valid Until (Local): " ~ to!string(expiry) ~ " for " ~ resource, ["debug"]);
				addLogEntry("SharePoint OAuth2 Access Token Renewal Threshold (Local): " ~ to!string(renewalTime) ~ " for " ~ resource, ["debug"]);
			}
			return authorization;
		}
	}

	private void connect(HTTP.Method method, const(char)[] url, bool skipToken, CurlResponse response, string[string] requestHeaders=null) {
		// If we are debug logging, output the URL being accessed and the HTTP method being used to access that URL
		if (debugLogging) {addLogEntry("HTTP " ~ to!string(method) ~ " request to URL: " ~ to!string(url), ["debug"]);}

		// Check access token first in case the request is overridden
		if (!skipToken) addAccessTokenHeader(&requestHeaders);
		// The only skip-token GET/PUT/DELETE transfer call sites are the existing
		// upload-session operations. Leave pre-authenticated and Personal URLs alone.
		string sharePointAuthorization;
		if (skipToken && (method == HTTP.Method.get || method == HTTP.Method.put || method == HTTP.Method.del)) {
			sharePointAuthorization = getSharePointTransferAuthorization(to!string(url));
			if (!sharePointAuthorization.empty) requestHeaders["Authorization"] = sharePointAuthorization;
		}
		curlEngine.setResponseHolder(response);
		if (!sharePointAuthorization.empty) curlEngine.disableRedirectsForRequest();
		foreach(k, v; requestHeaders) {
			curlEngine.addRequestHeader(k, v);
		}
		curlEngine.connect(method, url);
	}

	private void performDelete(const(char)[] url, string[string] requestHeaders=null, string callingFunction=__FUNCTION__, int lineno=__LINE__) {
		bool validateJSONResponse = false;
		oneDriveErrorHandlerWrapper((CurlResponse response) {
			connect(HTTP.Method.del, url, false, response, requestHeaders);
			return curlEngine.execute();
		}, validateJSONResponse, callingFunction, lineno);
	}

	private void performPermanentDelete(const(char)[] url, string[string] requestHeaders=null, string callingFunction=__FUNCTION__, int lineno=__LINE__) {
		bool validateJSONResponse = false;
		oneDriveErrorHandlerWrapper((CurlResponse response) {
			connect(HTTP.Method.post, url, false, response, requestHeaders);
			curlEngine.setZeroContentLength();
			return curlEngine.execute();
		}, validateJSONResponse, callingFunction, lineno);
	}

	// Download a file based on the URL request
	private CurlResponse downloadFile(const(char)[] driveId, const(char)[] itemId, const(char)[] url, string filename, long fileSize, JSONValue onlineHash, out string promotedFromPath, long resumeOffset = 0, bool delegate(DownloadCommitInfo) inspectDownloadBeforeCommit = null, string callingFunction=__FUNCTION__, int lineno=__LINE__) {
		// Threshold for displaying download bar
		long thresholdFileSize = 4 * 2^^20; // 4 MiB

		// To support marking of partially-downloaded files. The staging pathname and its
		// final promotion are private to the download subsystem.
		string originalFilename = filename;
		string downloadFilename = buildDownloadStagingPath(originalFilename);

		// Multiple parallel workers can request the same canonical pathname. Serialize
		// the complete transaction here so two CurlEngine instances can never open,
		// write, resume, remove or promote the same deterministic '.partial' file at once.
		string canonicalLockPath = buildNormalizedPath(absolutePath(originalFilename));
		DownloadPathLockEntry downloadPathLock = acquireDownloadPathLock(canonicalLockPath);
		scope(exit) {
			releaseDownloadPathLock(canonicalLockPath, downloadPathLock);
		}

		// To support resumable downloads, configure the 'resumable data' file path
		string threadResumeDownloadFilePath = appConfig.resumeDownloadFilePath ~ "." ~ generateAlphanumericString();


		// A terminally failed transfer must remove only artifacts owned by that
		// transfer. The final path may contain the last successfully applied
		// version and must never be removed here. Preserve the partial file only
		// when a controlled force_xfer_abort has persisted resumable state.
		bool preservePartialForResume = false;

		scope(failure) {
			// Do not leak a resume offset into a later request using this Curl instance.
			curlEngine.resetDownloadResumeOffset();

			if (!preservePartialForResume) {
				safeRemove(downloadFilename);
				safeRemove(threadResumeDownloadFilePath);
			}
		}

		// Create a JSONValue with download state so this can be used when resuming, to evaluate if the online file has changed, and if we are able to resume in a safe manner
		JSONValue resumeDownloadData = JSONValue([
			"driveId":          JSONValue(to!string(driveId)),
			"itemId":           JSONValue(to!string(itemId)),
			"onlineHash":       onlineHash,
			"originalFilename": JSONValue(originalFilename),
			"downloadFilename": JSONValue(downloadFilename),
			"resumeOffset":     JSONValue(to!string(resumeOffset))
		]);

		// ----------------------------------------------------------------------
		// Progress state – must live for the whole downloadFile() call so that
		// retries triggered by oneDriveErrorHandlerWrapper() do NOT reset the
		// visible progress bar back to 0%.
		// ----------------------------------------------------------------------
		size_t expected_total_segments = 20;

		SysTime startTime = Clock.currTime();
		long   start_unix_time = startTime.toUnixTime();
		int    h, m, s;
		string etaString;
		bool   barInit = false;
		real   previousProgressPercent = 0.0; // last *displayed* percent
		real   percentCheck = 5.0;
		size_t segmentCount = 0;

		// Validate the JSON response
		bool validateJSONResponse = false;

		// Preserve the final CurlResponse returned by curlEngine.download() so it can
		// be returned to the caller after oneDriveErrorHandlerWrapper() completes.
		CurlResponse downloadResponse = null;

		oneDriveErrorHandlerWrapper((CurlResponse response) {
			// A retry starts a new transfer attempt. Do not allow a CurlResponse from a
			// previous failed attempt to be mistaken for completion if this attempt is
			// interrupted before curlEngine.download() returns.
			downloadResponse = null;

			if (debugLogging) {
				addLogEntry("downloadFile() wrapper response.hasStreamedQuickXorHash before download = " ~ to!string(response.hasStreamedQuickXorHash), ["debug"]);
				addLogEntry("downloadFile() wrapper response.streamedQuickXorHash before download = " ~ response.streamedQuickXorHash, ["debug"]);
			}
			connect(HTTP.Method.get, url, false, response);

			if (fileSize >= thresholdFileSize) {
				// ------------------------------------------------------------------
				// Determine an effective resume offset for this attempt.
				//
				//  - Start from the passed-in resumeOffset (from resume_download.*)
				//  - If a .partial file exists and is larger, prefer its size.
				//    This ensures we never re-download bytes we already have on disk.
				// ------------------------------------------------------------------
				long effectiveResumeOffset = resumeOffset;

				if (exists(downloadFilename)) {
					try {
						auto partialSize = cast(long) getSize(downloadFilename);
						if (partialSize > effectiveResumeOffset) {
							if (debugLogging) {
								addLogEntry(
									"Resumable download: detected existing partial file '" ~ downloadFilename ~
									"' of size " ~ to!string(partialSize) ~ " bytes",
									["debug"]
								);
								addLogEntry(
									"Adjusting resumable offset for '" ~ originalFilename ~
									"' from " ~ to!string(effectiveResumeOffset) ~
									" to " ~ to!string(partialSize),
									["debug"]
								);
							}
							effectiveResumeOffset = partialSize;
						}
					} catch (FileException ex) {
						if (debugLogging) {
							addLogEntry(
								"Failed to obtain size of partial download file '" ~ downloadFilename ~
								"': " ~ ex.msg,
								["debug"]
							);
						}
					}
				}

				// If we have a resumable offset to use, set this as the offset to use
				if (effectiveResumeOffset > 0) {
					curlEngine.setDownloadResumeOffset(effectiveResumeOffset);

					// Keep the JSON state in sync with the absolute offset
					resumeDownloadData["resumeOffset"] = JSONValue(to!string(effectiveResumeOffset));
				}

				// Setup progress bar to display
				curlEngine.http.onProgress = delegate int(size_t dltotal, size_t dlnow, size_t ultotal, size_t ulnow) {
					// Log entry construct
					string downloadLogEntry = "Downloading: " ~ filename ~ " ... ";

					// Handle SIGINT (CTRL-C) and SIGTERM (kill) events + 'force_xfer_abort'
					if ((exitHandlerTriggered) && (appConfig.getValueBool("force_xfer_abort"))) {
						// Persist the latest absolute download progress before aborting
						long absoluteNow = effectiveResumeOffset + cast(long) dlnow;
						if (absoluteNow > to!long(resumeDownloadData["resumeOffset"].str)) {
							resumeDownloadData["resumeOffset"] = JSONValue(to!string(absoluteNow));
							saveResumeDownloadFile(threadResumeDownloadFilePath, resumeDownloadData);
						}

						// Preserve the partial file only when resumable state was actually
						// persisted for this controlled abort. If persistence failed or no
						// progress was recorded, scope(failure) removes the orphan partial.
						preservePartialForResume = exists(threadResumeDownloadFilePath);

						if (debugLogging) {addLogEntry("Aborting file download due to application exit request + 'force_xfer_abort'", ["debug"]);}

						// Return non-zero to abort the active libcurl transfer
						return 1;
					}

					// ------------------------------------------------------------------
					// Compute absolute progress as bytes_on_disk + bytes_this_transfer.
					// This ensures that after a retry, the percentage continues from
					// (for example) 25% instead of restarting at 0%.
					// ------------------------------------------------------------------
					long absoluteNow = effectiveResumeOffset + cast(long)dlnow;

					long absoluteTotal;
					if (fileSize > 0) {
						absoluteTotal = fileSize;
					} else if (dltotal > 0) {
						absoluteTotal = effectiveResumeOffset + cast(long)dltotal;
					} else {
						absoluteTotal = absoluteNow; // best effort; avoids div-by-zero
					}

					if (absoluteTotal <= 0) {
						absoluteTotal = 1; // safety guard
					}

					// Floor to nearest whole number
					real currentDLPercent = floor(
						(cast(real) absoluteNow / cast(real) absoluteTotal) * 100.0
					);

					// Clamp just in case
					if (currentDLPercent < 0.0) {
						currentDLPercent = 0.0;
					} else if (currentDLPercent > 100.0) {
						currentDLPercent = 100.0;
					}

					// Debug logging (optional, but handy while we’re testing)
					if (debugLogging) {
						addLogEntry("", ["debug"]);
						addLogEntry("absoluteNow      = " ~ to!string(absoluteNow), ["debug"]);
						addLogEntry("absoluteTotal    = " ~ to!string(absoluteTotal), ["debug"]);
						addLogEntry("Percent Complete = " ~ to!string(currentDLPercent), ["debug"]);
					}

					// Have we started downloading (in absolute terms)?
					if (currentDLPercent > 0) {
						// Has the user set a data rate limit?
						// when using rate_limit, we will get odd download rates, for example:
						// Percent Complete = 24
						// Data Received    = 13080163
						// Expected Total   = 52428800
						// Percent Complete = 24
						// Data Received    = 13685777
						// Expected Total   = 52428800
						// Percent Complete = 26   <---- jumps to 26% missing 25%, thus fmod misses incrementing progress bar
						// Data Received    = 13685777
						// Expected Total   = 52428800
						// Percent Complete = 26

						if (appConfig.getValueLong("rate_limit") > 0) {
							// Under rate limiting, libcurl can "jump" the visible percentage,
							// e.g. 24% -> 26%, which can skip a clean 5% boundary.
							// To keep a stable 5% display (5, 10, 15, ...), we use a
							// catch-up loop that prints every missing 5% step up to
							// currentDLPercent, based on the *absolute* percentage.

							real nextPercent = previousProgressPercent + percentCheck;

							// Emit all missing 5% steps below 100%
							while (nextPercent < 100.0 && currentDLPercent >= nextPercent) {
								if (debugLogging) {
									addLogEntry("Incrementing Progress Bar (rate_limit) to " ~ to!string(nextPercent) ~ "%", ["debug"]);
								}

								segmentCount++;
								etaString = formatETA(calc_eta(segmentCount, expected_total_segments, start_unix_time));
								string percentage = leftJustify(to!string(cast(int) nextPercent) ~ "%", 5, ' ');
								addLogEntry(downloadLogEntry ~ percentage ~ etaString, ["consoleOnly"]);

								previousProgressPercent = nextPercent;
								nextPercent += percentCheck;
							}

							// Handle 100% exactly once
							if ((currentDLPercent >= 100.0) && (previousProgressPercent < 100.0)) {
								SysTime endTime = Clock.currTime();
								long end_unix_time = endTime.toUnixTime();
								int download_duration = cast(int)(end_unix_time - start_unix_time);
								dur!"seconds"(download_duration).split!("hours", "minutes", "seconds")(h, m, s);
								etaString = format!"| DONE in %02d:%02d:%02d"(h, m, s);
								string percentage = leftJustify("100%", 5, ' ');
								addLogEntry(downloadLogEntry ~ percentage ~ etaString, ["consoleOnly"]);

								previousProgressPercent = 100.0;
							}
						} else {
							// Non-rate-limited case: fmod-based behaviour but applied to the absolute percentage
							if ((isIdentical(fmod(currentDLPercent, percentCheck), 0.0)) &&
								(previousProgressPercent != currentDLPercent)) {
								// currentDLPercent matches a new increment
								if (debugLogging) {
									addLogEntry("Incrementing Progress Bar using fmod match", ["debug"]);
								}

								if (currentDLPercent != 100) {
									// Not 100% yet
									segmentCount++;
									etaString = formatETA(calc_eta(segmentCount, expected_total_segments, start_unix_time));
									string percentage = leftJustify(to!string(cast(int) currentDLPercent) ~ "%", 5, ' ');
									addLogEntry(downloadLogEntry ~ percentage ~ etaString, ["consoleOnly"]);
								} else {
									// 100% done
									SysTime endTime = Clock.currTime();
									long end_unix_time = endTime.toUnixTime();
									int download_duration = cast(int)(end_unix_time - start_unix_time);
									dur!"seconds"(download_duration).split!("hours", "minutes", "seconds")(h, m, s);
									etaString = format!"| DONE in %02d:%02d:%02d"(h, m, s);
									string percentage = leftJustify("100%", 5, ' ');
									addLogEntry(downloadLogEntry ~ percentage ~ etaString, ["consoleOnly"]);
								}

								previousProgressPercent = currentDLPercent;
							}
						}

						// Has our absolute offset advanced?
						if (absoluteNow > to!long(resumeDownloadData["resumeOffset"].str)) {
							// Update resumeOffset for this progress event with the latest absolute offset
							resumeDownloadData["resumeOffset"] = JSONValue(to!string(absoluteNow));

							// Save resumable download data - this needs to be saved on every onProgress event that is processed
							saveResumeDownloadFile(threadResumeDownloadFilePath, resumeDownloadData);
						}
					} else {
						// We may get frequent progress callbacks at 0%, make sure we initialise the bar once per overall download
						if ((currentDLPercent == 0) && (!barInit)) {
							etaString = "|  ETA    --:--:--";
							string percentage = leftJustify("0%", 5, ' ');
							addLogEntry(downloadLogEntry ~ percentage ~ etaString, ["consoleOnly"]);
							barInit = true;
						}
					}

					return 0;
				};
			} else {
				// No progress bar, no resumable download
			}

			// Ensure curlEngine.download() continues to populate the wrapper-owned
			// CurlResponse, preserving metadata such as streamed hashes.
			curlEngine.setResponseHolder(response);

			// Capture the result of the download action. CurlEngine writes only to the
			// temporary path; the final path is promoted after the wrapper has validated
			// the HTTP response. Rejected response bodies are discarded so they cannot
			// contaminate a resumable partial before a transient retry.
			auto result = curlEngine.download(
				downloadFilename,
				(int httpStatusCode) => isSuccessfulDownloadResponseCode(httpStatusCode),
				(string redirectUrl) => getSharePointTransferAuthorization(redirectUrl)
			);
			if (result !is null) {
				if (debugLogging) {
					addLogEntry("downloadFile() result.hasStreamedQuickXorHash = " ~ to!string(result.hasStreamedQuickXorHash), ["debug"]);
					addLogEntry("downloadFile() result.streamedQuickXorHash = " ~ result.streamedQuickXorHash, ["debug"]);
				}

				// A rejected HTTP response may still report received bytes through the
				// progress callback even though CurlEngine deliberately discarded its body.
				// Reconcile resumable state with the actual partial-file size before the
				// wrapper performs any transient retry/backoff.
				if (!isSuccessfulDownloadResponseCode(result.statusLine.code)) {
					long actualPartialSize = 0;
					if (exists(downloadFilename)) {
						actualPartialSize = cast(long) getSize(downloadFilename);
					}

					resumeDownloadData["resumeOffset"] = JSONValue(to!string(actualPartialSize));
					if ((fileSize >= thresholdFileSize) && (actualPartialSize > 0)) {
						saveResumeDownloadFile(threadResumeDownloadFilePath, resumeDownloadData);
					} else {
						safeRemove(threadResumeDownloadFilePath);
					}
				}
			}
			if (debugLogging) {
				addLogEntry("downloadFile() wrapper response.hasStreamedQuickXorHash after download = " ~ to!string(response.hasStreamedQuickXorHash), ["debug"]);
				addLogEntry("downloadFile() wrapper response.streamedQuickXorHash after download = " ~ response.streamedQuickXorHash, ["debug"]);
			}
			downloadResponse = result;

			// Return the applicable result. HTTP status validation and any configured
			// retry are performed by oneDriveErrorHandlerWrapper().
			return result;
		}, validateJSONResponse, callingFunction, lineno);

		// A controlled force_xfer_abort returns without a completed CurlResponse.
		// Keep the partial only when resumable state was actually persisted.
		if (downloadResponse is null) {
			curlEngine.resetDownloadResumeOffset();
			if (!exists(threadResumeDownloadFilePath)) {
				safeRemove(downloadFilename);
			}
			return null;
		}

		// Generic API response handling accepts selected redirect responses, but a
		// file download is complete only when the final response is content-bearing
		// success (2xx, or the existing HTTP/2 compatibility code 0). A final redirect
		// must never promote an empty or redirect-response partial into place.
		if (!isSuccessfulDownloadResponseCode(downloadResponse.statusLine.code)) {
			if (downloadResponse.statusLine.reason.length == 0) {
				downloadResponse.statusLine.reason = getMicrosoftGraphStatusMessage(downloadResponse.statusLine.code);
			}
			throw new OneDriveException(downloadResponse.statusLine.code, downloadResponse.statusLine.reason, downloadResponse);
		}

		// The HTTP transfer is complete and accepted, but the canonical destination has
		// not yet been touched. Generate neutral facts about the private staging file so
		// sync.d can perform the existing Graph integrity inspection and data-preservation
		// policy without ever seeing the staging pathname itself.
		DownloadCommitInfo downloadCommitInfo;
		downloadCommitInfo.transferEndTime = Clock.currTime();
		downloadCommitInfo.size = cast(long) getSize(downloadFilename);
		downloadCommitInfo.hasStreamedQuickXorHash = downloadResponse.hasStreamedQuickXorHash;
		downloadCommitInfo.streamedQuickXorHash = downloadResponse.streamedQuickXorHash;

		bool expectedQuickXorHash = (onlineHash.type == JSONType.object) &&
			("quickXorHash" in onlineHash) &&
			(onlineHash["quickXorHash"].type == JSONType.string) &&
			!onlineHash["quickXorHash"].str.empty;
		bool disableDownloadValidation = appConfig.getValueBool("disable_download_validation");

		// Preserve the existing hash-selection semantics from sync.d. A generated
		// QuickXorHash is required when no streamed value is available, and also for
		// the non-Personal --disable-download-validation AIP/SharePoint enrichment path.
		if ((expectedQuickXorHash && !downloadCommitInfo.hasStreamedQuickXorHash) ||
			(disableDownloadValidation && (appConfig.accountType != "personal"))) {
			downloadCommitInfo.generatedQuickXorHash = computeQuickXorHash(downloadFilename);
		}

		// When no QuickXorHash was supplied by Graph, sync.d falls back to SHA256 for
		// download-integrity evaluation. Generate that value while the staging file is
		// still private to this layer.
		if (!expectedQuickXorHash && !disableDownloadValidation) {
			downloadCommitInfo.generatedSHA256Hash = computeSHA256Hash(downloadFilename);
		}

		// Snapshot the current canonical file around the sync-layer inspection callback.
		// The callback may create a non-destructive safeBackup, but it must not replace
		// or otherwise modify the canonical object. A genuine local edit that occurs
		// while the completed download is being inspected must win over this replacement.
		bool canonicalExistsBeforeInspection = exists(originalFilename);
		string canonicalHashBeforeInspection;
		if (canonicalExistsBeforeInspection) {
			canonicalHashBeforeInspection = computeQuickXorHash(originalFilename);
			if (canonicalHashBeforeInspection.empty) {
				addLogEntry("ERROR: Unable to verify canonical file before download commit; refusing replacement: " ~ originalFilename, ["error", "notify"]);
				safeRemove(downloadFilename);
				safeRemove(threadResumeDownloadFilePath);
				curlEngine.resetDownloadResumeOffset();
				return null;
			}
		}

		if ((inspectDownloadBeforeCommit !is null) && !inspectDownloadBeforeCommit(downloadCommitInfo)) {
			// sync.d rejected the completed staging file or could not preserve required
			// local data. Discard only the transfer-owned staging artifact; any existing
			// canonical file remains untouched.
			safeRemove(downloadFilename);
			safeRemove(threadResumeDownloadFilePath);
			curlEngine.resetDownloadResumeOffset();
			return null;
		}

		// Recheck the canonical path after sync.d has completed integrity inspection
		// and any safeBackup preservation. If its existence or bytes changed while the
		// commit was being prepared, local intent wins and the staged replacement is
		// discarded for a later reconciliation.
		bool canonicalExistsAfterInspection = exists(originalFilename);
		bool canonicalChangedDuringInspection = canonicalExistsAfterInspection != canonicalExistsBeforeInspection;
		if (!canonicalChangedDuringInspection && canonicalExistsAfterInspection) {
			string canonicalHashAfterInspection = computeQuickXorHash(originalFilename);
			canonicalChangedDuringInspection = canonicalHashAfterInspection.empty ||
				(canonicalHashAfterInspection != canonicalHashBeforeInspection);
		}

		if (canonicalChangedDuringInspection) {
			addLogEntry("WARNING: Canonical file changed while the validated replacement was being committed; refusing promotion: " ~ originalFilename, ["info", "notify"]);
			safeRemove(downloadFilename);
			safeRemove(threadResumeDownloadFilePath);
			curlEngine.resetDownloadResumeOffset();
			return null;
		}

		// onedrive.d owns the completed staging file for the entire transaction. The
		// only successful exit is after the accepted staging object has been promoted
		// to the canonical pathname. Keep the current retry-aware filesystem handling.
		if (!safeRename(downloadFilename, originalFilename, false)) {
			addLogEntry("ERROR: Validated download could not be promoted; retaining any existing canonical file: " ~ originalFilename, ["error", "notify"]);
			safeRemove(downloadFilename);
			safeRemove(threadResumeDownloadFilePath);
			curlEngine.resetDownloadResumeOffset();
			return null;
		}

		// Successful canonical promotion completes resumable-download state.
		// Publish the exact move source; sync.d must not reconstruct the staging name.
		promotedFromPath = downloadFilename;
		safeRemove(threadResumeDownloadFilePath);
		curlEngine.resetDownloadResumeOffset();

		// Return the CurlResponse captured from the successful download attempt.
		if (downloadResponse !is null) {
			if (debugLogging) {
				addLogEntry("downloadFile() final downloadResponse.hasStreamedQuickXorHash = " ~ to!string(downloadResponse.hasStreamedQuickXorHash), ["debug"]);
				addLogEntry("downloadFile() final downloadResponse.streamedQuickXorHash = " ~ downloadResponse.streamedQuickXorHash, ["debug"]);
			}
		}
		return downloadResponse;
	}

	// Save the resume download data
	private void saveResumeDownloadFile(string threadResumeDownloadFilePath, JSONValue resumeDownloadData) {
		// Set this function name
		string thisFunctionName = format("%s.%s", strip(__MODULE__) , strip(getFunctionName!({})));

		try {
			std.file.write(threadResumeDownloadFilePath, resumeDownloadData.toString());
		} catch (FileException e) {
			// display the error message
			displayFileSystemErrorMessage(e.msg, thisFunctionName, threadResumeDownloadFilePath);
		}
	}

	private JSONValue get(string url, bool skipToken = false, string[string] requestHeaders=null, string callingFunction=__FUNCTION__, int lineno=__LINE__) {
		bool validateJSONResponse = true;
		return oneDriveErrorHandlerWrapper((CurlResponse response) {
			connect(HTTP.Method.get, url, skipToken, response, requestHeaders);
			return curlEngine.execute();
		}, validateJSONResponse, callingFunction, lineno);
	}

	private JSONValue patch(const(char)[] url, const(char)[] patchData, bool validateJSONResponseInput, string[string] requestHeaders=null, const(char)[] contentType = "application/json", string callingFunction=__FUNCTION__, int lineno=__LINE__) {
		bool validateJSONResponse = validateJSONResponseInput;
		return oneDriveErrorHandlerWrapper((CurlResponse response) {
			connect(HTTP.Method.patch, url, false, response, requestHeaders);
			curlEngine.setContent(contentType, patchData);
			return curlEngine.execute();
		}, validateJSONResponse, callingFunction, lineno);
	}

	private JSONValue post(const(char)[] url, const(char)[] postData, string[string] requestHeaders=null, bool skipToken = false, const(char)[] contentType = "application/json", string callingFunction=__FUNCTION__, int lineno=__LINE__) {
		bool validateJSONResponse = true;
		return oneDriveErrorHandlerWrapper((CurlResponse response) {
			connect(HTTP.Method.post, url, skipToken, response, requestHeaders);
			curlEngine.setContent(contentType, postData);
			return curlEngine.execute();
		}, validateJSONResponse, callingFunction, lineno);
	}

	private JSONValue put(const(char)[] url, string filepath, bool skipToken=false, string contentRange=null, ulong offset=0, ulong offsetSize=0, bool startUploadStreamHash=false, bool finishUploadStreamHash=false, UploadSourceIdentity expectedSource = UploadSourceIdentity.init, string callingFunction=__FUNCTION__, int lineno=__LINE__) {
		bool validateJSONResponse = true;
		return oneDriveErrorHandlerWrapper((CurlResponse response) {
			scope(failure) {
				if (startUploadStreamHash) {
					curlEngine.cancelUploadStreamHash();
				}
			}

			connect(HTTP.Method.put, url, skipToken, response);
			if (startUploadStreamHash) {
				curlEngine.beginUploadStreamHash();
			}
			curlEngine.setFile(filepath, contentRange, offset, offsetSize, expectedSource);
			auto uploadResponse = curlEngine.execute();
			if (finishUploadStreamHash) {
				curlEngine.finishUploadStreamHash(uploadResponse);
				if (debugLogging) {
					addLogEntry("response.hasStreamedQuickXorHash = " ~ to!string(response.hasStreamedQuickXorHash), ["debug"]);
					addLogEntry("response.streamedQuickXorHash = " ~ response.streamedQuickXorHash, ["debug"]);
				}
			}
			return uploadResponse;
		}, validateJSONResponse, callingFunction, lineno);
	}

	// Wrapper function for all requests to OneDrive API
	// - This should throw a OneDriveException so that this exception can be handled appropriately elsewhere in the application
	private JSONValue oneDriveErrorHandlerWrapper(CurlResponse delegate(CurlResponse response) executer, bool validateJSONResponse, string callingFunction, int lineno) {
		// Create a new 'curl' response
		response = new CurlResponse();

		// Other wrapper variables
		int retryAttempts = 0;
		int baseBackoffInterval = 1; // Base backoff interval in seconds
		int maxRetryCount = 175200; // Approx 365 days based on maxBackoffInterval + appConfig.defaultDataTimeout
		//int maxRetryCount = 5; // Temp
		int maxBackoffInterval = 120; // Maximum backoff interval in seconds
		int thisBackOffInterval = 0;
		int timestampAlign = 0;
		JSONValue result;
		SysTime currentTime;
		SysTime retryTime;
		bool retrySuccess = false;
		bool transientError = false;
		bool retryTriggeredBy429 = false;
		bool sslVerifyPeerDisabled = false;

		while (!retrySuccess) {
			// Reset thisBackOffInterval
			thisBackOffInterval = 0;
			transientError = false;

			if (retryAttempts >= 1) {
				// re-try log entry & clock time
				retryTime = Clock.currTime();
				retryTime.fracSecs = Duration.zero;
				if (!retryTriggeredBy429 || verboseLogging) {
					addLogEntry("Retrying the respective Microsoft Graph API call for Internal Thread ID: " ~ to!string(curlEngine.internalThreadId) ~ " (Timestamp: " ~ to!string(retryTime) ~ ") ...");
				}
			}

			// Reset the 429 retry marker before attempting the next request. If this
			// attempt is throttled, the exception handler below will set it again.
			retryTriggeredBy429 = false;

			try {
				response.reset();
				response = executer(response);
				// Check for a valid response
				if (response.hasResponse) {
					// Process the response
					result = response.json();

					// Preserve any streamed QuickXorHash calculated by curlEngine against
					// the JSON response returned to callers. This keeps upload validation
					// able to consume the streamed hash without changing the public upload
					// return type away from JSONValue.
					if (response.hasStreamedQuickXorHash && (result.type() == JSONType.object)) {
						result["streamedQuickXorHash"] = JSONValue(response.streamedQuickXorHash);
					}

					// Print response if 'debugHTTPSResponse' is flagged
					if (debugHTTPSResponse){
						if (debugLogging) {addLogEntry("Microsoft Graph API Response: " ~ response.dumpResponse(), ["debug"]);}
					}

					// Check http response code, raise a OneDriveException if the operation was not successfully performed
					if (checkHttpResponseCode(response.statusLine.code) ||
						(response.rejectRedirect && response.statusLine.code >= 300 && response.statusLine.code < 400)) {
						// 'curl' on platforms like Ubuntu does not reliably provide the 'http.statusLine.reason' when using HTTP/2
						// This is a curl bug, but because Ubuntu uses old packages and never updates them, we are stuck with working around this bug
						if (response.statusLine.reason.length == 0) {
							// No 'reason', fetch what it should have been
							response.statusLine.reason = getMicrosoftGraphStatusMessage(response.statusLine.code);
						}

						// Why are throwing a OneDriveException - do not do this for a 404 error as this is not required as we use a 404 if things are not online, to create them
						if (response.statusLine.code != 404) {
							if (debugLogging) {
								addLogEntry("response.statusLine.code: " ~ to!string(response.statusLine.code), ["debug"]);
								addLogEntry("response.statusLine.reason: " ~ to!string(response.statusLine.reason), ["debug"]);
								addLogEntry("actual curl response: " ~ to!string(response), ["debug"]);
							}
						}

						// For every HTTP error status code, including those from 3xx (other Redirection codes excluding 302), 4xx (Client Error), and 5xx (Server Error) series, will trigger the following line of code.
						throw new OneDriveException(response.statusLine.code, response.statusLine.reason, response);
					}

					// Do we need to validate the JSON response?
					if (validateJSONResponse) {
						const code = response.statusLine.code;

						// 204 = No Content is a valid success response for some Graph operations (e.g. PATCH/DELETE).
						// In that case, there is no JSON payload to validate.
						if (code != 204) {
							// If caller expects JSON, an empty body is not acceptable
							if (response.content.length == 0) {
								throw new OneDriveException( 0, "Caller requested a JSON object response, but the response body was empty", response);
							}

							// Body is present: it must be a JSON object
							if (result.type() != JSONType.object) {
								throw new OneDriveException(0, "Caller requested a JSON object response, but the response was not a JSON object", response);
							}
						}
					}

					// If we get to this point, there is no error from http.perform() on re-try
					// If retryAttempts is greater than 0, it means we were re-trying the request
					if (retryAttempts > 0) {
						// unset the fresh connect option as this then creates performance issues if left enabled
						unsetFreshConnectOption();
					}

					// On successful http.perform() processing, break out of the loop
					break;
				} else {
					// Throw a custom 506 error
					// Whilst this error code is a bit more esoteric and typically involves content negotiation issues that lead to a configuration error on the server, but it could be loosely
					// interpreted to signal that the response received didn't meet the expected criteria or format.
					throw new OneDriveException(506, "Received an unexpected response from Microsoft OneDrive", response);
				}
			// A 'curl' exception was thrown
			} catch (CurlException exception) {
				// Handle 'curl' exception errors

				// Was exitHandlerTriggered flagged
				if (!exitHandlerTriggered) {
					// Detail the curl exception, debug output only
					if (debugLogging) {
						addLogEntry("Handling a curl exception:", ["debug"]);
						addLogEntry(to!string(response), ["debug"]);
					}
				} else {
					// exitHandlerTriggered triggered
					if (appConfig.getValueBool("force_xfer_abort")) {
						// we do not want to retry .. this is force abort
						return result;
					}
				}

				// Parse and display error message received from OneDrive
				if (debugLogging) {addLogEntry(callingFunction ~ "() - Generated a OneDrive CurlException", ["debug"]);}
				auto errorArray = splitLines(exception.msg);
				string errorMessage = errorArray[0];

				// CURLE_READ_ERROR (26) on a fragment is a local upload-body failure.
				// Retrying the same fragment indefinitely cannot repair its source.
				// Phobos CurlException does not expose CURLcode, so identify the
				// libcurl diagnostic only for this specific upload operation.
				if (canFind(callingFunction, "uploadFragment") &&
					canFind(errorMessage, "Failed to open/read local data from file/application")) {
					throw new UploadSourceInvalidException("Local source could not be read during fragment upload: " ~ errorMessage);
				}

				// Configure libcurl to perform a fresh connection
				setFreshConnectOption();

				// What is contained in the curl error message?
				// Handle the following:
				// - Couldn't connect to server on handle
				// - Could not connect to server on handle (changed noticed in curl 8.14.1, possibly done earlier ...)
				// - Couldn't resolve host name on handle
				// - Could not resolve host name on handle (changed noticed in curl 8.14.1, possibly done earlier ...)
				// - Timeout was reached on handle
				if (canFind(errorMessage, "connect to server on handle") || canFind(errorMessage, "resolve host name on handle") || canFind(errorMessage, "resolve hostname on handle") || canFind(errorMessage, "Timeout was reached on handle")) {
					// Connectivity to Microsoft OneDrive was lost
					addLogEntry("Internet connectivity to Microsoft OneDrive service has been interrupted .. re-trying in the background");

					// What caused the initial curl exception?
					// - DNS resolution issue
					if (canFind(errorMessage, "resolve host name on handle")) {
						if (debugLogging) {addLogEntry("Unable to resolve server - DNS access blocked?", ["debug"]);}
					}
					// - connection issue
					if (canFind(errorMessage, "connect to server on handle")) {
						if (debugLogging) {addLogEntry("Unable to connect to server - HTTPS access blocked?", ["debug"]);}
					}
					// - timeout issue
					if (canFind(errorMessage, "Timeout was reached on handle")) {
						// Common cause is libcurl trying IPv6 DNS resolution when there are only IPv4 DNS servers available
						if (verboseLogging) {
							addLogEntry("A libcurl timeout has been triggered - data transfer too slow, no DNS resolution response, no server response or operational timeout", ["verbose"]);
							// There are 3 common causes for this issue:
							// 1. Usually poor DNS resolution where libcurl flip/flops to use IPv6 and is unable to resolve
							// 2. A device between the user and Microsoft OneDrive is unable to correctly handle HTTP/2 communication
							// 3. No Internet access from this system at this point in time
							addLogEntry(" - IPv6 DNS resolution issues may be causing timeouts. Consider setting 'ip_protocol_version' to IPv4 to potentially avoid this", ["verbose"]);
							addLogEntry(" - HTTP/2 compatibility issues might also be interfering with your system. Use 'force_http_11' to switch to HTTP/1.1 to potentially avoid this", ["verbose"]);
							addLogEntry(" - Ensure 'operation_timeout' is configured for the conditions of your network, covering DNS lookups, connection setup, TLS negotiation, and how long data transfers normally take", ["verbose"]);
							addLogEntry(" - If these options do not resolve this timeout issue, please use --debug-https to diagnose this issue further.", ["verbose"]);
						}
					}
				} else {
					// Some other 'libcurl' error was returned
					if (isCurlCACertificateReadError(errorMessage)) {
						// CURLE_SSL_CACERT_BADFILE (77) is a local CA certificate read failure.
						// Retain the original libcurl diagnostic, discard the affected handle,
						// and let the existing retry/backoff path retry with a new CurlEngine.
						addLogEntry("WARNING: libcurl was unable to read the SSL CA certificate bundle; discarding the affected CurlEngine and retrying the request.");
						addLogEntry("libcurl error: " ~ errorMessage);
						replaceCurlEngine();
					} else {
						// Was this a curl initialization error?
						if (canFind(errorMessage, "Failed initialization on handle")) {
							// initialization error ... prevent a run-away process if we have zero disk space
							ulong localActualFreeSpace = getAvailableDiskSpace(".");
							if (localActualFreeSpace == 0) {
								addLogEntry("ERROR: Zero disk space detected");
								// Must force exit here, allow logging to be done
								forceExit();
							}
						} else {
							// Unknown curl error
							displayGeneralErrorMessage(exception, callingFunction, lineno);

							// Fallback: Ensure retry interval is enforced in case of unknown CurlException
							if (thisBackOffInterval == 0) {
								thisBackOffInterval = calculateBackoff(retryAttempts, baseBackoffInterval, maxBackoffInterval);
								if (thisBackOffInterval <= 0) {
									thisBackOffInterval = 1;
									addLogEntry("WARNING: Enforcing minimum backoff interval of 1 second – unclassified CurlException");
								}
							}
						}
					}
				}

			// A OneDrive API exception was thrown
			} catch (SharePointAuthenticationException exception) {
				// Token-endpoint errors must retain their own diagnostic, rather than
				// being rewritten using the incomplete transfer response.
				throw exception;
			} catch (OneDriveException exception) {
				// https://developer.overdrive.com/docs/reference-guide
				// https://learn.microsoft.com/en-us/onedrive/developer/rest-api/concepts/errors?view=odsp-graph-online
				// https://learn.microsoft.com/en-us/graph/errors

				/**
					HTTP/1.1 Response handling

					Errors in the OneDrive API are returned using standard HTTP status codes, as well as a JSON error response object. The following HTTP status codes should be expected.

					Status code		Status message						Description
					100				Continue							Continue
					200 			OK									Request was handled OK
					201 			Created								This means you've made a successful POST to checkout, lock in a format, or place a hold
					204				No Content							This means you've made a successful DELETE to remove a hold or return a title

					400				Bad Request							Cannot process the request because it is malformed or incorrect.
					401				Unauthorized						Required authentication information is either missing or not valid for the resource.
					403				Forbidden							Access is denied to the requested resource. The user might not have enough permission.
					404				Not Found							The requested resource doesn’t exist.
					405				Method Not Allowed					The HTTP method in the request is not allowed on the resource.
					406				Not Acceptable						This service doesn’t support the format requested in the Accept header.
					408				Request Time out					CUSTOM ERROR - Not expected from OneDrive, but can be used to handle Internet connection failures the same (fallback and try again)
					409				Conflict							The current state conflicts with what the request expects. For example, the specified parent folder might not exist.
					410				Gone								The requested resource is no longer available at the server.
					411				Length Required						A Content-Length header is required on the request.
					412				Precondition Failed					A precondition provided in the request (such as an if-match header) does not match the resource's current state.
					413				Request Entity Too Large			The request size exceeds the maximum limit.
					415				Unsupported Media Type				The content type of the request is a format that is not supported by the service.
					416				Requested Range Not Satisfiable		The specified byte range is invalid or unavailable.
					422				Unprocessable Entity				Cannot process the request because it is semantically incorrect.
					423				Locked								The file is currently checked out or locked for editing by another user
					429				Too Many Requests					Client application has been throttled and should not attempt to repeat the request until an amount of time has elapsed.

					500				Internal Server Error				There was an internal server error while processing the request.
					501				Not Implemented						The requested feature isn’t implemented.
					502				Bad Gateway							The service was unreachable
					503				Service Unavailable					The service is temporarily unavailable. You may repeat the request after a delay. There may be a Retry-After header.
					504				Gateway Timeout						The server, which is acting as a gateway or proxy, did not receive a timely response from an upstream server it needed to access in order to complete the request
					506				Variant Also Negotiates				CUSTOM ERROR - Received an unexpected response from Microsoft OneDrive
					507				Insufficient Storage				The maximum storage quota has been reached.
					509				Bandwidth Limit Exceeded			Your app has been throttled for exceeding the maximum bandwidth cap. Your app can retry the request again after more time has elapsed.

					HTTP/2 Response handling

					0				OK

				**/

				// Detail the OneDriveAPI exception, debug output only
				if (debugLogging) {
					addLogEntry("Handling a OneDrive API exception:", ["debug"]);
					addLogEntry(to!string(response), ["debug"]);

					// Parse and display error message received from OneDrive
					addLogEntry(callingFunction ~ "() - Generated a OneDriveException", ["debug"]);
				}

				// Perform action based on the HTTP Status Code
				switch(exception.httpStatusCode) {

					//  0 - OK ... HTTP/2 version of 200 OK
					case 0:
						break;
					//  100 - Continue
					case 100:
						break;

					//  408 - Request Time Out
					//  429 - Too Many Requests, backoff
					case 408,429:
						// If OneDrive sends a status code 429 then this function will be used to process the Retry-After response header which contains the value by which we need to wait
						if (exception.httpStatusCode == 408) {
							addLogEntry("Handling a Microsoft Graph API HTTP 408 Response Code (Request Time Out) - Internal Thread ID: " ~ to!string(curlEngine.internalThreadId));
						} else {
							// HTTP 429 is an expected, retryable throttling response. Keep the
							// detail available in verbose/debug modes without alarming users
							// during normal application operation.
							if (verboseLogging) {
								addLogEntry("Handling a Microsoft Graph API HTTP 429 Response Code (Too Many Requests) - Internal Thread ID: " ~ to!string(curlEngine.internalThreadId), ["verbose"]);
							}
							retryTriggeredBy429 = true;
						}
						// Read in the Retry-After HTTP header as set and delay as per this value before retrying the request
						thisBackOffInterval = response.getRetryAfterValue();
						if (debugLogging) {addLogEntry("Using Retry-After Value = " ~ to!string(thisBackOffInterval), ["debug"]);}
						transientError = true;
						break;
					//  Transient server errors
					//  500 - Internal Server Error
					//  502 - Bad Gateway
					//  503 - Service Unavailable
					//  504 - Gateway Timeout
					case 500,502,503,504:
						auto errorArray = splitLines(exception.msg);
						addLogEntry(to!string(errorArray[0]) ~ " when attempting to query the Microsoft Graph API Service - retrying applicable request in 30 seconds - Internal Thread ID: " ~ to!string(curlEngine.internalThreadId));
						if (debugLogging) {addLogEntry("Thread sleeping for 30 seconds before retrying transient Microsoft Graph API server error", ["debug"]);}
						// Transient error - try again in 30 seconds
						thisBackOffInterval = 30;
						transientError = true;
						break;
					// Default
					default:
						// This exception should be then passed back to the original calling function for handling a OneDriveException
						throw new OneDriveException(response.statusLine.code, response.statusLine.reason, response);
				}

			// A FileSystem exception was thrown from somewhere
			} catch (FileException exception) {
				// There was a file system error - display the error message
				displayFileSystemErrorMessage(exception.msg, callingFunction, ""); // as we have no file path reference here, use a blank input
				throw new OneDriveException(9999, "There was a local file system error during OneDrive request: " ~ exception.msg, response);
			// A OneDriveError was thrown
			} catch (OneDriveError exception) {
				// Disk space error or SSL error caused a OneDriveError to be thrown

				/**

				DO NOT UNCOMMENT THIS CODE UNLESS TESTING FOR THIS ISSUE: System SSL CA certificates are missing or unreadable by libcurl

				// Disk space error or SSL error
				if (getAvailableDiskSpace(".") == 0) {
					// Must exit
					forceExit();
				} else {
					// Catch the SSL error
					addLogEntry("WARNING: Disabling SSL peer verification due to libcurl failing to access the system CA certificate bundle (CAfile missing, unreadable, or misconfigured).");
					sslVerifyPeerDisabled = true;
					curlEngine.setDisableSSLVerifyPeer();
				}

				**/

				// Must exit
				forceExit();
			}

			// Increment re-try counter
			retryAttempts++;

			// Configure libcurl to perform a fresh connection on API retry
			setFreshConnectOption();

			// Has maxRetryCount been reached?
			if (retryAttempts > maxRetryCount) {
				addLogEntry("ERROR: Unable to reconnect to the Microsoft OneDrive service after " ~ to!string(retryAttempts) ~ " attempts lasting approximately 365 days");
				throw new OneDriveException(408, "Request Timeout - HTTP 408 or Internet down?", response);
			} else {
				// Was 'thisBackOffInterval' set by a 429 event ?
				if (thisBackOffInterval == 0) {
					// Calculate and apply exponential backoff upto a maximum of 120 seconds before the API call is re-tried
					thisBackOffInterval = calculateBackoff(retryAttempts, baseBackoffInterval, maxBackoffInterval);
					// If this 'somehow' calculates a negative number, this is not correct .. and this has been seen in testing - unknown cause
					//
					// Retry attempt:           31 - Internal Thread ID: ICO4ELBlGXFwyTzh
					//  This attempt timestamp: 2024-Aug-10 10:32:07
					//  Next retry in approx:   -2147483648 seconds
					//  Next retry approx:      1956-Jul-23 07:17:59
					// Illegal instruction (core dumped)
					//
					// Set to 'maxBackoffInterval' if calculated value is negative
					if (thisBackOffInterval < 0) {
						thisBackOffInterval = maxBackoffInterval;
					}
				}

				// set the current time for this thread
				currentTime = Clock.currTime();
				currentTime.fracSecs = Duration.zero;

				// If verbose logging, detail when we are re-trying the call
				if (verboseLogging) {
					auto timeString = currentTime.toString();
					addLogEntry("Retry attempt:           " ~ to!string(retryAttempts) ~ " - Internal Thread ID: " ~ to!string(curlEngine.internalThreadId), ["verbose"]);
					addLogEntry(" This attempt timestamp: " ~ timeString, ["verbose"]);
					// Detail when the next attempt will be tried
					// Factor in the delay for curl to generate the exception - otherwise the next timestamp appears to be 'out' even though technically correct
					auto nextRetry = currentTime + dur!"seconds"(thisBackOffInterval) + dur!"seconds"(timestampAlign);
					addLogEntry(" Next retry in approx:   " ~ to!string((thisBackOffInterval + timestampAlign)) ~ " seconds");
					addLogEntry(" Next retry approx:      " ~ to!string(nextRetry), ["verbose"]);
				}

				// Thread sleep
				Thread.sleep(dur!"seconds"(thisBackOffInterval));
			}
		}

		// Reset SSL Peer Validation if it was disabled
		if (sslVerifyPeerDisabled) {
			curlEngine.setEnableSSLVerifyPeer();
		}

		// Return the result
		return result;
	}
	
	// A download may promote its temporary file only for a response that can
	// actually carry the requested file content. Redirect responses are handled by
	// std.net.curl and must not contribute bodies to the local download artifact.
	private bool isSuccessfulDownloadResponseCode(int httpResponseCode) {
		return ((httpResponseCode >= 200 && httpResponseCode < 300) || httpResponseCode == 0);
	}

	// Check the HTTP Response code and determine if a OneDriveException should be thrown
	private bool checkHttpResponseCode(int httpResponseCode) {

		bool shouldThrow = false;

		// Redirect Codes
		immutable acceptedRedirectCodes = [301, 302, 304, 307, 308];

		//
		// This condition checks if the HTTP response code falls within the acceptable range for both HTTP 1.1 and HTTP 2.0.
		//
		// For HTTP 1.1:
		// - Any 1xx response (Informational responses, ranging from 100 to 199)
		// - Any 2xx response (Successful responses, ranging from 200 to 299)
		// - A 302 response (Temporary Redirect)
		//
		// For HTTP 2.0:
		// - Any 1xx response (Informational responses, ranging from 100 to 199)
		// - Any 2xx response (Successful responses, ranging from 200 to 299)
		// - A 302 response (Temporary Redirect)
		// - A 0 response (Interpreted as 200 OK based on empirical evidence)
		//
		// If the HTTP response code meets any of these conditions, it is considered acceptable, and no exception will be thrown.
		//

		if ((httpResponseCode >= 100 && httpResponseCode < 300) || canFind(acceptedRedirectCodes, httpResponseCode) || httpResponseCode == 0) {
			shouldThrow = false;
		} else {
			shouldThrow = true;
		}

		// return evaluation
		return shouldThrow;
	}

	// Calculates the delay for exponential backoff
	private int calculateBackoff(int retryAttempts, int baseInterval, int maxInterval) {
		int cappedAttempts = min(retryAttempts, 10); // Prevent exponent overflow
		int backoff = baseInterval * (1 << cappedAttempts);
		return min(backoff, maxInterval);
	}

	// Configure libcurl to perform a fresh connection
	private void setFreshConnectOption() {
		if (debugLogging) {addLogEntry("Configuring libcurl to use a fresh connection for re-try", ["debug"]);}
		curlEngine.http.handle.set(CurlOption.fresh_connect,1);
		// Set libcurl dns_cache_timeout timeout
		// https://curl.se/libcurl/c/CURLOPT_DNS_CACHE_TIMEOUT.html
		// https://dlang.org/library/std/net/curl/http.dns_timeout.html
		curlEngine.http.dnsTimeout = (dur!"seconds"(0));
	}

	// Unset the libcurl fresh connection options and reset libcurl DNS Cache Timeout
	private void unsetFreshConnectOption() {
		if (debugLogging) {addLogEntry("Unsetting libcurl to use a fresh connection as this causes a performance impact if left enabled", ["debug"]);}
		curlEngine.http.handle.set(CurlOption.fresh_connect,0);
		// Reset libcurl dns_cache_timeout timeout
		// https://curl.se/libcurl/c/CURLOPT_DNS_CACHE_TIMEOUT.html
		// https://dlang.org/library/std/net/curl/http.dns_timeout.html
		curlEngine.http.dnsTimeout = (dur!"seconds"(appConfig.getValueLong("dns_timeout")));
	}

	// Generate a HTTP 'reason' based on the HTTP 'code'
	private string getMicrosoftGraphStatusMessage(ushort code) {
		string message;
		switch (code) {
			case 200:
				message = "OK";
				break;
			case 201:
				message = "Created";
				break;
			case 202:
				message = "Accepted";
				break;
			case 204:
				message = "No Content";
				break;
			case 301:
				message = "Moved Permanently";
				break;
			case 302:
				message = "Found";
				break;
			case 304:
				message = "Not Modified";
				break;
			case 307:
				message = "Temporary Redirect";
				break;
			case 308:
				message = "Permanent Redirect";
				break;
			case 400:
				message = "Bad Request";
				break;
			case 401:
				message = "Unauthorized";
				break;
			case 402:
				message = "Payment Required";
				break;
			case 403:
				message = "Forbidden";
				break;
			case 404:
				message = "Not Found";
				break;
			case 405:
				message = "Method Not Allowed";
				break;
			case 406:
				message = "Not Acceptable";
				break;
			case 408:
				message = "Request Timeout";
				break;
			case 409:
				message = "Conflict";
				break;
			case 410:
				message = "Gone";
				break;
			case 411:
				message = "Length Required";
				break;
			case 412:
				message = "Precondition Failed";
				break;
			case 413:
				message = "Request Entity Too Large";
				break;
			case 415:
				message = "Unsupported Media Type";
				break;
			case 416:
				message = "Requested Range Not Satisfiable";
				break;
			case 422:
				message = "Unprocessable Entity";
				break;
			case 423:
				message = "Locked";
				break;
			case 429:
				message = "Too Many Requests";
				break;
			case 500:
				message = "Internal Server Error";
				break;
			case 501:
				message = "Not Implemented";
				break;
			case 502:
				message = "Bad Gateway";
				break;
			case 503:
				message = "Service Unavailable";
				break;
			case 504:
				message = "Gateway Timeout";
				break;
			case 507:
				message = "Insufficient Storage";
				break;
			case 509:
				message = "Bandwidth Limit Exceeded";
				break;
			default:
				message = "Unknown Status Code";
				break;
		}
		return message;
	}
}
