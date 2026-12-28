"""Mandatory, scoped housekeeping for the persistent shared-folder E2E fixtures.

Only exact test-owned paths may be deleted. The recipient root, shared shortcuts,
owner roots and pre-existing fixture items must survive every cleanup.
"""
from __future__ import annotations

import hashlib
from contextlib import closing
import re
import shutil
import sqlite3
import traceback
from pathlib import Path

from framework.base import CaseLayout
from framework.context import E2EContext
from framework.docx import docx_member_sha256, remove_docx_test_marker, validate_docx
from framework.utils import (
    cleanup_drive_identity, ensure_directory, reset_directory, run_command_logged,
    write_text_file,
)
from testcases_business_shared_folders.bsftc0007_direct_shared_office_timestamp_replacement import (
    BusinessSharedFolderTestCase0007DirectSharedOfficeTimestampReplacement,
)


# (recipient shortcut, mutation parent below that shortcut, fixed disposable
# children, run-specific directory prefix). These are the only live mutation
# locations in the shared-folder cases; others are read-only or offline.
PERSONAL = (
    ("SHARED_FOLDERS/SUB_FOLDER_1/CORE", "nested/upload-target", (), "SFPTC0004"),
    ("SHARED_FOLDERS/SUB_FOLDER_2/TREE", "A/B/C", ("sfptc0003-tracked-mutation",), ""),
    ("SHARED_FOLDERS/SUB_FOLDER_1/CORE", "nested/keep", ("sfptc0003-local-stale.txt",), ""),
    ("SHARED_FOLDERS/SUB_FOLDER_1/CORE", "files", ("sfptc0003-local-stale.txt",), ""),
)
BUSINESS = (
    ("Data/BSF_CORE", "DATASET_B/nested/upload-target", ("ZZ_E2E_BSFTC0006",), "BSFTC0008"),
    ("test user's files - Sub Folder 3", "awerqwerqwer", (), "BSFTC0008"),
    ("Data/BSF_CORE", "DATASET_B/nested/keep", ("bsftc0003-local-stale.txt",), ""),
    ("Data/BSF_CORE", "DATASET_B/files", ("bsftc0003-local-stale.txt",), ""),
)


def _row(connection, drive, parent, name):
    rows = connection.execute(
        "SELECT driveId,id,type,remoteDriveId,remoteId,remoteType FROM item "
        "WHERE driveId=? AND parentId=? AND name=?",
        (drive, parent, name),
    ).fetchall()
    if len(rows) != 1:
        raise RuntimeError(f"Cannot resolve exactly one database identity for {name!r}")
    return rows[0]


def _walk(connection, drive, parent, parts):
    for name in parts:
        row = _row(connection, drive, parent, name)
        if row[2] not in {"dir", "root"}:
            raise RuntimeError(f"Expected a directory or shortcut at {name!r}")
        drive, parent = row[0], row[1]
    return drive, parent


def _anchor_and_parent(connection, identity, share, subdir):
    parts = Path(share).parts
    drive, parent = _walk(connection, *identity, parts[:-1])
    anchor = _row(connection, drive, parent, parts[-1])
    if anchor[2] != "remote" or anchor[5] != "dir" or not anchor[3] or not anchor[4]:
        raise RuntimeError(f"Expected a verified shared-folder shortcut at {share}")
    owner = (anchor[3], anchor[4])
    return (tuple(anchor), _walk(connection, *owner, Path(subdir).parts))


def _candidate(name, fixed, prefix):
    if name in fixed:
        return True
    return bool(prefix and re.fullmatch(
        rf"ZZ_E2E_{prefix}_[A-Za-z0-9_-]{{1,18}}_[A-Za-z0-9_-]{{1,18}}", name
    ))


