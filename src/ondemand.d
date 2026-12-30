module ondemand;

// EXPERIMENTAL on-demand scaffold.
//
// Read-only namespace preview. SQLite supplies cloud-only file metadata;
// existing physical directories and resident files remain passthrough.
// Content retrieval and remote mutations are not exposed through IPC.

import fused.fuse;
import itemdb : ItemDatabase, OnDemandListingCursor, validOnDemandNamespacePath, validOnDemandNamespaceChild;
import log : addLogEntry, debugLogging;
version (linux) {
	import emblems : ResidencyEmblems;
}
import std.json : JSONValue, JSONType, parseJSON;
import core.sys.posix.sys.socket : socketpair, AF_UNIX, SOCK_SEQPACKET, send, shutdown, SHUT_RDWR, MSG_NOSIGNAL;
import core.sys.posix.sys.resource : getrlimit, rlimit, RLIMIT_NOFILE;
import core.sys.posix.poll : poll, pollfd, POLLIN;
import std.format : format;

import core.stdc.errno : errno, EINTR, ECHILD, ENOENT, EACCES, EAGAIN, EIO, EINVAL, EOVERFLOW, ENAMETOOLONG, ENODATA, ERANGE, EROFS;
import core.sys.posix.fcntl : open, O_RDONLY, O_WRONLY, O_CREAT, O_EXCL, fcntl, F_SETFD, FD_CLOEXEC, F_GETFL, F_SETFL, O_NONBLOCK;
import core.sys.posix.signal : kill, signal, SIGINT, SIGTERM, SIGKILL;
import core.sys.posix.sys.stat : stat, lstat, fstat, S_ISDIR, S_ISREG, S_IFREG, mkdir, chmod, stat_t, mode_t;
import core.sys.posix.sys.wait : waitpid, WNOHANG;
import core.sys.posix.unistd : W_OK, X_OK, fork, execv, setpgid, close, pread, pwrite, unlink, rmdir, truncate, chown, readlink, symlink, _exit, getpid, getppid, getuid, getgid;
import core.sys.posix.utime : utime, utimbuf;
import core.sys.posix.sys.types : pid_t, uid_t, gid_t;
import emblems : withOnDemandMountAccess;

import std.conv : to;
import std.file : dirEntries, SpanMode;
import std.path : baseName;
import std.process : execute;
import std.stdio : stderr;
import std.string : toStringz;
import core.thread : Thread;
import core.time : dur;


class OnDemandException : Exception {
    this(string message) { super(message); }
}

// Only raised after the namespace worker has stopped. The remaining
// application resources can then be shut down even if unmount failed.
class OnDemandUnmountException : OnDemandException {
	this(string message) { super(message); }
}

// The minimum supported D runtimes do not expose all Linux socket constants.
// Use POSIX fcntl(O_NONBLOCK) rather than MSG_DONTWAIT. The remaining Linux
// UAPI constants are isolated here and only enabled on explicitly known ABIs.
// No unverified platform is allowed to start an unauthenticated IPC service.
version (linux) {
	version (X86) version = NamespaceLinuxGenericABI;
	version (X86_64) version = NamespaceLinuxGenericABI;
	version (ARM) version = NamespaceLinuxGenericABI;
	version (AArch64) version = NamespaceLinuxGenericABI;
	version (RISCV64) version = NamespaceLinuxGenericABI;
}

version (NamespaceLinuxGenericABI) {
	import core.sys.posix.sys.socket : setsockopt, getsockopt, socklen_t, SOL_SOCKET, SO_TYPE, recvmsg, msghdr, cmsghdr, SCM_RIGHTS, MSG_TRUNC, MSG_CTRUNC, CMSG_ALIGN, CMSG_LEN;
	import core.sys.posix.sys.uio : iovec;
	// Linux UAPI (asm-generic/fcntl.h, asm-generic/socket.h and linux/socket.h).
	import socketBindings = core.sys.posix.sys.socket;
	import fcntlBindings = core.sys.posix.fcntl;
	static if (__traits(compiles, fcntlBindings.O_CLOEXEC)) {
		private enum int NAMESPACE_OPEN_CLOEXEC = fcntlBindings.O_CLOEXEC;
	} else {
		private enum int NAMESPACE_OPEN_CLOEXEC = 0x80000;
	}
	static if (__traits(compiles, socketBindings.SOCK_CLOEXEC)) {
		private enum int NAMESPACE_SOCKET_CLOEXEC = socketBindings.SOCK_CLOEXEC;
	} else {
		private enum int NAMESPACE_SOCKET_CLOEXEC = NAMESPACE_OPEN_CLOEXEC;
	}
	static if (__traits(compiles, socketBindings.SO_PASSCRED)) {
		private enum int NAMESPACE_PASSCRED = socketBindings.SO_PASSCRED;
	} else {
		private enum int NAMESPACE_PASSCRED = 16;
	}
	static if (__traits(compiles, socketBindings.SCM_CREDENTIALS)) {
		private enum int NAMESPACE_CREDENTIALS = socketBindings.SCM_CREDENTIALS;
	} else {
		private enum int NAMESPACE_CREDENTIALS = 2;
	}
	static if (__traits(compiles, socketBindings.MSG_CMSG_CLOEXEC)) {
		private enum int NAMESPACE_CMSG_CLOEXEC = socketBindings.MSG_CMSG_CLOEXEC;
	} else {
		private enum int NAMESPACE_CMSG_CLOEXEC = 0x40000000;
	}
	private enum bool NAMESPACE_SECURITY_SUPPORTED = true;

	// Linux struct ucred; use the platform's actual POSIX identity types.
	private struct NamespaceCredentials {
		pid_t pid;
		uid_t uid;
		gid_t gid;
	}
} else {
	private enum int NAMESPACE_OPEN_CLOEXEC = 0;
	private enum int NAMESPACE_SOCKET_CLOEXEC = 0;
	private enum bool NAMESPACE_SECURITY_SUPPORTED = false;
}

