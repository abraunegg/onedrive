from __future__ import annotations

import os
import re
import shutil
import subprocess
import base64
import time
from functools import reduce
from operator import xor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from framework.timing import record_command


@dataclass
class CommandResult:
    command: list[str]
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0


STARTUP_RETRY_ATTEMPTS = 3
STARTUP_RETRY_SLEEP_SECONDS = 3.0
STARTUP_DISCOVERY_FUNCTION_MARKERS = (
    "Calling Function:    syncEngine.getDefaultRootDetails()",
    "Calling Function:    syncEngine.getDefaultDriveDetails()",
    "Calling Function:    syncEngine.fetchRealOnlineDriveIdentifier()",
)
STARTUP_TRANSIENT_HTTP_MARKERS = (
    "HTTP request returned status code 403 (Forbidden)",
    "HTTP request returned status code 408",
    "HTTP request returned status code 429",
    "HTTP request returned status code 500",
    "HTTP request returned status code 502",
    "HTTP request returned status code 503",
    "HTTP request returned status code 504",
    "Failed to reach the Microsoft OneDrive Service. HTTP status code: 408",
    "Failed to reach the Microsoft OneDrive Service. HTTP status code: 429",
    "Failed to reach the Microsoft OneDrive Service. HTTP status code: 500",
    "Failed to reach the Microsoft OneDrive Service. HTTP status code: 502",
    "Failed to reach the Microsoft OneDrive Service. HTTP status code: 503",
    "Failed to reach the Microsoft OneDrive Service. HTTP status code: 504",
)
STARTUP_TRANSIENT_ERROR_MARKERS = (
    "Error Code:          accessDenied",
    "Unable to reach the Microsoft OneDrive API service, unable to initialise application",
    "Connection timeout",
    "Operation timed out",
    "Timeout was reached",
)


def _combined_output(stdout: str, stderr: str) -> str:
    return f"{stdout}\n{stderr}"


def is_transient_startup_discovery_failure(stdout: str, stderr: str) -> bool:
    content = _combined_output(stdout, stderr)
    has_transient_markers = (
        any(marker in content for marker in STARTUP_TRANSIENT_HTTP_MARKERS)
        or any(marker in content for marker in STARTUP_TRANSIENT_ERROR_MARKERS)
    )

    has_discovery_failure = (
        any(marker in content for marker in STARTUP_DISCOVERY_FUNCTION_MARKERS)
        and has_transient_markers
    )

    has_generic_startup_service_failure = (
        "Attempting to contact the Microsoft OneDrive Service" in content
        and "unable to initialise application" in content.lower()
        and has_transient_markers
    )

    return has_discovery_failure or has_generic_startup_service_failure


def should_retry_startup_failure(stdout: str, stderr: str, attempt: int, max_attempts: int) -> bool:
    return attempt < max_attempts and is_transient_startup_discovery_failure(stdout, stderr)


def run_command_with_startup_retry(
    command: list[str],
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
    *,
    max_attempts: int = STARTUP_RETRY_ATTEMPTS,
    retry_sleep_seconds: float = STARTUP_RETRY_SLEEP_SECONDS,
) -> CommandResult:
    last_result: CommandResult | None = None

    for attempt in range(1, max_attempts + 1):
        started = time.monotonic()
        completed = subprocess.run(
            command,
            cwd=str(cwd) if cwd else None,
            env=(lambda merged_env: merged_env)(dict(os.environ, **(env or {}))),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            input=input_text,
        )

        last_result = CommandResult(
            command=command,
            returncode=completed.returncode,
            stdout=completed.stdout,
            stderr=completed.stderr,
        )

        retry = should_retry_startup_failure(last_result.stdout, last_result.stderr, attempt, max_attempts)
        record_command(command, time.monotonic() - started, last_result, attempt=attempt, retry=retry)
        if not retry:
            return last_result

        time.sleep(retry_sleep_seconds)

    assert last_result is not None
    return last_result


def timestamp_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def ensure_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def reset_directory(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True, exist_ok=True)


