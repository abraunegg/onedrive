// What is this module called?
module log;

// What does this module require to function?
import std.stdio;
import std.file;
import std.datetime;
import std.concurrency;
import std.typecons;
import core.sync.mutex;
import core.sync.condition;
import core.thread;
import std.format;
import std.string;
import std.conv;

// What other modules that we have created do we need to import?
import util;
import curlEngine : redactTransferUrlSecrets;

version(Notifications) {
	import dnotify;
	import std.process : environment;
}

// Shared Application Logging Level Variables
__gshared bool verboseLogging = false;
__gshared bool debugLogging = false;
__gshared bool debugHTTPSResponse = false;
__gshared string microsoftDataCentre;

// Private Shared Module Objects
private __gshared LogBuffer logBuffer;
// Timer for logging
private __gshared MonoTime lastInsertedTime;
// Is logging active
private __gshared bool isRunning;

class LogBuffer {
    
	private	string[3][] buffer;
	private Mutex bufferLock;
	private Condition condReady;
	private Condition condDrained;
	private bool flushInProgress;
	private string logFilePath;
	private bool writeToFile;
	private bool verboseLogging;
	private bool debugLogging;
	private Thread flushThread;
	private bool environmentVariablesAvailable;
	private bool sendGUINotification;
	    
	this(bool verboseLogging, bool debugLogging) {
		// Initialise the mutex
		bufferLock = new Mutex();
		condReady = new Condition(bufferLock);
		condDrained = new Condition(bufferLock);
		flushInProgress = false;
		// Initialise shared items
		isRunning = true;
		// Initialise other items
		this.logFilePath = "";
		this.writeToFile = false;
		this.verboseLogging = verboseLogging;
		this.debugLogging = debugLogging;
		this.environmentVariablesAvailable = false;
		this.sendGUINotification = false;
		this.flushThread = new Thread(&flushBuffer);
		this.flushThread.isDaemon(true);
		this.flushThread.start();
	}
	
	// Terminate Logging
	void terminateLogging() {
		// lock
		bufferLock.lock();
		try {
			if (!isRunning) {
				return; // Prevent multiple shutdowns
			}
			// flag that we are no longer running due to shutting down
			isRunning = false;
			condReady.notifyAll(); // Wake up all waiting threads
			condDrained.notifyAll(); // Wake any caller waiting for buffered output to drain
		} finally {
			bufferLock.unlock();
		}

		// Wait for the flush thread to finish outside of the lock to avoid deadlocks
		if ((flushThread !is null) && flushThread.isRunning()) {
			flushThread.join(true);
		}

		// Final flush of stdout only
		stdout.flush();

		// Release references only
		condReady = null;
		condDrained = null;
		flushThread = null;
	}
		
	// Flush the logging buffer
	private void flushBuffer() {
		while (true) {
			bool keepRunning = flush();

			// flush() has now returned, so its local message batch and formatting
			// variables are no longer on the active logger stack. Only now advertise
			// that the flush is complete to callers waiting at the pre-GC barrier.
			bufferLock.lock();
			try {
				flushInProgress = false;
				if (buffer.empty) {
					condDrained.notifyAll();
				}
			} finally {
				bufferLock.unlock();
			}

			if (!keepRunning) {
				break;
			}
		}
		stdout.flush();
	}

	// Wait until all currently buffered log entries have been fully written.
	// This is used by memory telemetry immediately before garbage collection so
	// telemetry strings are no longer retained by the asynchronous logger when
	// GC.collect() and GC.minimize() run.
	void waitUntilDrained() {
		bufferLock.lock();
		try {
			while (isRunning && (!buffer.empty || flushInProgress)) {
				condDrained.wait();
			}
		} finally {
			bufferLock.unlock();
		}
	}

