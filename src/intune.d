// What is this module called?
module intune;

// What does this module require to function?
import core.stdc.string : strcmp;
import core.thread : Thread;
import core.time : dur;
import std.string : fromStringz, toStringz;
import std.conv : to;
import std.json : JSONValue, parseJSON, JSONType;
import std.uuid : randomUUID;
import std.range : empty;
import std.format : format;

// What 'onedrive' modules do we import?
import log;
import util : hasAccessTokenData, hasExpiresOn;

extern(C):
alias dbus_bool_t = uint;

struct DBusError {
	const(char)* name;
	const(char)* message;
	uint dummy; // Native unsigned int bitfield storage
	void* padding1;
}

struct DBusConnection;
struct DBusMessage;
// Match the public libdbus iterator layout; its fields are private to libdbus.
struct DBusMessageIter {
	void* dummy1;
	void* dummy2;
	uint dummy3;
	int dummy4;
	int dummy5;
	int dummy6;
	int dummy7;
	int dummy8;
	int dummy9;
	int dummy10;
	int dummy11;
	int pad1;
	void* pad2;
	void* pad3;
}

enum DBusBusType {
	DBUS_BUS_SESSION = 0,
}

void dbus_error_init(DBusError* error);
void dbus_error_free(DBusError* error);
dbus_bool_t dbus_error_is_set(const(DBusError)* error);
DBusConnection* dbus_bus_get(DBusBusType type, DBusError* error);
dbus_bool_t dbus_bus_name_has_owner(DBusConnection* conn, const char* name, DBusError* error);
dbus_bool_t dbus_bus_start_service_by_name(DBusConnection* conn, const char* name, uint flags, uint* result, DBusError* error);
DBusMessage* dbus_message_new_method_call(const char* dest, const char* path, const char* iface, const char* method);
dbus_bool_t dbus_connection_send(DBusConnection* conn, DBusMessage* msg, uint* client_serial);
void dbus_connection_flush(DBusConnection* conn);
void dbus_connection_unref(DBusConnection* conn);
DBusMessage* dbus_connection_send_with_reply_and_block(DBusConnection* conn, DBusMessage* msg, int timeout_ms, DBusError* error);
void dbus_message_unref(DBusMessage* msg);
void dbus_message_iter_init_append(DBusMessage* msg, DBusMessageIter* iter);
dbus_bool_t dbus_message_iter_append_basic(DBusMessageIter* iter, int type, const void* value);
dbus_bool_t dbus_message_iter_init(DBusMessage* msg, DBusMessageIter* iter);
int dbus_message_iter_get_arg_type(DBusMessageIter* iter);
void dbus_message_iter_get_basic(DBusMessageIter* iter, void* value);

enum DBUS_TYPE_STRING = 115;

enum BROKER_BUS_NAME = "com.microsoft.identity.broker1";
enum BROKER_OBJECT_PATH = "/com/microsoft/identity/broker1";
enum BROKER_INTERFACE = "com.microsoft.identity.Broker1";
enum BROKER_PROTOCOL_VERSION = "0.0";
enum DEFAULT_REDIRECT_URI = "https://login.microsoftonline.com/common/oauth2/nativeclient";
enum DEFAULT_AUTHORITY = "https://login.microsoftonline.com/common";

// Based on observed broker 3.x behaviour and Linux reference clients
enum AUTHORIZATION_TYPE_CACHED_REFRESH_TOKEN = 1;

struct BrokerCallResult {
	bool callSucceeded;
	bool responseIsJson;
	string rawResponse;
	JSONValue parsedJson;
}

struct AuthResult {
	JSONValue brokerTokenResponse;
}

bool check_intune_broker_available() {
	version (linux) {
		DBusError err;
		dbus_error_init(&err);
		scope(exit) dbus_error_free(&err);

		DBusConnection* conn = dbus_bus_get(DBusBusType.DBUS_BUS_SESSION, &err);
		scope(exit) {
			if (conn !is null) dbus_connection_unref(conn);
		}
		if (dbus_error_is_set(&err)) {
			return false;
		}

		if (conn is null) {
			return false;
		}

		dbus_bool_t hasOwner = dbus_bus_name_has_owner(conn, BROKER_BUS_NAME, &err);
		if (dbus_error_is_set(&err)) {
			return false;
		}

		return hasOwner != 0;
	} else {
		return false;
	}
}