private enum size_t NAMESPACE_MAX_PACKET = 16384;
private enum int NAMESPACE_TIMEOUT_MS = 250;

private bool protectNamespaceEndpoint(int fd) {
	version (NamespaceLinuxGenericABI) {
		int socketType;
		socklen_t socketTypeLength = cast(socklen_t) socketType.sizeof;
		int enabled = 1;
		int flags = fcntl(fd, F_GETFL);
		return flags >= 0 && fcntl(fd, F_SETFL, flags | O_NONBLOCK) == 0 &&
			fcntl(fd, F_SETFD, FD_CLOEXEC) == 0 &&
			getsockopt(fd, SOL_SOCKET, SO_TYPE, &socketType, &socketTypeLength) == 0 &&
			socketTypeLength == socketType.sizeof && socketType == SOCK_SEQPACKET &&
			setsockopt(fd, SOL_SOCKET, NAMESPACE_PASSCRED, &enabled, cast(socklen_t) enabled.sizeof) == 0;
	} else {
		return false;
	}
}

// Receive one complete packet. The kernel, not the request payload, supplies
// the sender's PID/UID/GID. Reject all ancillary capabilities; close every
// descriptor that the kernel delivered, including on a truncated message.
private long receiveNamespacePacket(int fd, char[] packet, pid_t expectedPid, uid_t expectedUid, gid_t expectedGid) {
	version (NamespaceLinuxGenericABI) {
		iovec vector;
		vector.iov_base = packet.ptr;
		vector.iov_len = packet.length;
		size_t[32] control; // Native cmsghdr alignment, bounded ancillary storage.
		msghdr message;
		message.msg_iov = &vector;
		message.msg_iovlen = 1;
		message.msg_control = control.ptr;
		message.msg_controllen = control.sizeof;
		typeof(recvmsg(fd, &message, NAMESPACE_CMSG_CLOEXEC)) received;
		do { received = recvmsg(fd, &message, NAMESPACE_CMSG_CLOEXEC); } while (received < 0 && errno == EINTR);
		if (received < 0) {
			return -1;
		}
		bool valid = (message.msg_flags & (MSG_TRUNC | MSG_CTRUNC)) == 0;
		bool credentialsSeen = false;
		auto bytes = cast(ubyte*) control.ptr;
		size_t controlLength = message.msg_controllen;
		if (controlLength > control.sizeof) {
			return -1;
		}
		for (size_t offset = 0; offset + cmsghdr.sizeof <= controlLength;) {
			auto header = cast(cmsghdr*) (bytes + offset);
			size_t headerLength = CMSG_LEN(0);
			size_t length = header.cmsg_len;
			if (length < headerLength || length > controlLength - offset) {
				valid = false;
				break;
			}
			auto data = bytes + offset + headerLength;
			size_t dataLength = length - headerLength;
			if (header.cmsg_level == SOL_SOCKET && header.cmsg_type == SCM_RIGHTS) {
				// MSG_CMSG_CLOEXEC protects received descriptors even if another
				// thread execs before this worker can close them.
				foreach (i; 0 .. dataLength / int.sizeof) {
					close((cast(int*) data)[i]);
				}
				valid = false;
			} else if (header.cmsg_level == SOL_SOCKET && header.cmsg_type == NAMESPACE_CREDENTIALS && !credentialsSeen && dataLength == NamespaceCredentials.sizeof) {
				auto credentials = cast(NamespaceCredentials*) data;
				credentialsSeen = true;
				if (credentials.pid != expectedPid || credentials.uid != expectedUid || credentials.gid != expectedGid) {
					valid = false;
				}
			} else {
				valid = false;
			}
			offset += CMSG_ALIGN(length);
		}
		if (!valid || !credentialsSeen || received == 0 || received > packet.length) {
			return -1;
		}
		return cast(long) received;
	} else {
		return -1;
	}
}

// Each authenticated packet carries one outstanding, strictly sequenced
// request. Continuations use only server-side state for that directory.
private enum NamespaceOperation { lookup, listStart, listNext }

private string namespaceRequestPrefix(ulong sequence, NamespaceOperation operation = NamespaceOperation.lookup) {
	string command;
	final switch (operation) {
		case NamespaceOperation.lookup: command = "LOOKUP "; break;
		case NamespaceOperation.listStart: command = "LIST_CHILDREN "; break;
		case NamespaceOperation.listNext: command = "LIST_NEXT "; break;
	}
	return "FOD1 " ~ command ~ to!string(sequence) ~ "\n";
}

private string namespaceReplyPrefix(ulong sequence) {
	return "FOD1 " ~ to!string(sequence) ~ "\n";
}

private final class OnDemandNamespaceClient {
private:
	int fd;
	pid_t parentPid;
	uid_t expectedUid;
	gid_t expectedGid;
	ulong sequence = 1;
	bool pending;
	NamespaceOperation pendingOperation;
	string pendingPath;

public:
	this(int fd, pid_t parentPid) {
		this.fd = fd;
		this.parentPid = parentPid;
		expectedUid = getuid();
		expectedGid = getgid();
	}

	void closeChannel() {
		if (fd >= 0) {
			close(fd);
			fd = -1;
		}
	}