def _inventory(root, conf, identity, targets, output):
    """Find only recognised disposable paths, and prove their owner-side IDs."""
    candidates = set()
    anchors = {}
    with closing(sqlite3.connect(f"file:{conf / 'items.sqlite3'}?mode=ro", uri=True)) as db:
        for share, subdir, fixed, prefix in targets:
            relative = Path(share) / subdir
            parent = root / relative
            if not parent.is_dir() or parent.is_symlink():
                raise RuntimeError(f"Permanent fixture parent was not downloaded: {relative}")
            if any(p.is_symlink() for p in parent.parents if p != root and p.is_relative_to(root)):
                raise RuntimeError(f"Symbolic link in fixture parent path: {relative}")
            anchor, owner_parent = _anchor_and_parent(db, identity, share, subdir)
            anchors[relative.as_posix()] = [list(anchor), list(owner_parent)]
            rows = db.execute(
                "SELECT name,type FROM item WHERE driveId=? AND parentId=?", owner_parent
            ).fetchall()
            # /children logs the raw count for each page of this exact
            # owner-relative parent before selecting/materialising children.
            # Empty folders are not queried; they must have no DB/local child.
            section = _share_section(output, share)
            owner_match = re.search(
                r"^Generating a /delta response from the OneDrive API for this Drive ID: (\S+) and Item ID: (\S+)[ \t]*$",
                section, re.MULTILINE)
            if not owner_match or owner_match.groups() != (anchor[3], anchor[4]):
                raise RuntimeError(f"Shared-folder traversal owner identity disagrees with shortcut at {share}")
            counts = [int(n) for n in re.findall(
                r"^Adding (\d+) OneDrive JSON items for further processing from " +
                re.escape(subdir) + r"[ \t]*$", section, re.MULTILINE)]
            local_names = sorted(child.name for child in parent.iterdir())
            if len(rows) != len({name for name, _ in rows}):
                raise RuntimeError(f"Ambiguous owner-side child identities at {relative}")
            if sum(counts) != len(rows) or sorted(name for name, _ in rows) != local_names:
                raise RuntimeError(f"Incomplete raw /children, database or local inventory at {relative}")
            remote_candidates = {
                name: kind for name, kind in rows if _candidate(name, fixed, prefix)
            }
            local_candidates = {
                child.name: child for child in parent.iterdir()
                if _candidate(child.name, fixed, prefix)
            }
            if set(remote_candidates) != set(local_candidates):
                raise RuntimeError(f"Incomplete local/DB test-owned inventory at {relative}")
            for name, child in local_candidates.items():
                kind = remote_candidates[name]
                want_file = name.endswith("-local-stale.txt")
                if child.is_symlink() or kind != ("file" if want_file else "dir"):
                    raise RuntimeError(f"Unexpected disposable item type: {child}")
                if not (child.is_file() if want_file else child.is_dir()):
                    raise RuntimeError(f"Unexpected disposable local path type: {child}")
                candidates.add(child.relative_to(root).as_posix())
    return sorted(candidates), anchors


def _preserved_inventory(root, candidates):
    """Compare names, types and payload hashes, not local directory timestamps."""
    protected = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if any(rel == name or rel.startswith(name + "/") for name in candidates):
            continue
        if path.is_symlink():
            raise RuntimeError(f"Refusing cleanup with symlink in scoped inventory: {rel}")
        if path.is_dir():
            protected[rel] = "directory"
        elif path.is_file():
            h = hashlib.sha256()
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    h.update(block)
            protected[rel] = h.hexdigest()
        else:
            raise RuntimeError(f"Unsupported local fixture type: {rel}")
    return protected


def _share_section(output, share):
    marker = re.search(
        r"^Syncing this OneDrive (?:Personal|Business) Shared Folder: (?:\./|/)?" +
        re.escape(share) + r"[ \t]*$", output, re.MULTILINE
    )
    if not marker:
        raise RuntimeError(f"No shared-folder enumeration for {share}")
    following = output[marker.end():]
    next_share = re.search(r"^Syncing this OneDrive (?:Personal|Business) Shared Folder:", following, re.MULTILINE)
    return following[:next_share.start()] if next_share else following