// Request activation of a broker that is registered with D-Bus but has no owner yet.
// The user session bus activates the broker without involving an external command.
bool activate_intune_broker() {
	version (linux) {
		DBusError err;
		dbus_error_init(&err);
		scope(exit) dbus_error_free(&err);

		DBusConnection* conn = dbus_bus_get(DBusBusType.DBUS_BUS_SESSION, &err);
		scope(exit) {
			if (conn !is null) dbus_connection_unref(conn);
		}
		if (dbus_error_is_set(&err)) {
			return false;
		}
		if (conn is null) {
			return false;
		}

		uint result = 0;
		dbus_bool_t success = dbus_bus_start_service_by_name(conn, BROKER_BUS_NAME, 0, &result, &err);
		if (dbus_error_is_set(&err)) {
			if (debugLogging) {
				addLogEntry("Unable to activate identity broker via D-Bus: " ~ fromStringz(err.message).idup, ["debug"]);
			}
			return false;
		}

		// DBUS_START_REPLY_SUCCESS=1; DBUS_START_REPLY_ALREADY_RUNNING=2.
		return success != 0 && (result == 1 || result == 2);
	} else {
		return false;
	}
}

bool wait_for_broker(int timeoutSeconds = 10) {
	if (check_intune_broker_available()) {
		return true;
	}

	// A D-Bus-activatable broker need not own its name until requested.
	// Do this once; the existing retry loop handles delayed ownership.
	activate_intune_broker();

	int waited = 0;
	while (waited < timeoutSeconds) {
		if (check_intune_broker_available()) {
			return true;
		}

		Thread.sleep(dur!"seconds"(1));
		waited++;
	}

	return false;
}

string build_generic_client_request(string clientId) {
	return format(`{
  "clientId": "%s"
}`, clientId);
}

string extract_username_from_account_json(string accountJson) {
	if (accountJson.empty) {
		return "";
	}

	try {
		JSONValue parsed = parseJSON(accountJson);
		if (parsed.type != JSONType.object) {
			return "";
		}

		auto obj = parsed.object;

		if ("username" in obj && obj["username"].type == JSONType.string) {
			return obj["username"].str;
		}

		if ("userName" in obj && obj["userName"].type == JSONType.string) {
			return obj["userName"].str;
		}

		if ("upn" in obj && obj["upn"].type == JSONType.string) {
			return obj["upn"].str;
		}
	} catch (Exception) {
		// Ignore malformed or unexpected account JSON
	}

	return "";
}

// Keep the existing read-write Graph request byte-for-byte unchanged by default.
private string brokerRequestedScopesJson(string[] requestedScopes) {
	return requestedScopes.length == 0 ? `[
	  "Files.ReadWrite",
	  "Files.ReadWrite.All",
	  "Sites.ReadWrite.All"
	]` : JSONValue(requestedScopes).toString();
}

string build_interactive_auth_request(string clientId, string redirectURI, string authority, string[] requestedScopes = null) {
	return format(`{
  "authParameters": {
	"clientId": "%s",
	"redirectUri": "%s",
	"authority": "%s",
	"requestedScopes": %s
  }
}`, clientId, redirectURI, authority, brokerRequestedScopesJson(requestedScopes));
}

string build_silent_auth_request(string accountJson, string clientId, string redirectURI, string authority, string[] requestedScopes = null) {
	string username = extract_username_from_account_json(accountJson);

	string scopesJson = brokerRequestedScopesJson(requestedScopes);

	string requestJson = format(`{
  "authParameters": {
	"clientId": "%s",
	"redirectUri": "%s",
	"authority": "%s",
	"authorizationType": %s,
	"requestedScopes": %s,
	"additionalQueryParametersForAuthorization": {},
	"uxContextHandle": -1`,
		clientId,
		redirectURI,
		authority,
		AUTHORIZATION_TYPE_CACHED_REFRESH_TOKEN,
		scopesJson
	);

	if (!accountJson.empty) {
		requestJson ~= `,
	"account": ` ~ accountJson;
	}

	if (!username.empty) {
		requestJson ~= format(`,
	"username": "%s"`, username);
	}

	requestJson ~= `
  }
}`;

	return requestJson;
}

bool try_parse_json_response(string jsonResponse, out JSONValue parsedJson) {
	try {
		parsedJson = parseJSON(jsonResponse);
		return true;
	} catch (Exception) {
		return false;
	}
}

bool broker_token_response_has_error(JSONValue brokerTokenResponse) {
	if (brokerTokenResponse.type != JSONType.object) {
		return true;
	}

	auto obj = brokerTokenResponse.object;
	return ("error" in obj) !is null;
}

// Validate that the broker token response contains the elements required by the wider auth flow.
// Validate the token and expiry fields consumed by the existing authentication flow.
bool broker_token_response_has_required_auth_elements(JSONValue brokerTokenResponse) {
	if (brokerTokenResponse.type != JSONType.object) {
		return false;
	}

	auto obj = brokerTokenResponse.object;

	bool hasAccessToken = hasAccessTokenData(brokerTokenResponse);
	bool hasExpiry = hasExpiresOn(brokerTokenResponse);

	bool hasEmbeddedAccount =
		(("account" in obj) !is null) && obj["account"].type == JSONType.object;

	bool hasAlternateAccountContext =
		((("clientInfo" in obj) !is null) && obj["clientInfo"].type == JSONType.string && !obj["clientInfo"].str.empty) ||
		((("accountId" in obj) !is null) && obj["accountId"].type == JSONType.string);

	return hasAccessToken && hasExpiry && (hasEmbeddedAccount || hasAlternateAccountContext);
}