	// A timeout is not a protocol violation. Retain the outstanding sequence;
	// the next request must authenticate and drain its reply before sending
	// another packet. This bounds callback latency without disabling the mount
	// during normal GC suspension or transient database contention.
	private JSONValue receiveReply(out bool received) {
		received = false;
		pollfd pfd;
		pfd.fd = fd;
		pfd.events = POLLIN;
		int ready = poll(&pfd, 1, NAMESPACE_TIMEOUT_MS);
		if (ready == 0 || (ready < 0 && errno == EINTR)) {
			fuseDiagnostic(2, "namespace reply pending; returning EAGAIN");
			return parseJSON(`{"status":"busy"}`);
		}
		if (ready != 1 || !(pfd.revents & POLLIN)) throw new OnDemandException("namespace reply unavailable");
		char[NAMESPACE_MAX_PACKET + 1] reply;
		auto count = receiveNamespacePacket(fd, reply[], parentPid, expectedUid, expectedGid);
		if (count <= 0 || count > NAMESPACE_MAX_PACKET) throw new OnDemandException("invalid namespace reply or peer credentials");
		auto packet = reply[0 .. cast(size_t) count];
		string prefix = namespaceReplyPrefix(sequence);
		if (packet.length < prefix.length || packet[0 .. prefix.length] != prefix) throw new OnDemandException("invalid namespace response sequence");
		auto response = parseJSON(packet[prefix.length .. $].idup);
		string status = response["status"].str;
		if (status == "ok" && pendingOperation != NamespaceOperation.lookup) {
			auto names = response["names"].array;
			auto moreType = response["more"].type();
			if (moreType != JSONType.true_ && moreType != JSONType.false_) throw new OnDemandException("invalid namespace continuation");
			bool more = moreType == JSONType.true_;
			if (names.length > 128 || (more && names.length == 0)) throw new OnDemandException("invalid namespace listing page");
			foreach (name; names) {
				if (!validOnDemandNamespaceChild(pendingPath, name.str)) throw new OnDemandException("invalid namespace name");
			}
		} else if (status == "ok") {
			string itemType = response["type"].str;
			string itemSize = response["size"].str;
			auto residency = response["hydrationState"].integer;
			// Access the integer now, so malformed times cannot reach stat().
			auto modified = response["mtimeSeconds"].integer;
			if ((itemType != "root" && itemType != "dir" && itemType != "file") || residency < 0 || residency > 2 || itemSize.length > 20) {
				throw new OnDemandException("invalid namespace metadata");
			}
			foreach (c; itemSize) {
				if (c < '0' || c > '9') {
					throw new OnDemandException("invalid namespace size");
				}
			}
			if (residency == 2 && (itemType != "file" || itemSize.length == 0 || to!ulong(itemSize) > cast(ulong) long.max)) {
				throw new OnDemandException("invalid cloud-only metadata");
			}
			fuseDiagnostic(2, format("namespace lookup path=%s type=%s size=%s hydrationState=%s", JSONValue(pendingPath).toString(), itemType, itemSize, residency));
		} else if (status != "busy" && status != "not_found" && status != "unavailable" &&
			status != "response_too_large" && status != "unrepresentable") {
			throw new OnDemandException("invalid namespace response status");
		}
		++sequence;
		pending = false;
		pendingPath = null;
		received = true;
		return response;
	}

	JSONValue query(const(char)[] path, NamespaceOperation operation = NamespaceOperation.lookup) {
		if (!validOnDemandNamespacePath(path)) return parseJSON(`{"status":"invalid_request"}`);
		if (fd < 0) return parseJSON(`{"status":"unavailable"}`);
		try {
			bool received;
			if (pending) {
				// A previous FUSE request returned EAGAIN. Its eventual reply is
				// not a reply to this request, even when the path is the same.
				receiveReply(received);
				if (!received) return parseJSON(`{"status":"busy"}`);
			}
			if (sequence == ulong.max) throw new OnDemandException("namespace sequence exhausted");
			string request = namespaceRequestPrefix(sequence, operation) ~ path.idup;
			auto sent = send(fd, request.ptr, request.length, MSG_NOSIGNAL);
			if (sent < 0 && (errno == EAGAIN || errno == EINTR)) return parseJSON(`{"status":"busy"}`);
			if (sent != cast(long) request.length) throw new OnDemandException("namespace request send failed");
			pending = true;
			pendingOperation = operation;
			pendingPath = path.idup;
			return receiveReply(received);
		} catch (Exception e) {
			closeChannel();
			fuseDiagnostic(1, "namespace channel disabled: invalid or unavailable response");
			return parseJSON(`{"status":"unavailable"}`);
		}
	}

	bool probe(const(char)[] path, int level) {
		// Readiness requires an actual authenticated response, not a local timeout.
		auto before = sequence;
		auto response = query(path);
		return fd >= 0 && sequence > before && !pending &&
			response["status"].str != "unavailable" && response["status"].str != "invalid_request";
	}

}

final class OnDemandPassthroughOperations : Operations {
private:
    string physicalRoot;
    OnDemandNamespaceClient namespaceClient;

    string physicalPath(const(char)[] fusePath) const {
        if (fusePath.length == 0 || fusePath == "/") return physicalRoot;
        // FUSE paths are rooted and begin with '/'. Appending to the retained
        // /proc/self/fd/<fd> path deliberately bypasses the FUSE mountpoint.
        return physicalRoot ~ fusePath.idup;
    }

    void throwErrno() {
        int e = errno;
        if (e == 0) e = 5; // EIO fallback
        throw new FuseException(e);
    }

	// Translate transport/database failures separately from an authoritative miss.
	JSONValue namespaceLookup(const(char)[] path, NamespaceOperation operation = NamespaceOperation.lookup) {
		auto response = namespaceClient.query(path, operation);
		switch (response["status"].str) {
			case "ok":
			case "not_found":
				return response;
			case "busy":
				throw new FuseException(EAGAIN);
			case "response_too_large":
				throw new FuseException(EOVERFLOW);
			case "unrepresentable":
				throw new FuseException(ENAMETOOLONG);
			case "invalid_request":
				throw new FuseException(EINVAL);
			default:
				throw new FuseException(EIO);
		}
	}

	bool isCloudOnly(JSONValue response) {
		return response["status"].str == "ok" && response["type"].str == "file" && response["hydrationState"].integer == 2;
	}

