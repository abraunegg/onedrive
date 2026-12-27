"""Focused real-client document replacement/mtime scenarios for #4008.

Compatible extensions share subject/verifier runs; each retains independent
content, identity and operation validation. Debug reruns isolate failed IDs.
No direct OAuth handling, simulated service response or production-code changes.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import time
import zipfile
from xml.etree.ElementTree import ParseError
from contextlib import closing
from pathlib import Path

from framework.context import E2EContext
from framework.document_fixture import (
    DOCUMENT_TYPES, MARKUP_TYPES, SMALL, LARGE, MULTI, REVISION_0, REVISION_1,
    create_document, logical_fingerprint, mutate_document, sha256,
)
from framework.manifest import build_typed_manifest, snapshot_tree
from framework.utils import command_to_string, reset_directory, write_text_file
from framework.timing import record_command

MIB = 1024 * 1024
# Compatible scenarios retain independent per-file assertions, but sharing a
# six-file client lifecycle avoids repeatedly downloading the same account
# topology.  The batch contract is unchanged: every scenario still receives
# its own fixture, upload evidence, identity check, final verification and
# result entry.
DOCUMENT_BATCH_SIZE = 6
SMALL_DOCUMENT_BATCH_SIZE = 6
SESSION_MARKER = "Upload session URL expires at (UTC):"
ADOPT_MARKER = "Adopted replacement upload session after 404; restarting from offset: 0"
SCENARIO_ERRORS = (ValueError, OSError, sqlite3.Error, RuntimeError, zipfile.BadZipFile, ParseError, KeyError)


def replacement_guid_continuity(output: str) -> bool:
    """Validate each observed adoption against subsequent fragment PUTs.

    Repeated PUTs on the same session are valid; a new GUID must follow an
    adoption, not merely appear at a fixed index in the request list.
    """
    current = None
    awaiting_replacement = False
    adopted = False
    for line in output.splitlines():
        if ADOPT_MARKER in line:
            if current is None or awaiting_replacement:
                return False
            awaiting_replacement = True
            continue
        if "HTTP put request to URL:" not in line:
            continue
        match = re.search(r"uploadSession\?guid='([^']+)'", line)
        if not match:
            continue
        guid = match.group(1)
        if awaiting_replacement:
            if guid == current:
                return False
            adopted = True
            awaiting_replacement = False
        elif current is not None and guid != current:
            return False
        current = guid
    return adopted and not awaiting_replacement


def replacement_scenarios():
    # Retain the legacy controls and apply the same six replacement modes to
    # each genuine fixture type, including older local timestamps.
    for kind in DOCUMENT_TYPES:
        for mode, size, forced, older in (
            ("S", SMALL, False, False),
            ("SO", SMALL, False, True),
            ("F", SMALL, True, False),
            ("FO", SMALL, True, True),
            ("L", LARGE, False, False),
            ("O", LARGE, False, True),
        ):
            yield f"OR-{kind.upper()}-{mode}", kind, size, forced, older


def mtime_scenarios():
    for kind in DOCUMENT_TYPES:
        for mode, size, forced in (("S", SMALL, False), ("F", SMALL, True), ("L", LARGE, False)):
            yield f"MT-{kind.upper()}-{mode}", kind, size, forced


def multifragment_scenarios():
    for kind in DOCUMENT_TYPES:
        yield f"RT-0004-{kind.upper()}", kind


def _tracked(conf: Path, filename: str) -> dict[str, str]:
    database = conf / "items.sqlite3"
    with closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("SQLite integrity_check failed")
        rows = db.execute("SELECT driveId, id, eTag, syncStatus FROM item WHERE name = ? AND type = 'file'", (filename,)).fetchall()
    if len(rows) != 1 or not all(rows[0][:3]) or rows[0][3] != "Y":
        raise ValueError(f"Expected one synchronised file record for {filename}: {rows!r}")
    return dict(zip(("driveId", "id", "eTag", "syncStatus"), rows[0]))


def _identity(record):
    return record["driveId"], record["id"]


def _assert_size(path: Path, target: int) -> None:
    size = path.stat().st_size
    if target == SMALL and not 0 < size < 4 * MIB:
        raise ValueError(f"Small fixture crossed simple-upload boundary: {size}")
    if target == LARGE and not 4 * MIB < size < 10 * MIB:
        raise ValueError(f"Large fixture must be >4 MiB and <10 MiB: {size}")
    if target == MULTI and size <= 20 * MIB:
        raise ValueError(f"Multi-fragment fixture must exceed two 10 MiB fragments: {size}")


def _describe(path: Path, kind: str, revision: str) -> dict[str, object]:
    result = {"size": path.stat().st_size, "mtime": int(path.stat().st_mtime),
              "sha256": sha256(path), "logical_sha256": logical_fingerprint(path, kind, revision)}
    if kind in MARKUP_TYPES:
        # Diagnostic, not an assertion that every tenant must demote metadata.
        result["mso_last_modified_metadata_present"] = (
            b"mso:lastmodifieddatetime_client" in path.read_bytes().lower()
        )
    return result


def run_document_scenario(context: E2EContext, case_id: str, scenario_id: str, kind: str,
                          target: int, forced: bool, work_dir: Path, log_dir: Path,
                          state_dir: Path, artifacts: list[str], *, older: bool = False,
                          mtime_only: bool = False, multifragment: bool = False
                          ) -> tuple[bool, str, dict[str, object]]:
    work = work_dir / scenario_id
    logs = log_dir / scenario_id
    state = state_dir / scenario_id
    for directory in (work, logs, state):
        reset_directory(directory)
    root = f"ZZ_E2E_TC{case_id}_{scenario_id}_{context.run_id}_{os.getpid()}"
    filename = f"report.{kind}"
    relative = f"{root}/{filename}"
    local_root = work / "syncroot"
    local = local_root / relative
    main_conf = work / "conf-main"
    metadata = state / "metadata.json"
    artifacts.append(str(metadata))
    expected_manifest = sorted([root + "/", relative])
    session_expected = forced or target != SMALL
    details: dict[str, object] = {
        "scenario_id": scenario_id, "kind": kind, "root_name": root,
        "forced_session_upload": forced, "expected_session_upload": session_expected,
        "target_size": target, "mtime_only": mtime_only, "older_mtime": older,
        "multifragment": multifragment, "version_history": "NOT MEASURED (no existing authenticated version-list interface in harness)",
    }

    def configure(conf: Path, syncroot: Path, force: bool = False):
        syncroot.mkdir(parents=True, exist_ok=True)
        # prepare_minimal_config_dir retains config.sharepoint / drive_id and
        # keeps credentials under work_root, not the artifact directories.
        context.prepare_minimal_config_dir(conf, f'sync_dir = "{syncroot}"\n'
            f'force_session_upload = "{str(force).lower()}"\n'
            'file_fragment_size = "10"\ncreate_new_file_version = "false"\n'
            'disable_upload_validation = "false"\ndisable_download_validation = "false"\n'
            'bypass_data_preservation = "false"\n')
        context.validate_generated_config_dir(conf)

    def phase(label: str, conf: Path, *, fresh: bool = False, download: bool = False, debug: bool = False, timeout: float = 1200):
        command = [context.onedrive_bin, "--display-running-config", "--sync", "--verbose"]
        if debug:
            command.append("--verbose")
        if download:
            command.append("--download-only")
        if fresh:
            command.extend(["--resync", "--resync-auth"])
        command.extend(["--single-directory", root, "--confdir", str(conf)])
        context.log(f"Executing Test Case {case_id} {scenario_id} {label}: {command_to_string(command)}")
        started = time.monotonic()
        try:
            result = subprocess.run(command, cwd=context.repo_root, capture_output=True,
                                    text=True, encoding="utf-8", errors="replace", timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            def decoded(value):
                return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else (value or "")
            result = subprocess.CompletedProcess(command, 124, decoded(exc.stdout),
                                                 decoded(exc.stderr) + f"\nPhase timed out after {timeout:g} seconds")
        record_command(command, time.monotonic() - started, result, label=label)
        for suffix, data in (("stdout", result.stdout), ("stderr", result.stderr)):
            path = logs / f"{label}_{suffix}.log"
            write_text_file(path, data)
            artifacts.append(str(path))
        output = result.stdout + "\n" + result.stderr
        details[label + "_returncode"] = result.returncode
        details[label + "_404"] = "itemNotFound" in output and "The upload session was not found" in output
        details[label + "_safeBackup"] = "safeBackup" in output
        details[label + "_session_observed"] = SESSION_MARKER in output
        if result.returncode != 0 or " ... failed!" in output or "Failed to upload:" in output:
            raise ValueError(f"{label} failed (exit {result.returncode}); inspect phase logs")
        return output

    def manifest_check(syncroot: Path, label: str):
        manifest = build_typed_manifest(syncroot)
        details[label + "_manifest"] = manifest
        if manifest != expected_manifest:
            raise ValueError(f"{label} unexpected manifest (including possible safeBackup): {manifest!r}")

    def verify(label: str, revision: str, expected: dict[str, object], *, timeout: float = 1200):
        verify_root = work / (label + "-root")
        conf = work / (label + "-conf")
        configure(conf, verify_root)
        phase(label, conf, fresh=True, download=True, timeout=timeout)
        manifest_check(verify_root, label)
        observed = _describe(verify_root / relative, kind, revision)
        record = _tracked(conf, filename)
        details[label + "_file"] = observed
        details[label + "_db"] = record
        if observed["logical_sha256"] != expected["logical_sha256"]:
            raise ValueError(f"{label} remote logical payload differs from expected revision")
        return observed, record

    def assert_metadata_only(label, output, before):
        if any(marker in output for marker in ("Uploading modified file:", "Uploading new file:",
                "Downloading file:", "correcting online timestamp", "safeBackup", SESSION_MARKER,
                "Deleting ", "Moving ", "Renaming ")):
            raise ValueError(f"{label} performed unexpected transfer or filesystem operation")
        if snapshot_tree(local_root) != before or list(main_conf.glob("session_upload*")):
            raise ValueError(f"{label} changed local payload or left upload-session state")

    def converge_metadata(label, revision, expected, subject, remote_file, remote_db, *, before=None, deadline=None):
        # Only an eTag mismatch with identical content, timestamp and identity
        # is eligible for reconciliation. Never retry a content operation.
        if deadline is None:
            deadline = time.monotonic() + 90
        local_file = _describe(local, kind, revision)
        if before is None:
            before = snapshot_tree(local_root)
        def remaining():
            budget = deadline - time.monotonic()
            if budget <= 0:
                raise ValueError(f"{label} metadata convergence timed out")
            return budget
        identity = _identity(subject)
        for attempt in range(4):
            remaining()
            if _identity(subject) != identity or _identity(remote_db) != identity:
                raise ValueError(f"{label} changed DriveItem identity")
            if any(local_file[key] != remote_file[key] for key in ("size", "sha256", "mtime", "logical_sha256")):
                raise ValueError(f"{label} canonical local and online payload/timestamp differ")
            if subject == remote_db:
                return subject, remote_file, remote_db
            if attempt == 3:
                break
            time.sleep(min(5, remaining()))
            step = f"{label}_reconcile_{attempt + 1}"
            result = phase(step, main_conf, timeout=remaining())
            assert_metadata_only(step, result, before)
            subject = _tracked(main_conf, filename)
            remote_file, remote_db = verify(step + "_verify", revision, expected, timeout=remaining())
            remaining()
        raise ValueError(f"{label} eTag did not converge after three reconciliation attempts")

    try:
        configure(main_conf, local_root, forced)
        create_document(local, kind, f"{context.run_id}:{scenario_id}", target)
        _assert_size(local, target)
        # Give the test a meaningful, non-current local timestamp. Session
        # uploads must preserve it; simple uploads may use server timestamps.
        seed_time = int(time.time()) - 120
        os.utime(local, (seed_time, seed_time))
        original = _describe(local, kind, REVISION_0)
        details["generated"] = original
        seed_output = phase("seed", main_conf, fresh=True, debug=True)
        if (SESSION_MARKER in seed_output) != session_expected:
            raise ValueError("Seed did not exercise expected simple/session upload route")
        # Allow asynchronous Microsoft metadata/enrichment to settle before
        # establishing a known tracked baseline. No resync after initial seed.
        time.sleep(3)
        phase("settle", main_conf)
        manifest_check(local_root, "baseline")
        _assert_size(local, target)
        baseline = _describe(local, kind, REVISION_0)
        details["baseline"] = baseline
        details["seed_bytes_changed_by_service"] = baseline["sha256"] != original["sha256"]
        if baseline["logical_sha256"] != original["logical_sha256"]:
            raise ValueError("Initial upload/enrichment changed the visible document payload")
        baseline_db = _tracked(main_conf, filename)
        details["baseline_db"] = baseline_db
        online_baseline, remote_baseline_db = verify("verify_baseline", REVISION_0, original)
        if baseline_db != remote_baseline_db:
            baseline_db, online_baseline, remote_baseline_db = converge_metadata(
                "baseline", REVISION_0, original, baseline_db, online_baseline, remote_baseline_db)
            details["baseline_db"] = baseline_db
        if baseline["sha256"] != online_baseline["sha256"]:
            raise ValueError("Pre-mutation canonical local and online bytes differ")
        if session_expected and abs(online_baseline["mtime"] - seed_time) > 2:
            raise ValueError("Session seed did not preserve local timestamp")

        if not mtime_only:
            mutate_document(local, kind)
        revision = REVISION_0 if mtime_only else REVISION_1
        requested_mtime = int(baseline["mtime"]) + (-60 if older else 60)
        # Future timestamps can cause unrelated clock-skew handling. Establish
        # a newer time relative to baseline without moving beyond wall time.
        if not older:
            if requested_mtime > int(time.time()):
                time.sleep(max(0, int(baseline["mtime"]) + 2 - time.time()))
            requested_mtime = min(requested_mtime, int(time.time()))
            if requested_mtime <= int(baseline["mtime"]):
                raise ValueError("Unable to establish a newer local mtime")
        os.utime(local, (requested_mtime, requested_mtime))
        _assert_size(local, target)
        intended = _describe(local, kind, revision)
        details["intended"] = intended
        if (intended["sha256"] == baseline["sha256"]) != mtime_only:
            raise ValueError("Fixture mutation did not match intended content/mtime-only operation")
        output = phase("modify", main_conf, debug=True)
        if mtime_only:
            if "The last modified timestamp has changed however the file content has not changed" not in output or "The local item has the same hash value as the item online" not in output:
                raise ValueError("Timestamp-only operation did not exercise same-content reconciliation")
            if f"Uploading modified file: {relative}" in output or SESSION_MARKER in output:
                raise ValueError("Timestamp-only operation uploaded content")
        else:
            if f"Uploading modified file: {relative} ... done" not in output:
                raise ValueError("Modified-file upload did not report success")
            if (SESSION_MARKER in output) != session_expected:
                raise ValueError("Modified upload did not exercise expected simple/session route")
            if older and "Online eTag matches database eTag; treating as local modification despite older local timestamp" not in output:
                raise ValueError("Older-mtime replacement did not exercise unchanged-eTag guard")
            if "nameAlreadyExists" in output:
                raise ValueError("Upload hit nameAlreadyExists after session handling")
        if "safeBackup" in output:
            raise ValueError("Unexpected safeBackup reported during local-only operation")
        if details["modify_404"] and ADOPT_MARKER not in output:
            raise ValueError("Observed upload-session 404 without successful replacement-session adoption")
        if multifragment:
            fragments = [(int(index), int(total)) for index, total in
                         re.findall(r"\bFragment: (\d+) of (\d+)\b", output)]
            details["modify_fragment_sequence"] = fragments
            expected_fragments = (int(intended["size"]) + 10 * MIB - 1) // (10 * MIB)
            if expected_fragments < 3 or not set(range(1, expected_fragments + 1)).issubset(
                index for index, total in fragments if total == expected_fragments
            ):
                raise ValueError("Modified upload did not exercise all expected fragments")
        if multifragment and details["modify_404"]:
            guids = re.findall(r"uploadSession\?guid='([^']+)'", "\n".join(
                line for line in output.splitlines() if "HTTP put request to URL:" in line))
            details["replacement_guid_count"] = len(guids)
            details["replacement_guid_continuity"] = replacement_guid_continuity(output)
            if context.e2e_target == "sharepoint" or guids:
                if not details["replacement_guid_continuity"]:
                    raise ValueError("Observed session 404 did not recover using a consistent replacement GUID")
            else:
                # Non-SharePoint upload URLs may not expose a GUID in this form.
                details["replacement_guid_continuity"] = "NOT OBSERVABLE"
        details["session_recovery"] = "OBSERVED" if details["modify_404"] else "NOT EXERCISED"
        if list(main_conf.glob("session_upload*")):
            raise ValueError("Successful sync left stale upload-session state")
        manifest_check(local_root, "after_modify")
        after = _describe(local, kind, revision)
        details["after_modify"] = after
        if after["logical_sha256"] != intended["logical_sha256"]:
            raise ValueError("Canonical local document lost intended revision or visible content")
        # A metadata-only PATCH can enrich an HTML/Office file. Permit one
        # reconciliation to apply service-added metadata, never a new upload.
        settle_output = phase("settle_final", main_conf)
        if "Uploading modified file:" in settle_output or "Uploading new file:" in settle_output or "safeBackup" in settle_output:
            raise ValueError("Final reconciliation unexpectedly uploaded or preserved a file")
        manifest_check(local_root, "settle_final")
        settled = _describe(local, kind, revision)
        final, final_db = verify("verify_final", revision, intended)
        if _identity(final_db) != _identity(baseline_db):
            raise ValueError("Replacement changed online DriveItem identity")
        if not mtime_only and final_db["eTag"] == baseline_db["eTag"]:
            raise ValueError("Content replacement did not advance online eTag")
        timestamp_deferred = (context.e2e_target == "sharepoint" and session_expected
                              and not mtime_only and kind not in ("txt", "csv"))
        details["modified_session_timestamp_deferred"] = timestamp_deferred
        if session_expected and not timestamp_deferred and abs(final["mtime"] - requested_mtime) > 2:
            raise ValueError("Session-upload timestamp was not preserved")
        if mtime_only and not session_expected:
            # Match established TC0037 simple-upload behaviour: the timestamp
            # must advance, but need not equal the exact local touch timestamp.
            if final["mtime"] <= online_baseline["mtime"] or "correcting online timestamp" not in output:
                raise ValueError("Simple-upload timestamp-only correction did not advance online timestamp")
        details["replacement_bytes_changed_by_service"] = final["sha256"] != intended["sha256"]
        if settled["mtime"] != final["mtime"]:
            raise ValueError("Local and independently verified online timestamps did not converge")
        if settled["logical_sha256"] != intended["logical_sha256"] or settled["sha256"] != final["sha256"]:
            raise ValueError("Local and independently verified canonical online bytes did not converge")
        subject_db = _tracked(main_conf, filename)
        details["final_subject_db"] = subject_db
        if subject_db != final_db:
            subject_db, final, final_db = converge_metadata(
                "final", revision, intended, subject_db, final, final_db)
            details["final_subject_db"] = subject_db
            if not mtime_only and final_db["eTag"] == baseline_db["eTag"]:
                raise ValueError("Content replacement did not advance online eTag")
        before_noop = snapshot_tree(local_root)
        noop_output = phase("noop", main_conf)
        if any(marker in noop_output for marker in ("Uploading modified file:", "Uploading new file:", "Downloading file:", "correcting online timestamp", "safeBackup")):
            raise ValueError("Unchanged sync performed unexpected transfer or timestamp correction")
        if snapshot_tree(local_root) != before_noop:
            raise ValueError("Unchanged sync modified the local payload tree")
        noop_db = _tracked(main_conf, filename)
        if _identity(noop_db) != _identity(subject_db):
            raise ValueError("Unchanged sync altered tracked item identity")
        if noop_db != subject_db:
            assert_metadata_only("noop", noop_output, before_noop)
            deadline = time.monotonic() + 90
            remote_noop, remote_noop_db = verify("verify_noop", revision, intended, timeout=90)
            noop_db, _, _ = converge_metadata(
                "noop", revision, intended, noop_db, remote_noop, remote_noop_db, before=before_noop, deadline=deadline)
            details["noop_subject_db"] = noop_db
            if not mtime_only and noop_db["eTag"] == baseline_db["eTag"]:
                raise ValueError("Content replacement did not advance online eTag")
        details["convergence"] = True
        return True, f"{scenario_id} passed", details
    except SCENARIO_ERRORS as exc:
        details["failure"] = str(exc)
        # Preserve evidence on a failure, including the #4008 safeBackup case.
        # An independent read-only verifier is useful only after a successful
        # baseline; never retry a failed content upload or alter the result.
        try:
            if local_root.is_dir():
                details["failure_local_tree"] = snapshot_tree(local_root)
            if (main_conf / "items.sqlite3").is_file():
                try:
                    details["failure_tracked_record"] = _tracked(main_conf, filename)
                except SCENARIO_ERRORS as db_exc:
                    details["failure_tracked_record_error"] = str(db_exc)
            details["failure_resumable_state_count"] = len(list(main_conf.glob("session_upload*")))
            if "baseline_db" in details and "modify_returncode" in details:
                failure_root = work / "failure-verify-root"
                failure_conf = work / "failure-verify-conf"
                configure(failure_conf, failure_root)
                phase("verify_failure", failure_conf, fresh=True, download=True)
                details["failure_remote_tree"] = snapshot_tree(failure_root)
                details["failure_remote_record"] = _tracked(failure_conf, filename)
                remote_file = failure_root / relative
                for candidate in (REVISION_0, REVISION_1):
                    try:
                        details["failure_remote_revision"] = candidate
                        details["failure_remote_file"] = _describe(remote_file, kind, candidate)
                        break
                    except SCENARIO_ERRORS:
                        details["failure_remote_revision"] = "UNRECOGNISED"
        except SCENARIO_ERRORS as evidence_error:
            details["failure_evidence_error"] = str(evidence_error)
        return False, f"{scenario_id}: {exc}", details
    finally:
        write_text_file(metadata, json.dumps(details, indent=2, sort_keys=True) + "\n")

def _upload_blocks(output: str, relatives: set[str], *, modified: bool) -> dict[str, str]:
    """Associate session/fragment diagnostics with one completed upload worker.

    Batch subjects use threads=1: the client awaits each single-worker chunk.
    Never infer individual upload success from a suite-wide marker count.
    """
    blocks = {}
    current = None
    lines = []
    path_marker = "uploadChangedLocalFileToOneDrive: " if modified else "fileToUpload: "
    operation = "modified" if modified else "new"
    for line in output.splitlines():
        match = re.search(r"Upload Thread \d+ (Starting|Finished):", line)
        if match and match.group(1) == "Starting":
            if current is not None:
                raise ValueError("Overlapping upload workers; cannot attribute file-level evidence")
            current, lines = "", []
        elif current is not None:
            lines.append(line)
            if path_marker in line:
                path = line.split(path_marker, 1)[1].strip()
                if path in relatives:
                    if current and current != path:
                        raise ValueError("Multiple fixture paths in one upload worker")
                    current = path
            if match and match.group(1) == "Finished":
                if not current:
                    raise ValueError("Upload worker has no attributable fixture path")
                block = "\n".join(lines)
                if current in blocks or f"Uploading {operation} file: {current} ... done" not in block:
                    raise ValueError(f"{current}: missing or duplicate successful upload worker")
                blocks[current] = block
                current = None
    if current is not None or set(blocks) != relatives:
        raise ValueError(f"Incomplete attributable {operation} upload evidence: {sorted(relatives - set(blocks))}")
    for marker in (SESSION_MARKER, ADOPT_MARKER, "The upload session was not found"):
        if output.count(marker) != sum(block.count(marker) for block in blocks.values()):
            raise ValueError(f"Unattributed upload diagnostic: {marker}")
    return blocks


def _mtime_blocks(output: str, relatives: set[str]) -> dict[str, str]:
    # The database consistency check emits the path before the same-content
    # and timestamp correction diagnostics. Require both for each fixture.
    blocks = {}
    path = None
    lines = []
    for line in output.splitlines():
        if "Local file time discrepancy detected: " in line or "Processing: " in line:
            if path in relatives:
                if path in blocks:
                    raise ValueError(f"{path}: repeated timestamp discrepancy")
                blocks[path] = "\n".join(lines)
            path = (line.split("Local file time discrepancy detected: ", 1)[1].strip()
                    if "Local file time discrepancy detected: " in line else None)
            lines = []
        else:
            lines.append(line)
    if path in relatives:
        if path in blocks:
            raise ValueError(f"{path}: repeated timestamp discrepancy")
        blocks[path] = "\n".join(lines)
    if set(blocks) != relatives:
        raise ValueError(f"Missing attributable timestamp evidence: {sorted(relatives - set(blocks))}")
    return blocks


def document_scenario_batches(context: E2EContext, case_id: str, scenarios):
    """Select original IDs, then group only identical runtime contracts."""
    groups = {}
    for scenario_id, kind, target, forced, older in scenarios:
        if context.should_run_scenario(case_id, scenario_id):
            # Debug/explicit single-ID reruns keep the original independently
            # configured, default-thread lifecycle and diagnostics unchanged.
            key = (target, forced, older, scenario_id if context.debug_enabled else "")
            groups.setdefault(key, []).append((scenario_id, kind))
    for (target, forced, older, _), members in groups.items():
        # Small simple-upload fixtures can share more client initialisations.
        # Keep the original bound for forced session, large and multifragment
        # cohorts, so expensive transfers retain their original deadlines.
        batch_size = SMALL_DOCUMENT_BATCH_SIZE if target == SMALL and not forced else DOCUMENT_BATCH_SIZE
        for offset in range(0, len(members), batch_size):
            yield target, forced, older, members[offset:offset + batch_size]


def run_document_scenarios(context: E2EContext, case_id: str, scenarios,
                           work_dir: Path, log_dir: Path, state_dir: Path,
                           *, mtime_only: bool = False, multifragment: bool = False):
    """Run compatible cohorts, retaining singleton debug reruns.

    Input rows are (scenario_id, kind, target, forced, older). Each selected ID
    is reported exactly once. A group failure never becomes a primary PASS
    through a retry; the existing debug gate can isolate the affected IDs.
    """
    for target, forced, older, batch in document_scenario_batches(context, case_id, scenarios):
        if len(batch) == 1:
            scenario_id, kind = batch[0]
            artifacts = []
            passed, message, details = run_document_scenario(
                context, case_id, scenario_id, kind, target, forced, work_dir,
                log_dir, state_dir, artifacts, older=older, mtime_only=mtime_only,
                multifragment=multifragment)
            yield scenario_id, kind, passed, message, artifacts, details
        else:
            yield from _run_document_batch(
                context, case_id, batch, target, forced, older, work_dir, log_dir,
                state_dir, mtime_only=mtime_only, multifragment=multifragment)


def _run_document_batch(context, case_id, members, target, forced, older,
                        work_dir, log_dir, state_dir, *, mtime_only, multifragment):
    # Only variants of identical size class, transfer mode, timestamp direction
    # and operation share phases. All fixture paths remain uniquely attributable.
    cohort = "batch-" + members[0][0]
    work, logs, state = (directory / cohort for directory in (work_dir, log_dir, state_dir))
    for directory in (work, logs, state):
        reset_directory(directory)
    root = f"ZZ_E2E_TC{case_id}_{cohort}_{context.run_id}_{os.getpid()}"
    local_root, main_conf = work / "syncroot", work / "conf-main"
    revision = REVISION_0 if mtime_only else REVISION_1
    session_expected = forced or target != SMALL
    paths = {sid: f"{root}/report.{kind}" for sid, kind in members}
    if len(set(paths.values())) != len(members):
        raise ValueError("Duplicate fixture path in document batch")
    relatives = set(paths.values())
    expected_manifest = sorted([root + "/", *relatives])
    details = {sid: {
        "scenario_id": sid, "kind": kind, "root_name": root, "batch": cohort,
        "batch_members": [member[0] for member in members], "relative_path": paths[sid],
        "forced_session_upload": forced, "expected_session_upload": session_expected,
        "target_size": target, "mtime_only": mtime_only, "older_mtime": older,
        "multifragment": multifragment, "threads": 1,
        "version_history": "NOT MEASURED (no existing authenticated version-list interface in harness)",
    } for sid, kind in members}
    artifacts = []
    active_phase = "setup"

    def configure(conf, syncroot, force=False):
        syncroot.mkdir(parents=True, exist_ok=True)
        context.prepare_minimal_config_dir(conf, f'sync_dir = "{syncroot}"\n'
            f'force_session_upload = "{str(force).lower()}"\n'
            'threads = "1"\nfile_fragment_size = "10"\ncreate_new_file_version = "false"\n'
            'disable_upload_validation = "false"\ndisable_download_validation = "false"\n'
            'bypass_data_preservation = "false"\n')
        context.validate_generated_config_dir(conf)

    def phase(label, conf, *, fresh=False, download=False, debug=False, timeout=1200):
        nonlocal active_phase
        active_phase = label
        command = [context.onedrive_bin, "--display-running-config", "--sync", "--verbose"]
        if debug:
            command.append("--verbose")
        if download:
            command.append("--download-only")
        if fresh:
            command.extend(["--resync", "--resync-auth"])
        command.extend(["--single-directory", root, "--confdir", str(conf)])
        context.log(f"Executing Test Case {case_id} {cohort} {label}: {command_to_string(command)}")
        started = time.monotonic()
        try:
            result = subprocess.run(command, cwd=context.repo_root, capture_output=True,
                                    text=True, encoding="utf-8", errors="replace", timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            def decoded(value):
                return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else (value or "")
            result = subprocess.CompletedProcess(command, 124, decoded(exc.stdout),
                                                 decoded(exc.stderr) + f"\nPhase timed out after {timeout:g} seconds")
        record_command(command, time.monotonic() - started, result, label=label)
        for suffix, data in (("stdout", result.stdout), ("stderr", result.stderr)):
            path = logs / f"{label}_{suffix}.log"
            write_text_file(path, data)
            artifacts.append(str(path))
        output = result.stdout + "\n" + result.stderr
        for entry in details.values():
            entry[label + "_returncode"] = result.returncode
            entry[label + "_safeBackup"] = "safeBackup" in output
        if result.returncode != 0 or " ... failed!" in output or "Failed to upload:" in output:
            raise ValueError(f"{label} failed (exit {result.returncode}); inspect batch logs")
        return output

    def manifest_check(syncroot, label):
        manifest = build_typed_manifest(syncroot)
        for entry in details.values():
            entry[label + "_manifest"] = manifest
        if manifest != expected_manifest:
            raise ValueError(f"{label} unexpected manifest (including possible safeBackup): {manifest!r}")

    def each(label, callback):
        nonlocal active_phase
        active_phase = label
        # Evaluate every file at a completed phase rather than stopping at the
        # first extension. Any failed precondition blocks later shared phases.
        errors = []
        for sid, kind in members:
            try:
                callback(sid, kind, details[sid], local_root / paths[sid])
            except SCENARIO_ERRORS as exc:
                details[sid]["failure"] = f"{label}: {exc}"
                errors.append(f"{sid}: {exc}")
        if errors:
            raise ValueError(f"{label}: " + "; ".join(errors))

    def verify(label, rev, expected_key, *, timeout=1200):
        verify_root, conf = work / (label + "-root"), work / (label + "-conf")
        configure(conf, verify_root)
        phase(label, conf, fresh=True, download=True, timeout=timeout)
        manifest_check(verify_root, label)
        def check(sid, kind, entry, local):
            observed = _describe(verify_root / paths[sid], kind, rev)
            record = _tracked(conf, local.name)
            entry[label + "_file"], entry[label + "_db"] = observed, record
            if observed["logical_sha256"] != entry[expected_key]["logical_sha256"]:
                raise ValueError("Remote logical payload differs from expected revision")
        each(label, check)
        return {sid: (details[sid][label + "_file"], details[sid][label + "_db"]) for sid, _ in members}

    def assert_metadata_only(label, output, before):
        if any(marker in output for marker in ("Uploading modified file:", "Uploading new file:",
                "Downloading file:", "correcting online timestamp", "safeBackup", SESSION_MARKER,
                "Deleting ", "Moving ", "Renaming ")):
            raise ValueError(f"{label} performed unexpected transfer or filesystem operation")
        if snapshot_tree(local_root) != before or list(main_conf.glob("session_upload*")):
            raise ValueError(f"{label} changed local payload or left upload-session state")

    def converge_metadata(label, rev, expected_key, subject, remote, *, before=None, deadline=None):
        # Same eTag-only recovery contract as the standalone scenario, with all
        # batch members independently checked before and after each reconciliation.
        if deadline is None:
            deadline = time.monotonic() + 90
        if before is None:
            before = snapshot_tree(local_root)
        identities = {sid: _identity(record) for sid, record in subject.items()}
        def remaining():
            budget = deadline - time.monotonic()
            if budget <= 0:
                raise ValueError(f"{label} metadata convergence timed out")
            return budget
        for attempt in range(4):
            remaining()
            def check(sid, kind, entry, local):
                observed = _describe(local, kind, rev)
                remote_file, remote_record = remote[sid]
                if _identity(subject[sid]) != identities[sid] or _identity(remote_record) != identities[sid]:
                    raise ValueError("Metadata reconciliation changed DriveItem identity")
                if any(observed[key] != remote_file[key] for key in ("size", "sha256", "mtime", "logical_sha256")):
                    raise ValueError("Canonical local and online payload/timestamp differ")
            each(label, check)
            if all(subject[sid] == remote[sid][1] for sid, _ in members):
                return subject, remote
            if attempt == 3:
                break
            time.sleep(min(5, remaining()))
            step = f"{label}_reconcile_{attempt + 1}"
            output = phase(step, main_conf, timeout=remaining())
            assert_metadata_only(step, output, before)
            subject = {sid: _tracked(main_conf, Path(paths[sid]).name) for sid, _ in members}
            remote = verify(step + "_verify", rev, expected_key, timeout=remaining())
            remaining()
        raise ValueError(f"{label} eTag did not converge after three reconciliation attempts")

    passed = False
    failure = ""
    try:
        configure(main_conf, local_root, forced)
        seed_time = int(time.time()) - 120
        def generate(sid, kind, entry, local):
            create_document(local, kind, f"{context.run_id}:{sid}", target)
            _assert_size(local, target)
            os.utime(local, (seed_time, seed_time))
            entry["generated"] = _describe(local, kind, REVISION_0)
        each("generate", generate)
        # Establish one subject database, then verify each real new-file route.
        seed_output = phase("seed", main_conf, fresh=True, debug=True)
        blocks = _upload_blocks(seed_output, relatives, modified=False)
        def seed_check(sid, kind, entry, local):
            entry["seed_session_observed"] = SESSION_MARKER in blocks[paths[sid]]
            if entry["seed_session_observed"] != session_expected:
                raise ValueError("Seed did not exercise expected simple/session route")
        each("seed", seed_check)
        time.sleep(3)
        phase("settle", main_conf)
        manifest_check(local_root, "baseline")
        def baseline_check(sid, kind, entry, local):
            _assert_size(local, target)
            baseline = _describe(local, kind, REVISION_0)
            entry["baseline"] = baseline
            entry["seed_bytes_changed_by_service"] = baseline["sha256"] != entry["generated"]["sha256"]
            if baseline["logical_sha256"] != entry["generated"]["logical_sha256"]:
                raise ValueError("Initial upload/enrichment changed visible document payload")
            entry["baseline_db"] = _tracked(main_conf, local.name)
        each("baseline", baseline_check)
        remote = verify("verify_baseline", REVISION_0, "generated")
        baseline_db = {sid: details[sid]["baseline_db"] for sid, _ in members}
        if len({_identity(record) for record in baseline_db.values()}) != len(members):
            raise ValueError("Distinct document fixtures share a tracked DriveItem identity")
        if any(baseline_db[sid] != remote[sid][1] for sid, _ in members):
            baseline_db, remote = converge_metadata("baseline", REVISION_0, "generated", baseline_db, remote)
        def baseline_remote_check(sid, kind, entry, local):
            entry["baseline_db"] = baseline_db[sid]
            entry["online_baseline"] = remote[sid][0]
            if entry["baseline"]["sha256"] != remote[sid][0]["sha256"]:
                raise ValueError("Pre-mutation canonical local and online bytes differ")
            if session_expected and abs(remote[sid][0]["mtime"] - seed_time) > 2:
                raise ValueError("Session seed did not preserve local timestamp")
        each("baseline_remote", baseline_remote_check)

        def mutate(sid, kind, entry, local):
            if not mtime_only:
                mutate_document(local, kind)
            baseline = entry["baseline"]
            requested = baseline["mtime"] + (-60 if older else 60)
            if not older:
                if requested > int(time.time()):
                    time.sleep(max(0, baseline["mtime"] + 2 - time.time()))
                requested = min(requested, int(time.time()))
                if requested <= baseline["mtime"]:
                    raise ValueError("Unable to establish a newer local mtime")
            os.utime(local, (requested, requested))
            _assert_size(local, target)
            intended = _describe(local, kind, revision)
            entry["requested_mtime"], entry["intended"] = requested, intended
            if (intended["sha256"] == baseline["sha256"]) != mtime_only:
                raise ValueError("Fixture mutation did not match intended content/mtime-only operation")
        each("mutate", mutate)
        output = phase("modify", main_conf, debug=True)
        if "safeBackup" in output or "nameAlreadyExists" in output:
            raise ValueError("Unexpected safeBackup or nameAlreadyExists during local-only operation")
        if mtime_only:
            if any(marker in output for marker in ("Uploading modified file:", "Uploading new file:", SESSION_MARKER)):
                raise ValueError("Timestamp-only batch uploaded content")
            blocks = _mtime_blocks(output, relatives)
        else:
            blocks = _upload_blocks(output, relatives, modified=True)

        def modify_check(sid, kind, entry, local):
            block = blocks[paths[sid]]
            entry["modify_session_observed"] = SESSION_MARKER in block
            entry["modify_404"] = "itemNotFound" in block and "The upload session was not found" in block
            if mtime_only:
                if ("The last modified timestamp has changed however the file content has not changed" not in block
                        or "The local item has the same hash value as the item online" not in block):
                    raise ValueError("Timestamp-only operation did not exercise same-content reconciliation")
                entry["timestamp_correction_observed"] = "correcting online timestamp" in block
            else:
                if entry["modify_session_observed"] != session_expected:
                    raise ValueError("Modified upload did not exercise expected simple/session route")
                if older and f"Online eTag matches database eTag; treating as local modification despite older local timestamp: {paths[sid]}" not in block:
                    raise ValueError("Older-mtime replacement did not exercise unchanged-eTag guard")
            if entry["modify_404"] and ADOPT_MARKER not in block:
                raise ValueError("Observed session 404 without successful replacement-session adoption")
            if multifragment:
                fragments = [(int(i), int(n)) for i, n in re.findall(r"\bFragment: (\d+) of (\d+)\b", block)]
                entry["modify_fragment_sequence"] = fragments
                expected = (entry["intended"]["size"] + 10 * MIB - 1) // (10 * MIB)
                if expected < 3 or not set(range(1, expected + 1)).issubset(i for i, n in fragments if n == expected):
                    raise ValueError("Modified upload did not exercise all expected fragments")
                if entry["modify_404"]:
                    guids = re.findall(r"uploadSession\?guid='([^']+)'", "\n".join(
                        line for line in block.splitlines() if "HTTP put request to URL:" in line))
                    entry["replacement_guid_count"] = len(guids)
                    entry["replacement_guid_continuity"] = replacement_guid_continuity(block)
                    if context.e2e_target == "sharepoint" or guids:
                        if not entry["replacement_guid_continuity"]:
                            raise ValueError("Observed session 404 did not recover using a consistent replacement GUID")
                    else:
                        entry["replacement_guid_continuity"] = "NOT OBSERVABLE"
            entry["session_recovery"] = "OBSERVED" if entry["modify_404"] else "NOT EXERCISED"
            after = _describe(local, kind, revision)
            entry["after_modify"] = after
            if after["logical_sha256"] != entry["intended"]["logical_sha256"]:
                raise ValueError("Canonical local document lost intended revision or visible content")
        each("modify", modify_check)
        if list(main_conf.glob("session_upload*")):
            raise ValueError("Successful sync left stale upload-session state")
        manifest_check(local_root, "after_modify")
        settle_output = phase("settle_final", main_conf)
        if any(marker in settle_output for marker in ("Uploading modified file:", "Uploading new file:", "safeBackup")):
            raise ValueError("Final reconciliation unexpectedly uploaded or preserved a file")
        manifest_check(local_root, "settle_final")
        each("settle_final", lambda sid, kind, entry, local:
             entry.update(settled=_describe(local, kind, revision)))
        final = verify("verify_final", revision, "intended")
        subject = {}
        def final_check(sid, kind, entry, local):
            remote_file, record = final[sid]
            if _identity(record) != _identity(baseline_db[sid]):
                raise ValueError("Replacement changed online DriveItem identity")
            if not mtime_only and record["eTag"] == baseline_db[sid]["eTag"]:
                raise ValueError("Content replacement did not advance online eTag")
            deferred = context.e2e_target == "sharepoint" and session_expected and not mtime_only and kind not in ("txt", "csv")
            entry["modified_session_timestamp_deferred"] = deferred
            if session_expected and not deferred and abs(remote_file["mtime"] - entry["requested_mtime"]) > 2:
                raise ValueError("Session-upload timestamp was not preserved")
            if mtime_only and not session_expected:
                if remote_file["mtime"] <= entry["online_baseline"]["mtime"] or not entry["timestamp_correction_observed"]:
                    raise ValueError("Simple-upload timestamp-only correction did not advance online timestamp")
            entry["replacement_bytes_changed_by_service"] = remote_file["sha256"] != entry["intended"]["sha256"]
            settled = entry["settled"]
            if settled["mtime"] != remote_file["mtime"]:
                raise ValueError("Local and independently verified online timestamps did not converge")
            if settled["logical_sha256"] != entry["intended"]["logical_sha256"] or settled["sha256"] != remote_file["sha256"]:
                raise ValueError("Local and independently verified canonical online bytes did not converge")
            subject[sid] = _tracked(main_conf, local.name)
        each("final", final_check)
        if any(subject[sid] != final[sid][1] for sid, _ in members):
            subject, final = converge_metadata("final", revision, "intended", subject, final)
        def final_identity_check(sid, kind, entry, local):
            entry["final_subject_db"] = subject[sid]
            if not mtime_only and final[sid][1]["eTag"] == baseline_db[sid]["eTag"]:
                raise ValueError("Content replacement did not advance online eTag")
        each("final_identity", final_identity_check)
        before = snapshot_tree(local_root)
        noop = phase("noop", main_conf)
        if any(marker in noop for marker in ("Uploading modified file:", "Uploading new file:", "Downloading file:",
                                             "correcting online timestamp", "safeBackup")):
            raise ValueError("Unchanged sync performed unexpected transfer or timestamp correction")
        if snapshot_tree(local_root) != before:
            raise ValueError("Unchanged sync modified the local payload tree")
        noop_db = {}
        def noop_check(sid, kind, entry, local):
            noop_db[sid] = _tracked(main_conf, local.name)
            if _identity(noop_db[sid]) != _identity(subject[sid]):
                raise ValueError("Unchanged sync altered tracked item identity")
        each("noop", noop_check)
        if any(noop_db[sid] != subject[sid] for sid, _ in members):
            assert_metadata_only("noop", noop, before)
            deadline = time.monotonic() + 90
            remote_noop = verify("verify_noop", revision, "intended", timeout=90)
            noop_db, _ = converge_metadata("noop", revision, "intended", noop_db, remote_noop, before=before, deadline=deadline)
            each("noop_identity", lambda sid, kind, entry, local: entry.update(noop_subject_db=noop_db[sid]))
            if not mtime_only and any(noop_db[sid]["eTag"] == baseline_db[sid]["eTag"] for sid, _ in members):
                raise ValueError("Content replacement did not advance online eTag")
        passed = True
    except SCENARIO_ERRORS as exc:
        failure = f"{cohort} ({active_phase}): {exc}"
        # Keep a failed group failed; preserve evidence and isolate the original
        # IDs in the existing debug rerun rather than silently retrying content.
        try:
            tree = snapshot_tree(local_root) if local_root.is_dir() else {}
            for sid, kind in members:
                entry = details[sid]
                entry["failure_local_tree"] = tree
                entry["failure_resumable_state_count"] = len(list(main_conf.glob("session_upload*")))
                if (main_conf / "items.sqlite3").is_file():
                    try:
                        entry["failure_tracked_record"] = _tracked(main_conf, Path(paths[sid]).name)
                    except SCENARIO_ERRORS as db_exc:
                        entry["failure_tracked_record_error"] = str(db_exc)
            if all("baseline_db" in entry and "modify_returncode" in entry for entry in details.values()):
                failure_root, failure_conf = work / "failure-verify-root", work / "failure-verify-conf"
                configure(failure_conf, failure_root)
                phase("verify_failure", failure_conf, fresh=True, download=True)
                remote_tree = snapshot_tree(failure_root)
                for sid, kind in members:
                    entry = details[sid]
                    entry["failure_remote_tree"] = remote_tree
                    try:
                        entry["failure_remote_record"] = _tracked(failure_conf, Path(paths[sid]).name)
                        for candidate in (REVISION_0, REVISION_1):
                            try:
                                entry["failure_remote_file"] = _describe(failure_root / paths[sid], kind, candidate)
                                entry["failure_remote_revision"] = candidate
                                break
                            except SCENARIO_ERRORS:
                                entry["failure_remote_revision"] = "UNRECOGNISED"
                    except SCENARIO_ERRORS as evidence_error:
                        entry["failure_evidence_error"] = str(evidence_error)
        except SCENARIO_ERRORS as evidence_error:
            for entry in details.values():
                entry["failure_evidence_error"] = str(evidence_error)

    for sid, kind in members:
        entry = details[sid]
        entry["convergence"] = passed
        if not passed:
            entry.setdefault("failure", f"Batch blocked: {failure}")
            entry["batch_failure"] = failure
        metadata = state_dir / sid / "metadata.json"
        write_text_file(metadata, json.dumps(entry, indent=2, sort_keys=True) + "\n")
        message = f"{sid} passed" if passed else f"{sid}: {entry['failure']}"
        context.log(f"Scenario {sid} {'PASSED' if passed else 'FAILED'} ({cohort}): {message}")
        yield sid, kind, passed, message, [*artifacts, str(metadata)], entry