BrokerCallResult call_broker_method(string methodName, string requestJson, int timeoutMs = 10000) {
	BrokerCallResult result;

	version (linux) {
		DBusError err;
		dbus_error_init(&err);
		scope(exit) dbus_error_free(&err);

		DBusConnection* conn = dbus_bus_get(DBusBusType.DBUS_BUS_SESSION, &err);
		scope(exit) {
			if (conn !is null) dbus_connection_unref(conn);
		}
		if (dbus_error_is_set(&err) || conn is null) {
			if (dbus_error_is_set(&err)) {
				addLogEntry("Failed to connect to D-Bus session bus for identity broker method: " ~ methodName);
			}
			return result;
		}

		DBusMessage* msg = dbus_message_new_method_call(
			BROKER_BUS_NAME,
			BROKER_OBJECT_PATH,
			BROKER_INTERFACE,
			toStringz(methodName)
		);
		if (msg is null) {
			addLogEntry("Failed to create D-Bus method call for identity broker method: " ~ methodName);
			return result;
		}

		scope(exit) dbus_message_unref(msg);

		string correlationId = randomUUID().toString();

		if (debugLogging) {
			addLogEntry(methodName ~ " request JSON length: " ~ to!string(requestJson.length), ["debug"]);
		}

		DBusMessageIter args;
		dbus_message_iter_init_append(msg, &args);

		const(char)* protocol = toStringz(BROKER_PROTOCOL_VERSION);
		const(char)* corrId = toStringz(correlationId);
		const(char)* reqJson = toStringz(requestJson);

		if (!dbus_message_iter_append_basic(&args, DBUS_TYPE_STRING, &protocol) ||
			!dbus_message_iter_append_basic(&args, DBUS_TYPE_STRING, &corrId) ||
			!dbus_message_iter_append_basic(&args, DBUS_TYPE_STRING, &reqJson)) {
			addLogEntry("Failed to append D-Bus arguments for identity broker method: " ~ methodName);
			return result;
		}

		DBusMessage* reply = dbus_connection_send_with_reply_and_block(conn, msg, timeoutMs, &err);
		scope(exit) {
			if (reply !is null) dbus_message_unref(reply);
		}

		if (dbus_error_is_set(&err) || reply is null) {
			addLogEntry("Broker method call failed: " ~ methodName ~
				(err.name !is null ? " (" ~ fromStringz(err.name).idup ~ ")" : ""));
			return result;
		}

		DBusMessageIter iter;
		if (!dbus_message_iter_init(reply, &iter)) {
			addLogEntry("Failed to initialise D-Bus reply iterator for identity broker method: " ~ methodName);
			return result;
		}

		if (dbus_message_iter_get_arg_type(&iter) != DBUS_TYPE_STRING) {
			addLogEntry("Unexpected D-Bus reply argument type for identity broker method: " ~ methodName);
			return result;
		}

		const(char)* responseStr = null;
		dbus_message_iter_get_basic(&iter, &responseStr);

		// Copy the returned string before unreferencing the reply message
		string jsonResponse;
		if (responseStr !is null) {
			jsonResponse = fromStringz(responseStr).idup;
		} else {
			jsonResponse = "";
		}

		result.callSucceeded = true;
		result.rawResponse = jsonResponse;

		if (debugLogging) {
			addLogEntry(methodName ~ " raw response length: " ~ to!string(jsonResponse.length), ["debug"]);
		}

		JSONValue parsed;
		if (try_parse_json_response(jsonResponse, parsed)) {
			result.responseIsJson = true;
			result.parsedJson = parsed;
			// BrokerCallResult now retains the parsed response.
			parsed = null;
		}
	}

	return result;
}

string get_linux_broker_version(string clientId) {
	BrokerCallResult result = call_broker_method("getLinuxBrokerVersion", build_generic_client_request(clientId), 10000);

	if (!result.callSucceeded || !result.responseIsJson) {
		return "";
	}

	if (result.parsedJson.type != JSONType.object) {
		return "";
	}

	auto obj = result.parsedJson.object;
	if ("linuxBrokerVersion" in obj && obj["linuxBrokerVersion"].type == JSONType.string) {
		return obj["linuxBrokerVersion"].str;
	}

	return "";
}

