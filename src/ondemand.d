module ondemand;

// EXPERIMENTAL on-demand scaffold.
//
// Physical passthrough remains unchanged. The private namespace channel
// exercises read-only metadata lookup; it does not influence filesystem results
// and contains no Graph, download, upload or hydration logic.

import fused.fuse;
import itemdb : ItemDatabase;
import std.utf : validate;
import std.json : JSONValue, parseJSON;
import core.sys.posix.sys.socket : socketpair, AF_UNIX, SOCK_SEQPACKET, send, shutdown, SHUT_RDWR, MSG_NOSIGNAL;
import core.sys.posix.sys.resource : getrlimit, rlimit, RLIMIT_NOFILE;
import core.sys.posix.poll : poll, pollfd, POLLIN;
import std.format : format;

import core.stdc.errno : errno, EINTR;
import core.sys.posix.fcntl : open, O_RDONLY, O_WRONLY, O_CREAT, O_EXCL, fcntl, F_SETFD, FD_CLOEXEC, F_GETFL, F_SETFL, O_NONBLOCK;
import core.sys.posix.signal : kill, signal, SIGINT, SIGTERM, SIGKILL;
import core.sys.posix.sys.stat : stat, lstat, fstat, S_ISDIR, mkdir, chmod, stat_t, mode_t;
import core.sys.posix.sys.wait : waitpid, WNOHANG;
import core.sys.posix.unistd : fork, execv, close, pread, pwrite, unlink, rmdir, truncate, chown, readlink, symlink, _exit, getpid, getppid, getuid, getgid;
import core.sys.posix.utime : utime, utimbuf;
import core.sys.posix.sys.types : pid_t, uid_t, gid_t;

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
private enum size_t NAMESPACE_MAX_PATH = 4096;
private enum size_t NAMESPACE_MAX_DEPTH = 128;
private enum int NAMESPACE_TIMEOUT_MS = 250;

private bool validNamespacePath(const(char)[] path) {
	if (path.length == 0 || path.length > NAMESPACE_MAX_PATH || path[0] != '/') {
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
			if (part.length == 0 || part.length > 255 || part == "." || part == ".." || ++depth > NAMESPACE_MAX_DEPTH) {
				return false;
			}
			start = i + 1;
		}
	}
	return true;
}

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
		auto received = recvmsg(fd, &message, NAMESPACE_CMSG_CLOEXEC);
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

