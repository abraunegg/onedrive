"""Focused real-client document replacement/mtime scenarios for #4008.

Each extension has its own remote subtree, state and verifier. An unsupported
ASPX file, failed seed or failed replacement must never hide another case.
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

MIB = 1024 * 1024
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
        try:
            result = subprocess.run(command, cwd=context.repo_root, capture_output=True,
                                    text=True, encoding="utf-8", errors="replace", timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            def decoded(value):
                return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else (value or "")
            result = subprocess.CompletedProcess(command, 124, decoded(exc.stdout),
                                                 decoded(exc.stderr) + f"\nPhase timed out after {timeout:g} seconds")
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