def write_text_file(path: Path, content: str) -> None:
    ensure_directory(path.parent)
    path.write_text(content, encoding="utf-8")


def write_text_file_append(path: Path, content: str) -> None:
    ensure_directory(path.parent)
    with path.open("a", encoding="utf-8") as fp:
        fp.write(content)


def run_command(
    command: list[str],
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
) -> CommandResult:
    return run_command_with_startup_retry(
        command=command,
        cwd=cwd,
        env=env,
        input_text=input_text,
    )


def command_to_string(command: list[str]) -> str:
    return " ".join(command)

PROTECTED_SUITE_CLEANUP_PREFIXES = (
    "ZZ_SHARED_SEED",
)


def is_protected_suite_cleanup_path(path: Path) -> bool:
    """
    Return True when a top-level local path represents durable online seed
    data that must never be removed by suite-wide cleanup.

    This intentionally protects any top-level name beginning with
    ZZ_SHARED_SEED so both the current 15-character driveId seed
    (ZZ_SHARED_SEED_15CHAR) and future shared-folder seed roots are
    preserved.
    """
    return any(path.name.startswith(prefix) for prefix in PROTECTED_SUITE_CLEANUP_PREFIXES)


def purge_directory_contents(path: Path) -> list[str]:
    """
    Delete files and folders inside 'path', but do not delete 'path' itself.

    Durable shared-folder seed roots are explicitly preserved.  This is
    required because the cleanup syncroot is populated from the account root;
    deleting a preserved local seed root and then running a normal sync would
    delete that online fixture.
    """
    ensure_directory(path)

    preserved: list[str] = []
    for child in path.iterdir():
        if is_protected_suite_cleanup_path(child):
            preserved.append(child.name)
            continue

        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink(missing_ok=True)

    return sorted(preserved)


def run_command_logged(
    command: list[str],
    stdout_file: Path,
    stderr_file: Path,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
) -> CommandResult:
    result = run_command(
        command=command,
        cwd=cwd,
        env=env,
        input_text=input_text,
    )
    write_text_file(stdout_file, result.stdout)
    write_text_file(stderr_file, result.stderr)
    return result


def cleanup_drive_identity(output: str) -> tuple[str, str]:
    """Extract the actual drive and root IDs reported by the running client.

    Normal output starts with ``Default ...`` while verbose/debug output
    prefixes the same lines with ``DEBUG:``.  Both forms are emitted by the
    client and must identify the same authenticated account.
    """
    prefix = r"(?:DEBUG:\s*)?"
    drive = re.search(rf"^{prefix}Default Drive ID:\s*(\S+)\s*$", output, re.MULTILINE)
    root = re.search(rf"^{prefix}Default Root ID:\s*(\S+)\s*$", output, re.MULTILINE)
    if not drive or not root:
        raise RuntimeError("Client did not report the actual account drive/root identity")
    return drive.group(1), root.group(1)


def _cleanup_sync_problem(
    result: CommandResult,
    sync_dir: Path,
    *,
    download_only: bool,
    force_children: bool = False,
) -> str:
    """Fail closed on partial syncs and unexpected effective filtering."""
    if result.returncode != 0:
        return f"client returned status {result.returncode}"
    output = _combined_output(result.stdout, result.stderr)
    options = dict(re.findall(r"^Config option '([^']+)'[ \t]*=[ \t]*([^\r\n]*)", output, re.MULTILINE))
    options = {key: value.strip() for key, value in options.items()}
    expected = {
        "sync_dir": str(sync_dir),
        "skip_file": "", "skip_dir": "", "skip_size": "0",
        "skip_dotfiles": "false", "skip_symlinks": "false",
        "check_nosync": "false", "check_nomount": "false",
        "sync_business_shared_items": "false",
        "dry_run": "false", "upload_only": "false",
        "download_only": str(download_only).lower(),
        "local_first": "false", "mirror_local_state": "false",
        "no_remote_delete": "false", "read_only_auth_scope": "false",
        "cleanup_local_files": "false", "permanent_delete": "true",
        "force_children_scan": str(force_children).lower(),
    }
    mismatch = [key for key, value in expected.items() if options.get(key) != value]
    if mismatch:
        return "unexpected or unreported runtime cleanup configuration: " + ", ".join(mismatch)
    if not re.search(r"^Selective sync 'sync_list' configured[ \t]*=[ \t]*false[ \t]*$", output, re.MULTILINE):
        return "selective sync is enabled or its status could not be confirmed"
    if "Sync with Microsoft OneDrive is complete" not in output:
        return "client did not confirm a complete successful sync"
    if force_children and "Finished processing self generated /delta JSON response from the OneDrive API" not in output:
        return "independent /children enumeration did not complete"
    return ""