def _require_sync(result, identity, *, download_only, shares=(), direct=False):
    output = result.stdout + "\n" + result.stderr
    if result.returncode != 0 or "Sync with Microsoft OneDrive is complete" not in output:
        raise RuntimeError("Shared-folder cleanup client sync did not complete successfully")
    if cleanup_drive_identity(output) != identity:
        raise RuntimeError("Shared-folder cleanup client resolved a different recipient drive/root")
    opts = dict(re.findall(r"^Config option '([^']+)'[ \t]*=[ \t]*([^\r\n]*)", output, re.MULTILINE))
    opts = {key: value.strip() for key, value in opts.items()}
    expected = {"skip_file": "", "skip_dir": "", "skip_size": "0", "skip_dotfiles": "false",
                "skip_symlinks": "false", "check_nosync": "false",
                "download_only": str(download_only).lower(), "dry_run": "false",
                "upload_only": "false", "no_remote_delete": "false"}
    if any(opts.get(k) != v for k,v in expected.items()):
        raise RuntimeError("Unexpected effective cleanup configuration")
    if not re.search(r"^Selective sync 'sync_list' configured[ \t]*=[ \t]*true", output, re.MULTILINE):
        raise RuntimeError("Expected scoped sync_list for shared-folder cleanup")
    # A shared folder's generated /children traversal must have completed.
    # Other scope exclusions are intentional; they must not count as cleanup failures.
    for share in shares:
        section = _share_section(output, share)
        if ("Finished processing self generated /delta JSON response from the OneDrive API" not in section
                or "Generated reconciliation was incomplete" in section
                or "broken online OneDrive Shared Folder link" in section):
            raise RuntimeError(f"Incomplete shared-folder enumeration for {share}")
    if direct and "Using Microsoft Graph Search API to enumerate OneDrive Business Shared Files" not in output:
        raise RuntimeError("Directly shared file enumeration was not observed")


def _prepare(context, conf, root, rules):
    reset_directory(root)
    business = context.e2e_target == "business-shared-folders"
    context.prepare_minimal_config_dir(conf, (
        f'sync_dir = "{root}"\n'
        'skip_file = ""\nskip_dir = ""\nskip_dotfiles = "false"\n'
        'skip_size = "0"\nskip_symlinks = "false"\ncheck_nosync = "false"\n'
        f'sync_business_shared_items = "{str(business).lower()}"\n'
        'threads = "2"\n'
    ))
    write_text_file(conf / "sync_list", "\n".join(rules) + "\n")


def _sync(context, conf, log_dir, label, artifacts, identity, shares, *, fresh):
    stdout = log_dir / f"{label}-stdout.log"
    stderr = log_dir / f"{label}-stderr.log"
    artifacts.extend([str(stdout), str(stderr)])
    cmd = [context.real_onedrive_bin, "--display-running-config", "--sync", "--verbose",
           "--confdir", str(conf)]
    cmd.extend(["--download-only", "--resync", "--resync-auth"] if fresh else ["--force"])
    result = run_command_logged(cmd, stdout_file=stdout, stderr_file=stderr, cwd=context.repo_root)
    _require_sync(result, identity, download_only=fresh, shares=shares)
    return result.stdout + "\n" + result.stderr


def _cleanup_folders(context, work, logs, identity, targets, artifacts):
    # Only the mutation parents are selected (including all children), not the
    # whole shared account or whole permanent shared folders.
    rules = sorted({f"/{share}/{subdir}/" for share, subdir, _, _ in targets})
    shares = sorted({share for share, _, _, _ in targets})
    root, conf = work / "pull", work / "conf"
    _prepare(context, conf, root, rules)
    output = _sync(context, conf, logs, "pull", artifacts, identity, shares, fresh=True)
    candidates, anchors = _inventory(root, conf, identity, targets, output)
    protected = _preserved_inventory(root, candidates)
    if candidates:
        for rel in candidates:
            path = root / rel
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
        # Use the same DB; never delete a shortcut or anything outside the
        # exact test-owned children. A new DB would not propagate deletion.
        _sync(context, conf, logs, "delete", artifacts, identity, shares, fresh=False)
        verify_root, verify_conf = work / "verify", work / "verify-conf"
        _prepare(context, verify_conf, verify_root, rules)
        output = _sync(context, verify_conf, logs, "verify", artifacts, identity, shares, fresh=True)
        remaining, after_anchors = _inventory(verify_root, verify_conf, identity, targets, output)
        if remaining or after_anchors != anchors or _preserved_inventory(verify_root, []) != protected:
            raise RuntimeError("Shared-folder cleanup left test data or changed a preserved fixture")
    return {"removed_paths": candidates, "verified_owner_anchors": anchors,
            "preserved_entries": len(protected), "remaining_paths": []}