// One versioned LOOKUP per packet, with one outstanding request. The exact
// sequence prefix is checked on both sides; invalid or stale packets close
// the channel. No generic command, SQL or mutation operation is exposed.
private string namespaceRequestPrefix(ulong sequence) {
	return "FOD1 LOOKUP " ~ to!string(sequence) ~ "\n";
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

	// The existing FUSE session uses a single request loop. A transport or
	// protocol failure disables diagnostics, never changes physical results.
	bool probe(const(char)[] path, int level) {
		if (fd < 0 || !validNamespacePath(path)) {
			return false;
		}
		try {
			if (sequence == ulong.max) {
				throw new OnDemandException("namespace sequence exhausted");
			}
			string request = namespaceRequestPrefix(sequence) ~ path.idup;
			if (send(fd, request.ptr, request.length, MSG_NOSIGNAL) != cast(long) request.length) {
				throw new OnDemandException("namespace request send failed");
			}
			pollfd pfd;
			pfd.fd = fd;
			pfd.events = POLLIN;
			if (poll(&pfd, 1, NAMESPACE_TIMEOUT_MS) != 1 || !(pfd.revents & POLLIN)) {
				throw new OnDemandException("namespace reply unavailable or timed out");
			}
			char[NAMESPACE_MAX_PACKET + 1] reply;
			auto count = receiveNamespacePacket(fd, reply[], parentPid, expectedUid, expectedGid);
			if (count <= 0 || count > NAMESPACE_MAX_PACKET) {
				throw new OnDemandException("invalid namespace reply or peer credentials");
			}
			auto packet = reply[0 .. cast(size_t) count];
			string prefix = namespaceReplyPrefix(sequence);
			if (packet.length < prefix.length || packet[0 .. prefix.length] != prefix) {
				throw new OnDemandException("invalid namespace response sequence");
			}
			auto response = parseJSON(packet[prefix.length .. $].idup);
			string status = response["status"].str;
			if (status == "ok") {
				string itemType = response["type"].str;
				string itemSize = response["size"].str;
				auto residency = response["hydrationState"].integer;
				if ((itemType != "root" && itemType != "dir" && itemType != "file" && itemType != "remote") || residency < 0 || residency > 2 || itemSize.length > 20) {
					throw new OnDemandException("invalid namespace metadata");
				}
				foreach (c; itemSize) {
					if (c < '0' || c > '9') {
						throw new OnDemandException("invalid namespace size");
					}
				}
				// JSON escaping prevents newlines/control characters in paths
				// from masquerading as independent diagnostic log entries.
				fuseDiagnostic(level, format("namespace lookup path=%s type=%s size=%s hydrationState=%s", JSONValue(path.idup).toString(), itemType, itemSize, residency));
			} else if (status == "busy" || status == "not_found_or_unavailable" || status == "unavailable" || status == "response_too_large") {
				fuseDiagnostic(level, format("namespace lookup path=%s status=%s", JSONValue(path.idup).toString(), status));
			} else {
				throw new OnDemandException("invalid namespace response status");
			}
			++sequence;
			return true;
		} catch (Exception e) {
			closeChannel();
			// Do not log arbitrary untrusted response payloads or parser errors.
			fuseDiagnostic(1, "namespace diagnostic channel disabled: invalid or unavailable response");
			return false;
		}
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

public:
    this(int physicalDirectoryFd, OnDemandNamespaceClient namespaceClient) {
        this.namespaceClient = namespaceClient;
        physicalRoot = "/proc/self/fd/" ~ to!string(physicalDirectoryFd);
    }

    override void getattr(const(char)[] path, ref stat_t st) {
        if (fuseDiagnosticsEnabled()) namespaceClient.probe(path, 2);
        auto p = physicalPath(path);
        if (fuseDiagnosticsEnabled())
            fuseDiagnostic(2, format("getattr path='%s' physicalPath='%s'", path, p));
        errno = 0;

        // The retained directory FD is exposed through /proc/self/fd/<fd>,
        // which is itself a symlink. For the FUSE root, follow that symlink
        // so "/" is reported as the real backing directory. For descendants,
        // retain lstat() semantics so user-created symlinks are not followed.
        int rc;
        if (path.length == 0 || path == "/") {
            rc = stat(toStringz(p), &st);
            if (fuseDiagnosticsEnabled()) {
                if (rc == 0)
                    fuseDiagnostic(2, format("getattr root stat rc=%s mode=%o mtime=%s",
                        rc, st.st_mode, st.st_mtime));
                else
                    fuseDiagnostic(2, format("getattr root stat rc=%s errno=%s", rc, errno));
            }
        } else {
            rc = lstat(toStringz(p), &st);
            if (fuseDiagnosticsEnabled())
                fuseDiagnostic(2, format("getattr lstat rc=%s errno=%s", rc, errno));
        }

        int savedErrno = errno;
        if (rc != 0) {
            errno = savedErrno;
            throwErrno();
        }
        fuseDiagnostic(2, "getattr returning success");
    }

    override string[] readdir(const(char)[] path) {
        string[] result = [".", ".."];
        auto p = physicalPath(path);
        try {
            foreach (entry; dirEntries(p, SpanMode.shallow)) {
                result ~= baseName(entry.name);
            }
        } catch (Exception) {
            throwErrno();
        }
        return result;
    }

    override void open(const(char)[] path) {
        auto p = physicalPath(path);
        int fd = .open(toStringz(p), O_RDONLY);
        if (fd < 0) throwErrno();
        close(fd);
    }

    override ulong read(const(char)[] path, ubyte[] buf, ulong offset) {
        auto p = physicalPath(path);
        int fd = .open(toStringz(p), O_RDONLY);
        if (fd < 0) throwErrno();
        scope(exit) close(fd);
        auto n = pread(fd, buf.ptr, buf.length, cast(long)offset);
        if (n < 0) throwErrno();
        return cast(ulong)n;
    }

    override int write(const(char)[] path, in ubyte[] data, ulong offset) {
        auto p = physicalPath(path);
        int fd = .open(toStringz(p), O_WRONLY);
        if (fd < 0) throwErrno();
        scope(exit) close(fd);
        auto n = pwrite(fd, data.ptr, data.length, cast(long)offset);
        if (n < 0) throwErrno();
        return cast(int)n;
    }

    override void truncate(const(char)[] path, ulong length) {
        auto p = physicalPath(path);
        if (.truncate(toStringz(p), cast(long)length) != 0) throwErrno();
    }

    override void mknod(const(char)[] path, int mode, ulong dev) {
        // For the scaffold we only need normal file creation. FUSE commonly
        // reaches this callback for a create followed by open/write.
        auto p = physicalPath(path);
        int fd = .open(toStringz(p), O_WRONLY | O_CREAT | O_EXCL, cast(mode_t)mode);
        if (fd < 0) throwErrno();
        close(fd);
    }

    override void mkdir(const(char)[] path, uint mode) {
        auto p = physicalPath(path);
        if (.mkdir(toStringz(p), cast(mode_t)mode) != 0) throwErrno();
    }

    override void unlink(const(char)[] path) {
        auto p = physicalPath(path);
        if (.unlink(toStringz(p)) != 0) throwErrno();
    }

    override void rmdir(const(char)[] path) {
        auto p = physicalPath(path);
        if (.rmdir(toStringz(p)) != 0) throwErrno();
    }

    override void rename(const(char)[] from, const(char)[] to) {
        import core.stdc.stdio : rename;
        auto pFrom = physicalPath(from);
        auto pTo = physicalPath(to);
        if (rename(toStringz(pFrom), toStringz(pTo)) != 0) throwErrno();
    }

    override void chmod(const(char)[] path, mode_t mode) {
        auto p = physicalPath(path);
        if (.chmod(toStringz(p), mode) != 0) throwErrno();
    }

    override void chown(const(char)[] path, uid_t uid, gid_t gid) {
        auto p = physicalPath(path);
        if (.chown(toStringz(p), uid, gid) != 0) throwErrno();
    }

    override void utime(const(char)[] path, utimbuf* times) {
        auto p = physicalPath(path);
        if (.utime(toStringz(p), times) != 0) throwErrno();
    }

    override size_t readlink(const(char)[] path, ubyte[] buf) {
        auto p = physicalPath(path);
        if (buf.length == 0) return 0;
        auto n = .readlink(toStringz(p), cast(char*)buf.ptr, buf.length - 1);
        if (n < 0) throwErrno();
        return cast(size_t)n;
    }

    override void symlink(const(char)[] target, const(char)[] path) {
        auto p = physicalPath(path);
        auto t = target.idup;
        if (.symlink(toStringz(t), toStringz(p)) != 0) throwErrno();
    }

    override bool access(const(char)[] path, int mode) {
        import core.sys.posix.unistd : access;
        auto p = physicalPath(path);
        if (access(toStringz(p), mode) == 0) return true;
        throwErrno();
        return false;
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
		if (!namespaceClient.probe("/", 1)) {
			throw new OnDemandException("Unable to establish authenticated namespace channel");
		}
        auto operations = new OnDemandPassthroughOperations(physicalDirectoryFd, namespaceClient);
        auto fuse = new Fuse("onedrive-on-demand", true, false);
        fuse.mount(operations, syncDirectory, []);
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

	void serveNamespace() {
		// Always wake the helper when the worker exits, even on a query error.
		scope(exit) shutdown(namespaceFd, SHUT_RDWR);
		char[NAMESPACE_MAX_PACKET + 1] request;
		ulong sequence = 1;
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
			string prefix = namespaceRequestPrefix(sequence);
			if (packet.length < prefix.length || packet[0 .. prefix.length] != prefix) {
				break;
			}
			auto path = packet[prefix.length .. $];
			if (!validNamespacePath(path)) {
				break;
			}
			string reply;
			try {
				string relativePath = path == "/" ? "." : "." ~ path.idup;
				reply = itemDB.lookupOnDemandMetadata(relativePath, rootDriveId);
			} catch (Exception e) {
				reply = `{"status":"unavailable"}`;
			}
			string replyPrefix = namespaceReplyPrefix(sequence);
			if (reply.length > NAMESPACE_MAX_PACKET - replyPrefix.length) {
				reply = `{"status":"response_too_large"}`;
			}
			reply = replyPrefix ~ reply;
			if (send(namespaceFd, reply.ptr, reply.length, MSG_NOSIGNAL) != cast(long) reply.length) {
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
        scope(failure) {
            if (helperNamespaceFd >= 0) close(helperNamespaceFd);
            stopNamespace();
            if (physicalDirectoryFd >= 0) {
                close(physicalDirectoryFd);
                physicalDirectoryFd = -1;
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
        } catch (Exception e) {
            kill(fusePid, SIGTERM);
            int status;
            waitpid(fusePid, &status, 0);
            fusePid = -1;
            namespaceThread = null;
            throw new OnDemandException("Unable to start namespace service: " ~ e.msg);
        }

        // Parent retains its own descriptor for the duration of the experiment.
        // Give fusermount a brief opportunity to establish the mount before the
        // normal client continues.
        Thread.sleep(dur!"msecs"(500));
        int status;
        if (waitpid(fusePid, &status, WNOHANG) == fusePid) {
            close(physicalDirectoryFd);
            physicalDirectoryFd = -1;
            fusePid = -1;
            throw new OnDemandException("Experimental FUSE process exited before the overlay became active");
        }
        running = true;
    }

    void stop() {
        // Join the metadata worker before main.d destroys ItemDatabase, even
        // when the existing unmount path reports an error.
		scope(exit) {
			if (physicalDirectoryFd >= 0) {
				close(physicalDirectoryFd);
				physicalDirectoryFd = -1;
			}
			running = false;
		}
		stopNamespace();
        if (fusePid > 0) {
            // Explicitly unmount the overlay before terminating the child.
            // Killing a fuse_main() process is not sufficient: the kernel can
            // retain a stale FUSE mount over sync_dir after the process exits.
            try {
                auto result = execute(["fusermount3", "-u", syncDirectory]);
                if (result.status != 0) {
                    throw new OnDemandException(
                        "Unable to unmount experimental FUSE overlay from sync_dir: " ~
                        syncDirectory ~ " (fusermount3 exit status " ~
                        to!string(result.status) ~ ")");
                }
            } catch (OnDemandException e) {
                // Preserve the safety fallback below: terminate the child even
                // if userspace unmount failed, but surface the unmount failure.
                kill(fusePid, SIGTERM);
                int status;
                foreach (_; 0 .. 20) {
                    if (waitpid(fusePid, &status, WNOHANG) == fusePid) {
                        fusePid = -1;
                        break;
                    }
                    Thread.sleep(dur!"msecs"(100));
                }
                if (fusePid > 0) {
                    kill(fusePid, SIGKILL);
                    waitpid(fusePid, &status, 0);
                    fusePid = -1;
                }
                throw e;
            } catch (Exception e) {
                kill(fusePid, SIGTERM);
                int status;
                foreach (_; 0 .. 20) {
                    if (waitpid(fusePid, &status, WNOHANG) == fusePid) {
                        fusePid = -1;
                        break;
                    }
                    Thread.sleep(dur!"msecs"(100));
                }
                if (fusePid > 0) {
                    kill(fusePid, SIGKILL);
                    waitpid(fusePid, &status, 0);
                    fusePid = -1;
                }
                throw new OnDemandException(
                    "Unable to execute fusermount3 while stopping experimental FUSE overlay: " ~ e.msg);
            }

            // Successful unmount should make fuse_main() return. Wait for the
            // child to exit cleanly before releasing the retained physical FD.
            int status;
            bool exited = false;
            foreach (_; 0 .. 20) {
                if (waitpid(fusePid, &status, WNOHANG) == fusePid) {
                    exited = true;
                    break;
                }
                Thread.sleep(dur!"msecs"(100));
            }
            if (!exited) {
                kill(fusePid, SIGTERM);
                foreach (_; 0 .. 20) {
                    if (waitpid(fusePid, &status, WNOHANG) == fusePid) {
                        exited = true;
                        break;
                    }
                    Thread.sleep(dur!"msecs"(100));
                }
            }
            if (!exited) {
                kill(fusePid, SIGKILL);
                waitpid(fusePid, &status, 0);
            }
            fusePid = -1;
        }

        if (physicalDirectoryFd >= 0) {
            close(physicalDirectoryFd);
            physicalDirectoryFd = -1;
        }
        running = false;
    }
}