	void logThisMessage(string message, string[] levels = ["info"]) {
		// Generate the timestamp for this log entry
		auto timeStamp = leftJustify(Clock.currTime().toString(), 28, '0');
		
		bufferLock.lock();
		try {
			// Do not accept new log messages once shutdown has started
			if (!isRunning) {
				return;
			}

			foreach (level; levels) {
				// Normal application output
				if (!debugLogging) {
					if ((level == "info") || ((verboseLogging) && (level == "verbose")) || (level == "logFileOnly") || (level == "consoleOnly") || (level == "consoleOnlyNoNewLine")) {
						// Add this message to the buffer, with this format
						buffer ~= [timeStamp, level, format("%s", message)];
					}
				} else {
					// Debug Logging (--verbose --verbose | -v -v | -vv) output
					// Add this message, regardless of 'level' to the buffer, with this format
					buffer ~= [timeStamp, level, format("DEBUG: %s", message)];
					// If there are multiple 'levels' configured, ignore this and break as we are doing debug logging
					break;
				}
				
				// Submit the message to the dbus / notification daemon for display within the GUI being used
				// Will not send GUI notifications when running in debug mode
				if ((!debugLogging) && (level == "notify")) {
					if (sendGUINotification) {
						notify(message);
					}
				}
			}
			// Notify thread to wake up
			condReady.notify();
		} finally {
			bufferLock.unlock();
		}
	}
		
	// Send GUI notification if --enable-notifications as been used at compile time
	void notify(string message) {
		// Use dnotify's functionality for GUI notifications, if GUI notification support has been compiled in
		version(Notifications) {
			// Determine the icon name to send with the GUI notification
			// By default this is 'onedrive-notifications', which is installed into the hicolor icon theme by 'make install'
			// Where an installation cannot make that icon name resolvable by the desktop notification service (for example, a sandboxed package),
			// the packager can set 'ONEDRIVE_NOTIFICATION_ICON' to an icon name that the host is able to resolve
			// If 'ONEDRIVE_NOTIFICATION_ICON' is not set, or is set to an empty value, the default icon name is used
			// https://github.com/abraunegg/onedrive/issues/4016
			string notificationIcon = environment.get("ONEDRIVE_NOTIFICATION_ICON", "").strip;
			if (notificationIcon.length == 0) {
				notificationIcon = "onedrive-notifications";
			}
			try {
				auto n = new Notification("OneDrive Client for Linux", message, notificationIcon);
				n.show();
			} catch (NotificationError e) {
				addLogEntry("Unable to send notification to the D-Bus message bus daemon, disabling GUI notifications: " ~ e.message);
				sendGUINotification = false;
			}
		}
	}

	// Flush the logging buffer
	private bool flush() {
		string[3][] messages;

		bufferLock.lock();
		try {
			while (buffer.empty && isRunning) { // buffer is empty and logging is still active
				condReady.wait();
			}

			// If shutdown has started and there is nothing left to write, exit the flush thread
			if (buffer.empty && !isRunning) {
				return false;
			}

			// Transfer ownership of this batch to the flush thread and drop the
			// producer's reference to the old backing allocation. This avoids
			// retaining a historical high-water logging buffer indefinitely.
			messages = buffer;
			buffer = null;
			flushInProgress = true;
		} finally {
			bufferLock.unlock();
		}

		try {
			// Are there messages to process?
			if (messages.length > 0) {
				// There are messages to process
				foreach (msg; messages) {
					// timestamp, logLevel, message
					// Always write the log line to the console, if level != logFileOnly
					if (msg[1] != "logFileOnly") {
						// Console output .. what sort of output
						if (msg[1] == "consoleOnlyNoNewLine") {
							// This is used write out a message to the console only, without a new line 
							// This is used in non-verbose mode to indicate something is happening when downloading JSON data from OneDrive or when we need user input from --resync
							write(msg[2]);
						} else {
							// write this to the console with a new line
							writeln(msg[2]);
						}
					}
					
					// Was this just console only output?
					if ((msg[1] != "consoleOnlyNoNewLine") && (msg[1] != "consoleOnly")) {
						// Write to the logfile only if configured to do so - console only items should not be written out
						if (writeToFile) {
							string logFileLine = format("[%s] %s", msg[0], msg[2]);
							std.file.append(logFilePath, logFileLine ~ "\n");
						}
					}
				}
			}
		} finally {
			// Drop this thread's reference to the completed batch before returning.
			// flushBuffer() signals the drained condition only after this function
			// has returned and these local variables are off the active stack.
			messages = [];
		}

		return true;
	}
}