	// A virtual regular file has its true logical size, but no allocated blocks.
	// Never manufacture bytes or permit a successful content open in this preview.
	void cloudOnlyAttributes(JSONValue response, ref stat_t st) {
		st = stat_t.init;
		auto logicalSize = to!ulong(response["size"].str);
		st.st_size = cast(typeof(st.st_size)) logicalSize;
		if (st.st_size < 0 || cast(ulong) st.st_size != logicalSize) {
			throw new FuseException(EOVERFLOW);
		}
		st.st_mode = cast(mode_t)(S_IFREG | 0x100); // POSIX mode 0400
		st.st_nlink = 1;
		st.st_uid = getuid();
		st.st_gid = getgid();
		st.st_blksize = 4096;
		st.st_blocks = 0;
		auto modified = response["mtimeSeconds"].integer;
		static if (__traits(hasMember, stat_t, "st_mtim")) {
			st.st_mtim.tv_sec = cast(typeof(st.st_mtim.tv_sec)) modified;
			if (cast(long) st.st_mtim.tv_sec != modified) {
				throw new FuseException(EOVERFLOW);
			}
			st.st_atim.tv_sec = st.st_mtim.tv_sec;
			st.st_ctim.tv_sec = st.st_mtim.tv_sec;
		} else static if (__traits(hasMember, stat_t, "st_mtimespec")) {
			st.st_mtimespec.tv_sec = cast(typeof(st.st_mtimespec.tv_sec)) modified;
			if (cast(long) st.st_mtimespec.tv_sec != modified) {
				throw new FuseException(EOVERFLOW);
			}
			st.st_atimespec.tv_sec = st.st_mtimespec.tv_sec;
			st.st_ctimespec.tv_sec = st.st_mtimespec.tv_sec;
		} else {
			st.st_mtime = cast(typeof(st.st_mtime)) modified;
			if (cast(long) st.st_mtime != modified) {
				throw new FuseException(EOVERFLOW);
			}
			st.st_atime = st.st_mtime;
			st.st_ctime = st.st_mtime;
		}
	}

	// Reject content access to virtual entries before attempting a physical open.
	void rejectVirtualContent(const(char)[] path) {
		stat_t st;
		if (lstat(toStringz(physicalPath(path)), &st) != 0) {
			int savedErrno = errno;
			if (savedErrno == ENOENT && isCloudOnly(namespaceLookup(path))) {
				throw new FuseException(EACCES);
			}
			throw new FuseException(savedErrno);
		}
	}

	string residencyAttribute(const(char)[] path) {
		auto response = namespaceLookup(path);
		if (response["status"].str != "ok" || response["type"].str != "file") {
			throw new FuseException(ENODATA);
		}
		stat_t physical;
		int rc = lstat(toStringz(physicalPath(path)), &physical);
		int savedErrno = errno;
		auto state = response["hydrationState"].integer;
		if (state == 1 && rc == 0 && S_ISREG(physical.st_mode)) {
			return "hydrated";
		}
		if (state == 2 && rc != 0 && savedErrno == ENOENT) {
			return "cloudOnly";
		}
		// Never give a misleading badge to a physical/DB collision.
		throw new FuseException(ENODATA);
	}

public:
    this(int physicalDirectoryFd, OnDemandNamespaceClient namespaceClient) {
        this.namespaceClient = namespaceClient;
        physicalRoot = "/proc/self/fd/" ~ to!string(physicalDirectoryFd);
    }

    override void getattr(const(char)[] path, ref stat_t st) {
        auto p = physicalPath(path);
        if (fuseDiagnosticsEnabled())
            fuseDiagnostic(2, format("getattr path='%s' physicalPath='%s'", path, p));
        errno = 0;

        // The retained directory FD is exposed through /proc/self/fd/<fd>,
        // which is itself a symlink. For the FUSE root, follow that symlink
        // so "/" is reported as the real backing directory. For descendants,
        // retain lstat() semantics so user-created symlinks are not followed.
        int rc;
        int savedErrno;
        if (path.length == 0 || path == "/") {
            rc = stat(toStringz(p), &st);
            savedErrno = errno;
            if (fuseDiagnosticsEnabled()) {
                if (rc == 0)
                    fuseDiagnostic(2, format("getattr root stat rc=%s mode=%o mtime=%s",
                        rc, st.st_mode, st.st_mtime));
                else
                    fuseDiagnostic(2, format("getattr root stat rc=%s errno=%s", rc, errno));
            }
        } else {
            rc = lstat(toStringz(p), &st);
            savedErrno = errno;
            if (fuseDiagnosticsEnabled())
                fuseDiagnostic(2, format("getattr lstat rc=%s errno=%s", rc, errno));
        }

        if (rc != 0) {
            if (savedErrno == ENOENT) {
                auto response = namespaceLookup(path);
                if (isCloudOnly(response)) {
                    cloudOnlyAttributes(response, st);
                    return;
                }
            }
            throw new FuseException(savedErrno);
        }
        if (fuseDiagnosticsEnabled()) {
            namespaceClient.probe(path, 2);
        }
        fuseDiagnostic(2, "getattr returning success");
    }

	override string[] readdir(const(char)[] path) {
		string[] result = [".", ".."];
		bool[string] seen;
		seen["."] = true;
		seen[".."] = true;
		auto p = physicalPath(path);
		try {
			foreach (entry; dirEntries(p, SpanMode.shallow)) {
				string name = baseName(entry.name).idup;
				if (!(name in seen)) {
					seen[name] = true;
					result ~= name;
				}
			}
		} catch (Exception) {
			throw new FuseException(EIO);
		}
		// libfuse receives names only after the complete enumeration succeeds.
		// No page error (including a concurrent change) can leak a partial list.
		auto operation = NamespaceOperation.listStart;
		bool[string] cloudSeen;
		while (true) {
			auto response = namespaceLookup(path, operation);
			if (response["status"].str == "not_found") {
				if (operation == NamespaceOperation.listNext) throw new FuseException(EAGAIN);
				break;
			}
			foreach (nameValue; response["names"].array) {
				string name = nameValue.str;
				if (name in cloudSeen) throw new FuseException(EIO); // ambiguous DB namespace
				cloudSeen[name] = true;
				if (!(name in seen)) {
					seen[name] = true;
					result ~= name;
				}
			}
			if (response["more"].type() != JSONType.true_) break;
			operation = NamespaceOperation.listNext;
		}

		return result;
	}