def perform_full_account_cleanup(
    *,
    onedrive_bin: str,
    repo_root: Path,
    config_dir: Path,
    sync_dir: Path,
    log_dir: Path,
    expected_drive_identity: tuple[str, str],
) -> tuple[bool, str, list[str], dict]:
    """
    Pull the entire dedicated test drive root into a fresh local directory,
    remove its contents locally, propagate deletion using the same database,
    then independently enumerate the active remote root with a fresh client.

    The only exception is the existing durable shared-folder seed guard.
    A filtered, incomplete or wrong-drive sync cannot prove an empty account.
    This checks active content, not the Microsoft recycle bin or versions.
    """
    ensure_directory(log_dir)
    artifacts: list[str] = []
    details: dict = {"expected_drive_id": expected_drive_identity[0],
                     "expected_root_id": expected_drive_identity[1],
                     "recycle_bin_verified": False}

    def failure(reason: str) -> tuple[bool, str, list[str], dict]:
        return False, reason, artifacts, details

    def record_state(name: str, entries: list[str]) -> None:
        path = log_dir / name
        write_text_file(path, "\n".join(entries) + ("\n" if entries else ""))
        artifacts.append(str(path))

    def sync_phase(name: str, command: list[str], local_root: Path,
                   *, download_only: bool, force_children: bool = False) -> str:
        stdout = log_dir / f"{name}_stdout.log"
        stderr = log_dir / f"{name}_stderr.log"
        artifacts.extend([str(stdout), str(stderr)])
        started = time.monotonic()
        result = run_command_logged(command, stdout_file=stdout, stderr_file=stderr, cwd=repo_root)
        phase = {"returncode": result.returncode, "command": command_to_string(command),
                 "duration_seconds": round(time.monotonic() - started, 3)}
        details[name] = phase
        problem = _cleanup_sync_problem(result, local_root, download_only=download_only,
                                        force_children=force_children)
        if problem:
            return problem
        try:
            drive_identity = cleanup_drive_identity(_combined_output(result.stdout, result.stderr))
        except RuntimeError as exc:
            return str(exc)
        phase["drive_id"], phase["root_id"] = drive_identity
        if drive_identity != expected_drive_identity:
            return "client resolved a different drive/root than the authenticated E2E target"
        return ""

    # This path is dedicated to this cleanup, not HOME/OneDrive or any testcase.
    # Refuse unexpected links and stale configuration rather than risking data.
    if sync_dir.is_symlink() or config_dir.is_symlink() or sync_dir.parent != config_dir.parent:
        return failure("Unsafe cleanup sync/config directory")
    if (config_dir / "sync_list").exists() or (config_dir / "items.sqlite3").exists():
        return failure("Cleanup requires a newly bootstrapped unfiltered config and database")
    reset_directory(sync_dir)

    # Phase 1: fresh unfiltered, download-only root resync. No online writes
    # are needed to establish the authoritative local copy and item database.
    phase1_command = [
        onedrive_bin, "--display-running-config", "--sync", "--download-only",
        "--verbose", "--resync", "--resync-auth", "--syncdir", str(sync_dir),
        "--confdir", str(config_dir),
    ]
    problem = sync_phase("cleanup_phase1_resync", phase1_command, sync_dir, download_only=True)
    if problem:
        return failure("Cleanup phase 1 failed: " + problem)
    if not (config_dir / "items.sqlite3").is_file():
        return failure("Cleanup phase 1 failed: no item database was established")
    root_before_purge = sorted(child.name for child in sync_dir.iterdir())
    details["root_entries_before_purge"] = root_before_purge
    record_state("cleanup_phase1_root_inventory.txt", root_before_purge)

    # Phase 2: delete every local root entry except durable shared-folder seed
    # roots. In particular, do not limit deletion to the current RUN_ID.
    preserved = purge_directory_contents(sync_dir)
    remaining_after_purge = sorted(child.name for child in sync_dir.iterdir())
    details["preserved_after_purge"] = preserved
    details["remaining_after_purge"] = remaining_after_purge
    record_state("cleanup_phase2_local_purge_state.txt", remaining_after_purge)
    if remaining_after_purge != preserved:
        return failure("Cleanup phase 2 failed: unexpected local root entries remain")

    # Phase 3: same database and same syncroot, no resync. --force authorises
    # intentional bulk deletion. The normal bidirectional client pushes it.
    phase3_command = [
        onedrive_bin, "--display-running-config", "--sync", "--force",
        "--verbose", "--syncdir", str(sync_dir), "--confdir", str(config_dir),
    ]
    problem = sync_phase("cleanup_phase3_sync", phase3_command, sync_dir, download_only=False)
    if problem:
        return failure("Cleanup phase 3 failed: " + problem)

    # Phase 4: the only permitted local entries are the seed roots we retained.
    remaining_after_sync = sorted(child.name for child in sync_dir.iterdir())
    details["remaining_after_sync"] = remaining_after_sync
    record_state("cleanup_phase4_local_inventory.txt", remaining_after_sync)

    # Always run independent verification even when the deletion pass leaves
    # local survivors. Never use the deletion database or its delta checkpoint.
    # /children is a fresh live traversal, independent of the original /delta.
    # Authentication material stays under the private runner work tree.
    verify_root = config_dir.parent / f"{config_dir.name}-remote-verification"
    verify_config = verify_root / "conf"
    verify_sync_dir = verify_root / "syncroot"
    if verify_root.is_symlink():
        return failure("Unsafe remote verification directory")
    reset_directory(verify_root)
    ensure_directory(verify_config)
    ensure_directory(verify_sync_dir)
    for name in ("config", "refresh_token"):
        source = config_dir / name
        if not source.is_file():
            return failure(f"Remote verification cannot locate {name}")
        shutil.copy2(source, verify_config / name)
    with (verify_config / "config").open("a", encoding="utf-8") as fp:
        fp.write('\nforce_children_scan = "true"\n')

    phase5_command = [
        onedrive_bin, "--display-running-config", "--sync", "--download-only",
        "--verbose", "--resync", "--resync-auth", "--syncdir", str(verify_sync_dir),
        "--confdir", str(verify_config),
    ]
    problem = sync_phase("cleanup_phase5_remote_verify", phase5_command, verify_sync_dir,
                         download_only=True, force_children=True)
    if problem:
        return failure("Cleanup phase 5 failed: " + problem)
    remaining_remote = sorted(child.name for child in verify_sync_dir.iterdir())
    details["remaining_remote"] = remaining_remote
    record_state("cleanup_phase5_remote_root_inventory.txt", remaining_remote)

    # An empty materialised tree alone is NOT proof of emptiness: the client
    # can omit unsupported or excluded items. Reject reported omissions even
    # when the sync process returned zero and the local tree is empty.
    verify_output = (
        (log_dir / "cleanup_phase5_remote_verify_stdout.log").read_text(encoding="utf-8")
        + "\n" + (log_dir / "cleanup_phase5_remote_verify_stderr.log").read_text(encoding="utf-8")
    )
    # The client logs each raw root /children page count BEFORE filtering or
    # materialising any objects. Sum *all* pages. A missing count is not zero,
    # and an unsupported item cannot disappear from this server-side count.
    page_counts = [int(count) for count in re.findall(
        r"^Adding (\d+) OneDrive items for processing from the OneDrive 'root' Folder[ \t]*$",
        verify_output, re.MULTILINE)]
    details["remote_root_page_counts"] = page_counts
    if not page_counts:
        return failure("Remote verification did not report a live account-root listing")
    details["remote_root_child_count"] = sum(page_counts)
    omissions = [line for line in verify_output.splitlines()
                 if re.search(r"Skipping (?:file|path|item) |not supported by this client|"
                              r"Ignoring OneDrive item|Generated reconciliation was incomplete|"
                              r"broken online OneDrive Shared Folder link|Excluding malformed OneDrive JSON item", line, re.IGNORECASE)]
    if omissions:
        details["remote_verification_omissions"] = omissions
        record_state("cleanup_phase5_remote_omissions.txt", omissions)
        return failure("Remote verification reported skipped, unsupported or incompletely enumerated items")
    if remaining_after_sync != preserved:
        return failure("Cleanup phase 4 failed: unexpected local root entries remain after sync")
    if sum(page_counts) != len(preserved) or remaining_remote != preserved:
        return failure("Remote root listing found undeleted content or a missing protected seed root")

    details["active_remote_root_verified"] = True
    return True, "", artifacts, details