// Function to initialise the logging system
void initialiseLogging(bool verboseLogging = false, bool debugLogging = false) {
    logBuffer = new LogBuffer(verboseLogging, debugLogging);
	lastInsertedTime = MonoTime.currTime();
}

// Shutdown Logging
void shutdownLogging() {
	if (logBuffer !is null) {
		// Terminate logging in a safe manner
		auto lb = logBuffer;
		lb.terminateLogging();
		logBuffer = null;
	}
}

// Function to add a log entry with multiple levels
void addLogEntry(string message = "", string[] levels = ["info"]) {
	// Redact URL credentials before buffering, notification or fallback stderr output.
	message = redactTransferUrlSecrets(message);
	auto lb = logBuffer;
	// we can only add a log line if we are running ...
	if ((lb !is null) && isRunning) {
		lb.logThisMessage(message, levels);
	} else {
		// log that we tried to add a log message but it was dropped
		stderr.writeln("TRACE log.d: addLogEntry dropped message; lb=", cast(void*) lb,
			" isRunning=", isRunning,
			" thread=", Thread.getThis(),
			" msg=", message);
	}
}

// Block until all log entries submitted before this call have been fully written.
// Primarily used by pre-GC memory telemetry so asynchronous logging cannot retain
// the telemetry strings across GC.collect() / GC.minimize().
void flushPendingLogEntries() {
	auto lb = logBuffer;
	if ((lb !is null) && isRunning) {
		lb.waitUntilDrained();
	}
}

// Is logging still active
bool loggingActive() {
	return isRunning;
}

// Is logging still initialised
bool loggingStillInitialised() {
	 return logBuffer !is null;
}

void addProcessingLogHeaderEntry(string message, long verbosityCount) {
	if (verbosityCount == 0) {
		addLogEntry(message, ["logFileOnly"]);					
		// Use the dots to show the application is 'doing something' if verbosityCount == 0
		addLogEntry(message ~ " .", ["consoleOnlyNoNewLine"]);
	} else {
		// Fallback to normal logging if in verbose or above level
		addLogEntry(message);
	}
}

// Add a processing '.' to indicate activity
void addProcessingDotEntry() {
	if (MonoTime.currTime() - lastInsertedTime < dur!"seconds"(1)) {
		// Don't flood the log buffer
		return;
	}
	lastInsertedTime = MonoTime.currTime();
	addLogEntry(".", ["consoleOnlyNoNewLine"]);
}

// Finish processing '.' line output
void completeProcessingDots() {
	addLogEntry(" ", ["consoleOnly"]);
}

// Function to set logFilePath and enable logging to a file
void enableLogFileOutput(string configuredLogFilePath) {
	logBuffer.logFilePath = configuredLogFilePath;
	logBuffer.writeToFile = true;
}

// Flag that the environment variables exists so if logging is compiled in, it can be enabled
void flagEnvironmentVariablesAvailable(bool variablesAvailable) {
	logBuffer.environmentVariablesAvailable = variablesAvailable;
}

// Disable GUI Notifications
void disableGUINotifications(bool userConfigDisableNotifications) {
	logBuffer.sendGUINotification = userConfigDisableNotifications;
}

// Validate that if GUI Notification support has been compiled in using --enable-notifications, the DBUS Server is actually usable
void validateDBUSServerAvailability() {
	version(Notifications) {
		if (logBuffer.environmentVariablesAvailable) {
			auto serverAvailable = dnotify.check_availability();
			if (!serverAvailable) {
				addLogEntry("WARNING: D-Bus message bus daemon is not available; GUI notifications are disabled");
				logBuffer.sendGUINotification = false;
			} else {
				addLogEntry("D-Bus message bus daemon is available; GUI notifications are now enabled");
				if (debugLogging) {addLogEntry("D-Bus message bus daemon server details: " ~ to!string(dnotify.get_server_info()), ["debug"]);}
				logBuffer.sendGUINotification = true;
			}
		} else {
			addLogEntry("WARNING: The required environment variables to enable GUI Notifications are not available; GUI notifications are disabled");
			logBuffer.sendGUINotification = false;
		}
	}
}