	// This is a synthetic read-only attribute, never persisted to disk.
	override string getxattr(const(char)[] path, const(char)[] name) {
		if (name != "user.onedrive.hydrationState") {
			throw new FuseException(ENODATA);
		}
		return residencyAttribute(path);
	}

	override string listxattr(const(char)[] path) {
		try {
			residencyAttribute(path);
			return "user.onedrive.hydrationState\0";
		} catch (FuseException e) {
			if (e.errno == ENODATA) {
				return "";
			}
			throw e;
		}
	}

    override void open(const(char)[] path) {
        rejectVirtualContent(path);
        auto p = physicalPath(path);
        int fd = .open(toStringz(p), O_RDONLY);
        if (fd < 0) throwErrno();
        close(fd);
    }

    override ulong read(const(char)[] path, ubyte[] buf, ulong offset) {
        rejectVirtualContent(path);
        auto p = physicalPath(path);
        int fd = .open(toStringz(p), O_RDONLY);
        if (fd < 0) throwErrno();
        scope(exit) close(fd);
        auto n = pread(fd, buf.ptr, buf.length, cast(long)offset);
        if (n < 0) throwErrno();
        return cast(ulong)n;
    }

    override int write(const(char)[] path, in ubyte[] data, ulong offset) {
        throw new FuseException(EROFS);
    }

    override void truncate(const(char)[] path, ulong length) {
        throw new FuseException(EROFS);
    }

    override void mknod(const(char)[] path, int mode, ulong dev) {
        throw new FuseException(EROFS);
    }

    override void mkdir(const(char)[] path, uint mode) {
        throw new FuseException(EROFS);
    }

    override void unlink(const(char)[] path) {
        throw new FuseException(EROFS);
    }

    override void rmdir(const(char)[] path) {
        throw new FuseException(EROFS);
    }

    override void rename(const(char)[] from, const(char)[] to) {
        throw new FuseException(EROFS);
    }

    override void chmod(const(char)[] path, mode_t mode) {
        throw new FuseException(EROFS);
    }

    override void chown(const(char)[] path, uid_t uid, gid_t gid) {
        throw new FuseException(EROFS);
    }

    override void utime(const(char)[] path, utimbuf* times) {
        throw new FuseException(EROFS);
    }

    override size_t readlink(const(char)[] path, ubyte[] buf) {
        auto p = physicalPath(path);
        if (buf.length == 0) return 0;
        auto n = .readlink(toStringz(p), cast(char*)buf.ptr, buf.length - 1);
        if (n < 0) throwErrno();
        return cast(size_t)n;
    }

    override void symlink(const(char)[] target, const(char)[] path) {
        throw new FuseException(EROFS);
    }

    override bool access(const(char)[] path, int mode) {
        import core.sys.posix.unistd : access;
        auto p = physicalPath(path);
        if ((mode & W_OK) != 0) {
            throw new FuseException(EROFS);
        }
        if (access(toStringz(p), mode) == 0) return true;
        int savedErrno = errno;
        if (savedErrno == ENOENT && isCloudOnly(namespaceLookup(path))) {
            // Metadata checks are allowed, content open is still rejected.
            if ((mode & X_OK) != 0) {
                throw new FuseException(EACCES);
            }
            return true;
        }
        throw new FuseException(savedErrno);
    }
}

int runOnDemandFuseHelper(string physicalDirectoryFdArgument, string syncDirectory,
    string verbosityArgument, string namespaceFdArgument)
{
    int physicalDirectoryFd;
    int diagnosticLevel;
    int namespaceFd;
    try {
        physicalDirectoryFd = to!int(physicalDirectoryFdArgument);
        diagnosticLevel = to!int(verbosityArgument);
        namespaceFd = to!int(namespaceFdArgument);
		if (!NAMESPACE_SECURITY_SUPPORTED || physicalDirectoryFd < 3 || namespaceFd < 3 || namespaceFd == physicalDirectoryFd || diagnosticLevel < 0 || diagnosticLevel > 2) {
            throw new OnDemandException("Invalid FUSE helper arguments");
		}
    } catch (Exception e) {
        stderr.writeln("[FUSE] invalid helper arguments: ", e.msg);
        return 2;
    }

    configureFuseDiagnostics(diagnosticLevel);
    if (fuseDiagnosticsEnabled())
        fuseDiagnostic(2, format("helper started pid=%s physicalFd=%s mountpoint='%s'",
            getpid(), physicalDirectoryFd, syncDirectory));

    try {
		stat_t backingStat;
		if (fcntl(physicalDirectoryFd, F_SETFD, FD_CLOEXEC) < 0 || fstat(physicalDirectoryFd, &backingStat) != 0 || !S_ISDIR(backingStat.st_mode) || !protectNamespaceEndpoint(namespaceFd)) {
			throw new OnDemandException("Invalid or unprotected FUSE helper descriptors");
		}
		auto namespaceClient = new OnDemandNamespaceClient(namespaceFd, getppid());
        scope(exit) namespaceClient.closeChannel();
        // Root may not have been populated yet on first run. The reply itself
        // proves the communication channel; subsequent lookups are diagnostic.
		bool channelReady;
		foreach (_; 0 .. 20) {
			if (namespaceClient.probe("/", 1)) {
				channelReady = true;
				break;
			}
		}
		if (!channelReady) {
			throw new OnDemandException("Unable to establish authenticated namespace channel");
		}
        auto operations = new OnDemandPassthroughOperations(physicalDirectoryFd, namespaceClient);
        auto fuse = new Fuse("onedrive-on-demand", true, false);
        fuse.mount(operations, syncDirectory, ["ro", "default_permissions"]);
        return 0;
    } catch (Exception e) {
        stderr.writeln("[FUSE] helper failed: ", e.msg);
        return 1;
    }
}