def default_onedrive_config_dir_from_env() -> Path:
    xdg_config_home = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg_config_home:
        return Path(xdg_config_home) / "onedrive"

    home = os.environ.get("HOME", "").strip()
    if not home:
        raise RuntimeError("Neither XDG_CONFIG_HOME nor HOME is set")

    return Path(home) / ".config" / "onedrive"


def get_optional_base_config_text() -> str:
    """
    Return the optional base config content used to seed SharePoint-specific
    configuration such as drive_id. For personal/business testing this returns
    an empty string.
    """
    base_config_path = default_onedrive_config_dir_from_env() / "config.sharepoint"
    if not base_config_path.is_file():
        return ""

    text = base_config_path.read_text(encoding="utf-8")
    if text and not text.endswith("\n"):
        text += "\n"
    return text


def write_onedrive_config(path: Path, content: str) -> None:
    """
    Write a test config file, automatically prepending any optional base config
    such as SharePoint drive_id settings from config.sharepoint.
    """
    base_config_text = get_optional_base_config_text()
    write_text_file(path, base_config_text + content)


def compute_quickxor_hash_bytes(data: bytes) -> str:
    """
    Compute Microsoft QuickXorHash and return the same base64 string style used
    by the OneDrive client for .config.hash and .sync_list.hash files.

    The same hash is used for configuration and real payload integrity checks.
    Fold repeated 160-byte periods before applying their bit rotations.
    """
    width_bits = 160
    shift = 11
    cell_count = width_bits // 8
    out = [0] * cell_count

    # The destination bit index repeats every 160 input bytes because the
    # hash width is 160 bits and the rotation is 11 bits per input byte. XOR
    # is associative and commutes with rotation, so combine each periodic
    # column first. This preserves the exact hash while avoiding a Python
    # bit-index calculation and two byte updates for every payload byte.
    for i in range(min(len(data), width_bits)):
        value = reduce(xor, data[i::width_bits], 0)
        bit_index = (i * shift) % width_bits
        byte_index = bit_index // 8
        bit_offset = bit_index % 8

        out[byte_index] ^= (value << bit_offset) & 0xFF
        if bit_offset > 0:
            out[(byte_index + 1) % cell_count] ^= (value >> (8 - bit_offset)) & 0xFF

    length = len(data)
    for i in range(8):
        out[cell_count - 8 + i] ^= (length >> (8 * i)) & 0xFF

    return base64.b64encode(bytes(out)).decode("ascii")


def compute_quickxor_hash_file(path: Path) -> str:
    return compute_quickxor_hash_bytes(path.read_bytes())

