// Native GIO presentation of Files On-Demand residency (Linux only).
module emblems;

import core.memory : GC;

// The main client must not be suspended by an automatic collection while
// waiting for a FUSE callback served by its own namespace thread. Only
// suppress automatic GC around the mount access, not the emblem pass.
// Explicit monitor-cycle collection runs normally after the pass.
auto withOnDemandMountAccess(F)(scope F operation) {
	GC.disable();
	scope(exit) GC.enable();
	static if (is(typeof(operation()) == void)) {
		operation();
	} else {
		return operation();
	}
}

version (linux) {
	import core.stdc.errno : errno, ENODATA;
	import core.sys.posix.dlfcn : dlopen, dlsym, RTLD_NOW;
	import core.sys.posix.sys.stat : lstat, stat_t, S_ISREG, S_ISDIR;
	import core.sys.posix.sys.types : dev_t, ssize_t;
	import std.conv : to;
	import std.file : dirEntries, SpanMode;
	import std.process : environment;
	import std.string : fromStringz, toStringz;
	import log : addLogEntry, debugLogging;

	private extern(C) ssize_t lgetxattr(const(char)* path, const(char)* name, void* value, size_t size);

	private enum residencyAttribute = "user.onedrive.hydrationState";
	private enum emblemAttribute = "metadata::emblems";
	private enum hydratedEmblem = "emblem-onedrive-hydrated";
	private enum cloudOnlyEmblem = "emblem-onedrive-cloud-only";
	// Stable public GIO enum values, not private GVFS D-Bus interfaces.
	private enum int noFollowSymlinks = 1; // G_FILE_QUERY_INFO_NOFOLLOW_SYMLINKS
	private enum int attributeInvalid = 0; // G_FILE_ATTRIBUTE_TYPE_INVALID (unset)
	private enum int attributeStringv = 9; // G_FILE_ATTRIBUTE_TYPE_STRINGV

	private string[] desiredEmblems(string[] current, string desired) {
		string[] result;
		foreach (name; current) {
			if (name != hydratedEmblem && name != cloudOnlyEmblem) {
				result ~= name;
			}
		}
		if (desired.length != 0) {
			result ~= desired;
		}
		return result;
	}

	// Only invoked by the main monitor thread after synchronisation, never by
	// a FUSE callback or while holding the item database lock. GIO is optional
	// at runtime; the core application does not link to desktop libraries.
	final class ResidencyEmblems {
	private:
		void* gioLibrary;
		bool loadAttempted;
		extern(C) void* function(const(char)*) fileNewForPath;
		extern(C) void* function(void*, const(char)*, int, void*, void**) fileQueryInfo;
		extern(C) char** function(void*, const(char)*) infoGetStringv;
		extern(C) int function(void*, const(char)*, int, void*, int, void*, void**) fileSetAttribute;
		extern(C) void function(void*) objectUnref;
		extern(C) void function(void*) errorFree;
		bool available;

		bool initialise() {
			if (loadAttempted) return available;
			// Do not start a desktop session bus on a headless host. The actual
			// metadata service still has to accept the requests below.
			if (environment.get("DBUS_SESSION_BUS_ADDRESS", "").length == 0) {
				if (debugLogging) addLogEntry("OneDrive residency emblems: skipped; no desktop session bus", ["debug"]);
				return false;
			}
			loadAttempted = true;
			gioLibrary = dlopen("libgio-2.0.so.0", RTLD_NOW);
			if (gioLibrary is null) {
				if (debugLogging) addLogEntry("OneDrive residency emblems: skipped; native GIO library unavailable", ["debug"]);
				return false;
			}
			fileNewForPath = cast(typeof(fileNewForPath)) dlsym(gioLibrary, "g_file_new_for_path");
			fileQueryInfo = cast(typeof(fileQueryInfo)) dlsym(gioLibrary, "g_file_query_info");
			infoGetStringv = cast(typeof(infoGetStringv)) dlsym(gioLibrary, "g_file_info_get_attribute_stringv");
			fileSetAttribute = cast(typeof(fileSetAttribute)) dlsym(gioLibrary, "g_file_set_attribute");
			objectUnref = cast(typeof(objectUnref)) dlsym(gioLibrary, "g_object_unref");
			errorFree = cast(typeof(errorFree)) dlsym(gioLibrary, "g_error_free");
			available = fileNewForPath !is null && fileQueryInfo !is null && infoGetStringv !is null &&
				fileSetAttribute !is null && objectUnref !is null && errorFree !is null;
			if (debugLogging) {
				addLogEntry(available ? "OneDrive residency emblems: native GIO API available" :
					"OneDrive residency emblems: skipped; required GIO API symbols unavailable", ["debug"]);
			}
			// Retain the loaded library for process lifetime: GIO can initialise
			// GLib types, worker threads and dynamically loaded GVFS modules.
			return available;
		}

		// Return false for an unavailable/failed desktop metadata operation.
		// The caller ends this pass rather than issuing more failing requests.
		bool apply(string path, string desired, ref size_t writes) {
			auto file = fileNewForPath(toStringz(path));
			if (file is null) return false;
			scope(exit) objectUnref(file);
			void* error = null;
			auto info = fileQueryInfo(file, emblemAttribute, noFollowSymlinks, null, &error);
			if (error !is null) errorFree(error);
			if (info is null) return false;
			scope(exit) objectUnref(info);
			string[] current;
			auto values = infoGetStringv(info, emblemAttribute);
			if (values !is null) {
				for (size_t i = 0; values[i] !is null; ++i) {
					current ~= fromStringz(values[i]).idup;
				}
			}
			auto updated = desiredEmblems(current, desired);
			if (current == updated) return true;
			// Preserve all non-OneDrive emblems. Remove the attribute only when
			// our owned names were its last values. GIO copies the string vector.
			const(char)*[] names;
			foreach (name; updated) names ~= toStringz(name);
			names ~= null;
			error = null;
			int result = fileSetAttribute(file, emblemAttribute,
				updated.length == 0 ? attributeInvalid : attributeStringv,
				updated.length == 0 ? null : cast(void*) names.ptr,
				noFollowSymlinks, null, &error);
			if (error !is null) errorFree(error);
			if (result == 0) return false;
			++writes;
			return true;
		}

	public:
		// Read only the visible namespace and its synthetic residency attribute.
		// This includes virtual entries, without opening or reading their data.
		// Reconcile persistent metadata, including manually assigned stale badges,
		// without writing anything if it is already correct.
		void reconcile(string root, dev_t mountDevice, bool delegate() shouldStop) {
			if (shouldStop()) return;
			if (!initialise()) {
				if (debugLogging) addLogEntry("OneDrive residency emblems: reconciliation skipped; desktop metadata API unavailable", ["debug"]);
				return;
			}
			size_t checked, writes, unavailable;
			bool incomplete;
			try {
				string[] directories = [root];
				while (directories.length != 0 && !shouldStop()) {
					string directory = directories[$ - 1];
					directories = directories[0 .. $ - 1];
					stat_t directoryStat;
					if (withOnDemandMountAccess(() => lstat(toStringz(directory), &directoryStat)) != 0 ||
						directoryStat.st_dev != mountDevice || !S_ISDIR(directoryStat.st_mode)) {
						incomplete = true;
						continue;
					}
					// dirEntries is lazy; both opening and advancing it may enter FUSE.
					auto entries = withOnDemandMountAccess(() => dirEntries(directory, SpanMode.shallow, false));
					for (; !withOnDemandMountAccess(() => entries.empty); withOnDemandMountAccess(() { entries.popFront(); })) {
						auto entry = withOnDemandMountAccess(() => entries.front);
						if (shouldStop()) break;
						stat_t info;
						if (withOnDemandMountAccess(() => lstat(toStringz(entry.name), &info)) != 0 || info.st_dev != mountDevice) continue;
						if (S_ISDIR(info.st_mode)) {
							directories ~= entry.name;
							continue;
						}
						if (!S_ISREG(info.st_mode)) continue;
						char[32] state;
						int savedErrno;
						auto count = withOnDemandMountAccess(() {
							auto result = lgetxattr(toStringz(entry.name), residencyAttribute, state.ptr, state.length);
							savedErrno = errno;
							return result;
						});
						string desired;
						if (count >= 0 && count <= cast(ssize_t) state.length) {
							auto value = state[0 .. cast(size_t) count];
							if (value == "hydrated") desired = hydratedEmblem;
							else if (value == "cloudOnly") desired = cloudOnlyEmblem;
							else { ++unavailable; continue; }
						} else if (count >= 0 || savedErrno != ENODATA) {
							// EAGAIN/EIO and other failures are not an unknown residency.
							++unavailable;
							continue;
						}
						// ENODATA is an authoritative no-badge result in the current FUSE
						// implementation; only our names may be removed in that case.
						++checked;
						if (!withOnDemandMountAccess(() => apply(entry.name, desired, writes))) {
							incomplete = true;
							addLogEntry("WARNING: OneDrive residency emblems: GIO metadata unavailable; will retry on a subsequent monitor cycle.");
							break;
						}
					}
					if (incomplete) break;
				}
			} catch (Exception e) {
				incomplete = true;
				addLogEntry("WARNING: OneDrive residency emblem reconciliation incomplete: " ~ e.msg);
			}
			if (debugLogging) {
				addLogEntry("OneDrive residency emblems: checked=" ~ to!string(checked) ~
					", updated=" ~ to!string(writes) ~ ", unavailable=" ~ to!string(unavailable) ~
					", incomplete=" ~ to!string(incomplete || shouldStop()), ["debug"]);
			}
		}
	}

	unittest {
		assert(desiredEmblems([hydratedEmblem, "emblem-favorite"], cloudOnlyEmblem) ==
			["emblem-favorite", cloudOnlyEmblem]);
		assert(desiredEmblems(["emblem-favorite", hydratedEmblem], hydratedEmblem) ==
			["emblem-favorite", hydratedEmblem]);
		assert(desiredEmblems([cloudOnlyEmblem, "emblem-favorite", hydratedEmblem], null) ==
			["emblem-favorite"]);
		assert(desiredEmblems([hydratedEmblem], null).length == 0);
	}
}