final class OnDemand {
private:
    string syncDirectory;
    int diagnosticLevel;
    int physicalDirectoryFd = -1;
    pid_t fusePid = -1;
    bool running = false;
    ItemDatabase itemDB;
    string rootDriveId;
    int namespaceFd = -1;
    Thread namespaceThread;
	pid_t namespacePeerPid = -1;
	version (linux) {
		ResidencyEmblems residencyEmblems;
	}

	void serveNamespace() {
		// Always wake the helper when the worker exits, even on a query error.
		scope(exit) shutdown(namespaceFd, SHUT_RDWR);
		char[NAMESPACE_MAX_PACKET + 1] request;
		ulong sequence = 1;
		OnDemandListingCursor cursor;
		while (sequence < ulong.max) {
			pollfd pfd;
			pfd.fd = namespaceFd;
			pfd.events = POLLIN;
			int ready = poll(&pfd, 1, -1);
			if (ready < 0 && errno == EINTR) {
				continue;
			}
			if (ready != 1 || !(pfd.revents & POLLIN)) {
				break;
			}
			auto count = receiveNamespacePacket(namespaceFd, request[], namespacePeerPid, getuid(), getgid());
			if (count <= 0 || count > NAMESPACE_MAX_PACKET) {
				break;
			}
			auto packet = request[0 .. cast(size_t) count];
			NamespaceOperation operation = NamespaceOperation.lookup;
			string prefix = namespaceRequestPrefix(sequence, operation);
			if (packet.length < prefix.length || packet[0 .. prefix.length] != prefix) {
				operation = NamespaceOperation.listStart;
				prefix = namespaceRequestPrefix(sequence, operation);
				if (packet.length < prefix.length || packet[0 .. prefix.length] != prefix) {
					operation = NamespaceOperation.listNext;
					prefix = namespaceRequestPrefix(sequence, operation);
					if (packet.length < prefix.length || packet[0 .. prefix.length] != prefix) break;
				}
			}
			auto path = packet[prefix.length .. $];
			if (!validOnDemandNamespacePath(path)) break;
			string reply;
			string replyPrefix = namespaceReplyPrefix(sequence);
			try {
				string relativePath = path == "/" ? "." : "." ~ path.idup;
				if (operation == NamespaceOperation.lookup) {
					cursor = OnDemandListingCursor.init;
					reply = itemDB.lookupOnDemandMetadata(relativePath, rootDriveId);
				} else {
					reply = itemDB.listOnDemandChildren(relativePath, rootDriveId, cursor,
						operation == NamespaceOperation.listNext, NAMESPACE_MAX_PACKET - replyPrefix.length);
				}
			} catch (Exception e) {
				cursor = OnDemandListingCursor.init;
				reply = `{"status":"unavailable"}`;
			}

			if (reply.length > NAMESPACE_MAX_PACKET - replyPrefix.length) {
				reply = `{"status":"response_too_large"}`;
			}
			reply = replyPrefix ~ reply;
			typeof(send(namespaceFd, reply.ptr, reply.length, MSG_NOSIGNAL)) sent;
			do { sent = send(namespaceFd, reply.ptr, reply.length, MSG_NOSIGNAL); } while (sent < 0 && errno == EINTR);
			if (sent != cast(long) reply.length) {
				break;
			}
			++sequence;
		}
	}

    void stopNamespace() {
		scope(exit) {
			if (namespaceFd >= 0) {
				close(namespaceFd);
				namespaceFd = -1;
			}
            namespaceThread = null;
        }
        if (namespaceFd >= 0) {
			shutdown(namespaceFd, SHUT_RDWR);
		}
		if (namespaceThread !is null) {
			namespaceThread.join();
        }
    }

public:
    this(string syncDirectory, ItemDatabase itemDB, string rootDriveId, int diagnosticLevel = 0) {
        this.itemDB = itemDB;
        this.rootDriveId = rootDriveId;
        this.syncDirectory = syncDirectory;
        this.diagnosticLevel = diagnosticLevel >= 2 ? 2 : (diagnosticLevel > 0 ? 1 : 0);
    }

    @property bool isRunning() const { return running; }
    @property pid_t childPid() const { return fusePid; }

	// Presentation only, after a completed monitor cycle. Require a visible
	// overlay on a different device from the retained physical backing root.
	// Never write desktop metadata for the unmounted physical directory.
	void reconcileEmblems(bool delegate() shouldStop) {
		version (linux) {
			if (shouldStop()) return;
			if (!running || physicalDirectoryFd < 0) {
				if (debugLogging) addLogEntry("OneDrive residency emblems: skipped; on-demand overlay is not running", ["debug"]);
				return;
			}
			stat_t physicalStat;
			stat_t mountedStat;
			if (fstat(physicalDirectoryFd, &physicalStat) != 0 ||
				withOnDemandMountAccess(() => stat(toStringz(syncDirectory), &mountedStat)) != 0 ||
				physicalStat.st_dev == mountedStat.st_dev || !S_ISDIR(mountedStat.st_mode)) {
				if (debugLogging) addLogEntry("OneDrive residency emblems: skipped; active FUSE overlay could not be verified", ["debug"]);
				return;
			}
			try {
				if (residencyEmblems is null) residencyEmblems = new ResidencyEmblems();
				residencyEmblems.reconcile(syncDirectory, mountedStat.st_dev, shouldStop);
			} catch (Exception e) {
				// Desktop presentation must never prevent normal synchronisation.
				fuseDiagnostic(1, "Unable to reconcile residency emblems: " ~ e.msg);
			}
		}
	}