string get_first_broker_account_json(string clientId) {
	BrokerCallResult result = call_broker_method("getAccounts", build_generic_client_request(clientId), 10000);

	if (!result.callSucceeded) {
		return "";
	}

	if (!result.responseIsJson) {
		addLogEntry("Broker getAccounts response was not valid JSON");
		return "";
	}

	if (result.parsedJson.type != JSONType.object) {
		return "";
	}

	auto obj = result.parsedJson.object;
	if ("error" in obj) {
		if (debugLogging) {
			addLogEntry("Broker getAccounts returned an error payload", ["debug"]);
		}
		return "";
	}

	if (!("accounts" in obj)) {
		return "";
	}

	if (obj["accounts"].type != JSONType.array) {
		return "";
	}

	auto accountsArray = obj["accounts"].array;
	if (accountsArray.length == 0 || accountsArray[0].type != JSONType.object) {
		return "";
	}

	return to!string(accountsArray[0]);
}


// Perform silent authentication via D-Bus using the Microsoft Identity Broker
AuthResult acquire_token_silently(string accountJson, string clientId, string redirectURI = DEFAULT_REDIRECT_URI, string authority = DEFAULT_AUTHORITY, string[] requestedScopes = null) {
	AuthResult result;

	version (linux) {
		BrokerCallResult brokerResult = call_broker_method(
			"acquireTokenSilently",
			build_silent_auth_request(accountJson, clientId, redirectURI, authority, requestedScopes),
			10000
		);

		if (!brokerResult.callSucceeded) {
			return result;
		}

		if (!brokerResult.responseIsJson) {
			addLogEntry("Failed to parse silent broker JSON response");
			return result;
		}

		if (brokerResult.parsedJson.type != JSONType.object) {
			return result;
		}

		auto obj = brokerResult.parsedJson.object;
		if (!("brokerTokenResponse" in obj)) {
			return result;
		}

		result.brokerTokenResponse = obj["brokerTokenResponse"];
	}

	return result;
}

// Initiate interactive authentication via D-Bus using the Microsoft Identity Broker
AuthResult acquire_token_interactive(string clientId, string redirectURI = DEFAULT_REDIRECT_URI, string authority = DEFAULT_AUTHORITY, string[] requestedScopes = null) {
	AuthResult result;

	version (linux) {
		if (!wait_for_broker(10)) {
			addLogEntry("Timed out waiting for identity broker to appear on D-Bus");
			return result;
		}

		string brokerVersion = get_linux_broker_version(clientId);
		if (!brokerVersion.empty && debugLogging) {
			addLogEntry("Detected identity broker version: " ~ brokerVersion, ["debug"]);
		}

		// First attempt to query broker-known accounts and use silent auth.
		string brokerAccountJson = get_first_broker_account_json(clientId);
		if (!brokerAccountJson.empty) {
			if (debugLogging) {
				addLogEntry("Broker returned at least one cached account; attempting silent auth first", ["debug"]);
			}

			AuthResult silentResult = acquire_token_silently(brokerAccountJson, clientId, redirectURI, authority, requestedScopes);

			if (silentResult.brokerTokenResponse.type != JSONType.null_) {
				if (broker_token_response_has_error(silentResult.brokerTokenResponse)) {
					addLogEntry("Silent SSO authentication failed; broker returned an error payload. Falling back to interactive SSO authentication");
				} else if (broker_token_response_has_required_auth_elements(silentResult.brokerTokenResponse)) {
					if (debugLogging) {
						addLogEntry("Silent SSO authentication succeeded with a usable broker token response", ["debug"]);
					}
					return silentResult;
				} else {
					addLogEntry("Silent SSO authentication returned an incomplete broker token response. Falling back to interactive authentication");
				}
			} else {
				if (debugLogging) {
					addLogEntry("Silent SSO authentication returned no broker token response. Falling back to interactive authentication", ["debug"]);
				}
			}
		} else {
			if (debugLogging) {
				addLogEntry("Broker did not return any cached account. Falling back to interactive authentication", ["debug"]);
			}
		}

		BrokerCallResult brokerResult = call_broker_method(
			"acquireTokenInteractively",
			build_interactive_auth_request(clientId, redirectURI, authority, requestedScopes),
			60000
		);

		if (!brokerResult.callSucceeded) {
			addLogEntry("Interactive call failed");
			return result;
		}

		if (!brokerResult.responseIsJson) {
			addLogEntry("Failed to parse interactive broker JSON response");
			return result;
		}

		if (brokerResult.parsedJson.type != JSONType.object) {
			addLogEntry("Interactive broker response was not a JSON object");
			return result;
		}

		auto obj = brokerResult.parsedJson.object;
		if ("brokerTokenResponse" in obj) {
			result.brokerTokenResponse = obj["brokerTokenResponse"];
		}
	}

	return result;
}