class _DirectFixtureCleanup(BusinessSharedFolderTestCase0007DirectSharedOfficeTimestampReplacement):
    """Reuse the testcase's deterministic marker rollback, scoped to its owner."""
    def _prepare_config(self, context, config_dir, sync_root):
        _prepare(context, config_dir, sync_root, (f"/{self.TARGET_RELATIVE.parent.as_posix()}/",))

    def _run_logged(self, context, label, command, log_dir, artifacts):
        result = super()._run_logged(context, label, command, log_dir, artifacts)
        _require_sync(result, self.identity, download_only="--download-only" in command, direct=True)
        return result


def _cleanup_direct(context, work, logs, identity, artifacts):
    case = _DirectFixtureCleanup()
    case.identity = identity
    layout = CaseLayout("shared-cleanup-direct", work, logs, work / "state")
    root, conf, _ = case._fresh_verify(context, layout, "direct-discover", artifacts)
    original = case._capture_direct_shared_file_row(conf)
    canonical = root / case.TARGET_RELATIVE
    if not canonical.is_file():
        raise RuntimeError("Permanent directly shared DOCX was not downloaded")
    # Compute the expected logical document after removing only the unique
    # test marker, without overwriting the source document or its identity.
    expected_copy = work / "expected.docx"
    shutil.copy2(canonical, expected_copy)
    remove_docx_test_marker(expected_copy, case.MUTATION_MARKER)
    expected_hash = docx_member_sha256(expected_copy)
    details = {}
    case._heal_stranded_prior_run(context, conf, root, logs, artifacts, details)
    recovered = details["recovery_preflight"]
    if recovered["marker_on_canonical"] or recovered["marker_safe_backups"]:
        root, conf, _ = case._fresh_verify(context, layout, "direct-verify", artifacts)
    canonical = root / case.TARGET_RELATIVE
    final = case._capture_direct_shared_file_row(conf)
    if (validate_docx(canonical, forbidden_marker=case.MUTATION_MARKER)
            or docx_member_sha256(canonical) != expected_hash
            or case._marker_safe_backups(canonical)
            or any(original[k] != final[k] for k in ("driveId", "id", "remoteDriveId", "remoteId"))):
        raise RuntimeError("Directly shared fixture rollback/identity verification failed")
    return recovered


def perform_shared_suite_cleanup(context: E2EContext, identity, stage: str) -> dict:
    """Run scoped housekeeping even when a selected testcase set is read-only."""
    logs = context.logs_dir / f"_shared_cleanup_{stage}"
    work = context.work_root / f"shared-cleanup-{stage}"
    reset_directory(work)
    ensure_directory(logs)
    artifacts = []
    details = {}
    errors = []
    if context.e2e_target == "personal-shared-folders":
        targets = PERSONAL
    elif context.e2e_target == "business-shared-folders":
        targets = BUSINESS
    else:
        raise RuntimeError(f"Not a shared-folder test target: {context.e2e_target}")
    try:
        details["folders"] = _cleanup_folders(context, work, logs, identity, targets, artifacts)
    except Exception as exc:
        errors.append(f"Shared-folder subtree cleanup: {exc}")
        trace = logs / "folders-exception.log"
        write_text_file(trace, traceback.format_exc())
        artifacts.append(str(trace))
    # Attempt the directly shared file recovery independently even if a
    # subtree cannot safely be cleaned.
    if context.e2e_target == "business-shared-folders":
        try:
            details["direct_file"] = _cleanup_direct(context, work / "direct", logs / "direct", identity, artifacts)
        except Exception as exc:
            errors.append(f"Directly shared file cleanup: {exc}")
            trace = logs / "direct-exception.log"
            write_text_file(trace, traceback.format_exc())
            artifacts.append(str(trace))
    details["shared_fixture_cleanup_verified"] = not errors
    return {"status": "fail" if errors else "pass", "reason": "; ".join(errors),
            "details": details, "artifacts": artifacts}