    void start() {
        if (running) return;
		if (!NAMESPACE_SECURITY_SUPPORTED) {
			throw new OnDemandException("Secure experimental on-demand IPC is not yet supported on this platform");
		}

        // Capture the physical directory BEFORE FUSE covers the pathname.
		physicalDirectoryFd = .open(toStringz(syncDirectory), O_RDONLY | O_NONBLOCK | NAMESPACE_OPEN_CLOEXEC);
		if (physicalDirectoryFd < 0) {
			throw new OnDemandException("Unable to open physical sync_dir before FUSE mount: " ~ syncDirectory);
		}

        int[2] namespacePair = [-1, -1];
		if (socketpair(AF_UNIX, SOCK_SEQPACKET | NAMESPACE_SOCKET_CLOEXEC, 0, namespacePair) != 0) {
            close(physicalDirectoryFd);
            physicalDirectoryFd = -1;
            throw new OnDemandException("Unable to create private namespace channel");
        }
        namespaceFd = namespacePair[0];
        int helperNamespaceFd = namespacePair[1];
		bool namespaceStarted = false;
        scope(failure) {
            if (helperNamespaceFd >= 0) close(helperNamespaceFd);
			// Never close physicalDirectoryFd here. The helper may have mounted
			// FUSE before readiness failed. stop() must retain the backing
			// descriptor so it can verify and remove a stale mount.
			if (!namespaceStarted || fusePid <= 0) {
				stopNamespace();
			}
        }
		// Both endpoints are atomically close-on-exec from creation. Only
		// the intended child clears that flag for the two allowed descriptors.
		stat_t backingStat;
		if (physicalDirectoryFd < 3 || namespaceFd < 3 || helperNamespaceFd < 3 ||
			fstat(physicalDirectoryFd, &backingStat) != 0 || !S_ISDIR(backingStat.st_mode) ||
			!protectNamespaceEndpoint(namespaceFd) || !protectNamespaceEndpoint(helperNamespaceFd)) {
			throw new OnDemandException("Unable to protect on-demand descriptors");
		}

		// Determine the descriptor ceiling BEFORE fork, without relying on
		// newer libc close_range()/closefrom() bindings. Include descriptors
		// above a lowered hard limit. The child will use only close/fcntl/exec.
		rlimit limits;
		if (getrlimit(RLIMIT_NOFILE, &limits) != 0 || limits.rlim_max > int.max) {
			throw new OnDemandException("Unable to establish a safe inherited descriptor limit");
		}
		int descriptorLimit = cast(int) limits.rlim_max;
		try {
			foreach (entry; dirEntries("/proc/self/fd", SpanMode.shallow)) {
				int descriptor = to!int(baseName(entry.name));
				if (descriptor >= descriptorLimit) {
					if (descriptor == int.max) {
						throw new OnDemandException("Invalid inherited descriptor limit");
					}
					descriptorLimit = descriptor + 1;
				}
			}
		} catch (Exception e) {
			throw new OnDemandException("Unable to establish inherited descriptor allowlist: " ~ e.msg);
		}

        // Build every exec argument before fork(). The child of this already
        // multi-threaded process must do no D runtime/libfuse work before exec.
        string helperFdArgument = to!string(physicalDirectoryFd);
        string helperVerbosityArgument = to!string(diagnosticLevel);
        string helperNamespaceArgument = to!string(helperNamespaceFd);
        auto helperExecutable = toStringz("/proc/self/exe");
        char*[] helperArguments = [
            cast(char*) helperExecutable,
            cast(char*) toStringz("--internal-on-demand-fuse-helper"),
            cast(char*) toStringz(helperFdArgument),
            cast(char*) toStringz(syncDirectory),
            cast(char*) toStringz(helperVerbosityArgument),
            cast(char*) toStringz(helperNamespaceArgument),
            null
        ];

        fusePid = fork();
        if (fusePid < 0) {
            close(physicalDirectoryFd);
            physicalDirectoryFd = -1;
            throw new OnDemandException("Unable to fork experimental FUSE helper process");
        }

        if (fusePid == 0) {
			// Keep terminal Ctrl+C directed at the main application. The parent
			// coordinates unmount and signals the helper explicitly if required.
			if (setpgid(0, 0) != 0) {
				_exit(127);
			}
            // POSIX fork boundary: immediately replace the child image. This
            // gives FUSE a fresh D runtime rather than continuing inside the
            // multi-threaded parent's inherited runtime state.
			// Do not allow SQLite, network, logging or unrelated descriptors
			// to survive into the new helper process. No D allocation here.
			for (int fd = 3; fd < descriptorLimit; ++fd) {
				if (fd != physicalDirectoryFd && fd != helperNamespaceFd) {
					close(fd);
				}
			}
			if (fcntl(physicalDirectoryFd, F_SETFD, 0) < 0 || fcntl(helperNamespaceFd, F_SETFD, 0) < 0) {
				_exit(127);
			}
            execv(helperExecutable, helperArguments.ptr);
            _exit(127);
        }

        close(helperNamespaceFd);
        helperNamespaceFd = -1;
		namespacePeerPid = fusePid;
        try {
            namespaceThread = new Thread(&serveNamespace);
            namespaceThread.isDaemon(true);
            namespaceThread.start();
			namespaceStarted = true;
        } catch (Exception e) {
            kill(fusePid, SIGTERM);
            int status;
            waitpid(fusePid, &status, 0);
            fusePid = -1;
            namespaceThread = null;
            throw new OnDemandException("Unable to start namespace service: " ~ e.msg);
        }

		// The helper being alive does not mean that FUSE is mounted. In
		// particular, closing inherited descriptors before exec can take longer
		// than the old fixed startup delay. Verify the visible directory is on
		// the overlay device before allowing the first monitor cycle to proceed.
		if (debugLogging) addLogEntry("Waiting for experimental on-demand FUSE overlay to become accessible", ["debug"]);
		foreach (attempt; 0 .. 100) {
			int status;
			auto childStatus = waitpid(fusePid, &status, WNOHANG);
			if (childStatus == fusePid || (childStatus < 0 && errno == ECHILD)) {
				fusePid = -1;
				throw new OnDemandException("Experimental FUSE process exited before the overlay became active");
			}
			if (childStatus < 0 && errno != EINTR) {
				throw new OnDemandException("Unable to check experimental FUSE helper during startup (errno " ~ to!string(errno) ~ ")");
			}
			stat_t visibleStat;
			if (withOnDemandMountAccess(() => stat(toStringz(syncDirectory), &visibleStat)) == 0 &&
				S_ISDIR(visibleStat.st_mode) && visibleStat.st_dev != backingStat.st_dev) {
				running = true;
				if (debugLogging) addLogEntry("Experimental on-demand FUSE overlay is accessible; mount verified", ["debug"]);
				return;
			}
			Thread.sleep(dur!"msecs"(100));
		}
		throw new OnDemandException("Experimental FUSE overlay did not become accessible during startup: " ~ syncDirectory);
    }

	// Reap the helper without signalling a PID which has already exited.
	bool waitForHelper(int attempts) {
		int status;
		foreach (_; 0 .. attempts) {
			auto result = waitpid(fusePid, &status, WNOHANG);
			if (result == fusePid || (result < 0 && errno == ECHILD)) {
				fusePid = -1;
				return true;
			}
			if (result < 0 && errno != EINTR) {
				throw new OnDemandUnmountException("Unable to wait for experimental FUSE helper (errno " ~ to!string(errno) ~ ")");
			}
			if (attempts > 1) {
				Thread.sleep(dur!"msecs"(100));
			}
		}
		return false;
	}

	// A successful unmount must expose the same physical directory which
	// was opened before FUSE covered it. Do not infer success from the
	// exit status of fusermount3 alone.
	bool physicalDirectoryVisible() {
		stat_t physicalStat;
		stat_t visibleStat;
		return physicalDirectoryFd >= 0 &&
			fstat(physicalDirectoryFd, &physicalStat) == 0 &&
			stat(toStringz(syncDirectory), &visibleStat) == 0 &&
			physicalStat.st_dev == visibleStat.st_dev && physicalStat.st_ino == visibleStat.st_ino;
	}

	void stop() {
		// Join the namespace worker before main.d may destroy ItemDatabase.
		// A failure to join is not an unmount failure and must not be caught
		// as one by the caller.
		scope(exit) {
			if (physicalDirectoryFd >= 0) {
				close(physicalDirectoryFd);
				physicalDirectoryFd = -1;
			}
			running = false;
		}
		stopNamespace();
		// A reaped helper does not prove that the FUSE mount is gone.
		// Continue into unmount handling whenever the backing directory is
		// not visible through sync_dir.
		if (fusePid <= 0 && physicalDirectoryVisible()) {
			return;
		}

		// Try normal unmount first. Desktop activity may briefly hold the
		// mount busy, so permit two further attempts before the fallback.
		string unmountError;
		foreach (attempt; 0 .. 3) {
			try {
				auto result = execute(["fusermount3", "-u", syncDirectory]);
				if (result.status == 0) {
					unmountError = null;
					break;
				}
				unmountError = "fusermount3 exit status " ~ to!string(result.status) ~ ": " ~ result.output;
			} catch (Exception e) {
				unmountError = "Unable to execute fusermount3: " ~ e.msg;
			}
			if (diagnosticLevel >= 1) {
				stderr.writeln("[FUSE] normal unmount attempt ", attempt + 1, " failed: ", unmountError);
			}
			if (attempt < 2) {
				Thread.sleep(dur!"msecs"(100));
			}
		}

		// The current namespace preview is mounted read-only. A desktop file
		// manager can hold directory references indefinitely, preventing a
		// normal unmount. Detach the mount BEFORE terminating the helper so
		// the physical sync_dir is not left behind a disconnected FUSE mount.
		// Revisit this fallback before enabling writable mounts or hydration.
		if (unmountError.length != 0 && !physicalDirectoryVisible()) {
			if (diagnosticLevel >= 1) {
				stderr.writeln("[FUSE] normal unmount unsuccessful; attempting lazy unmount of read-only overlay");
			}
			try {
				auto result = execute(["fusermount3", "-u", "-z", syncDirectory]);
				if (result.status == 0 && physicalDirectoryVisible()) {
					unmountError = null;
					fuseDiagnostic(1, "Lazy unmount complete; physical backing directory is visible");
				} else {
					unmountError ~= "; lazy unmount exit status " ~ to!string(result.status) ~ ": " ~ result.output;
					if (result.status == 0) {
						unmountError ~= " (physical backing directory not visible)";
					}
				}
			} catch (Exception e) {
				unmountError ~= "; unable to execute lazy unmount: " ~ e.msg;
			}
		}

		// Retain the existing termination fallback, but avoid signalling a
		// child that has already been reaped. Verify the backing directory
		// again after the helper exits, including after an unmount failure.
		// The helper may already have been reaped during startup. Never call
		// waitpid(-1, ...), and never signal a PID that no longer exists.
		if (fusePid > 0) {
			if (!waitForHelper(unmountError.length == 0 ? 20 : 1)) {
				kill(fusePid, SIGTERM);
				if (!waitForHelper(20)) {
					kill(fusePid, SIGKILL);
					int status;
					while (true) {
						auto result = waitpid(fusePid, &status, 0);
						if (result == fusePid || (result < 0 && errno == ECHILD)) {
							fusePid = -1;
							break;
						}
						if (result < 0 && errno != EINTR) {
							throw new OnDemandUnmountException("Unable to reap experimental FUSE helper (errno " ~ to!string(errno) ~ ")");
						}
					}
				}
			}
		}

		// An already removed mount can produce a non-zero fusermount3 exit
		// status. Accept it only if the original backing directory is visible.
		if (!physicalDirectoryVisible()) {
			throw new OnDemandUnmountException("Unable to verify removal of experimental FUSE overlay from sync_dir: " ~ syncDirectory ~
				(unmountError.length ? " (" ~ unmountError ~ ")" : " (physical backing directory not visible)"));
		}
		if (unmountError.length) {
			fuseDiagnostic(1, "Unmount command reported an error, but physical backing directory is visible: " ~ unmountError);
		}
	}
}
