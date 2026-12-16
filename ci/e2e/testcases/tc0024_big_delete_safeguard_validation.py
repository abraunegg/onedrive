from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
import uuid
from contextlib import closing
from pathlib import Path

from framework.context import E2EContext
from framework.manifest import build_manifest, write_manifest
from framework.result import TestResult
from framework.utils import command_to_string, reset_directory, run_command, write_onedrive_config, write_text_file

from testcases.monitor_case_base import MonitorModeTestCaseBase


class TestCase0024BigDeleteSafeguardValidation(MonitorModeTestCaseBase):
    case_id = "0024"
    name = "big delete safeguard validation"
    description = "Validate individual and aggregate classify_as_big_delete protection and forced acknowledgement via --force"
    EXIT_BIG_DELETE_DETECTED = 77

    def _write_config(
        self,
        config_path: Path,
        sync_dir: Path,
        classify_as_big_delete: int,
    ) -> None:
        config_lines = [
            "# tc0024 config",
            f'sync_dir = "{sync_dir}"',
            f'classify_as_big_delete = "{classify_as_big_delete}"',
        ]
        write_onedrive_config(config_path, "\n".join(config_lines) + "\n")

    def _run_and_capture(
        self,
        context: E2EContext,
        label: str,
        command: list[str],
        stdout_file: Path,
        stderr_file: Path,
    ):
        context.log(f"Executing Test Case {self.case_id} {label}: {command_to_string(command)}")
        result = run_command(command, cwd=context.repo_root)
        write_text_file(stdout_file, result.stdout)
        write_text_file(stderr_file, result.stderr)
        return result

    def _run_single_directory(self, context: E2EContext) -> TestResult:
        layout = self.prepare_case_layout(
            context,
            case_dir_name="tc0024",
            ensure_refresh_token=True,
        )
        case_work_dir = layout.work_dir
        case_log_dir = layout.log_dir
        state_dir = layout.state_dir

        local_root = case_work_dir / "localroot"
        verify_root = case_work_dir / "verifyroot"

        conf_local = case_work_dir / "conf-local"
        conf_verify = case_work_dir / "conf-verify"

        reset_directory(local_root)
        reset_directory(verify_root)

        context.bootstrap_config_dir(conf_local)
        context.bootstrap_config_dir(conf_verify)

        parent_dir_name = f"ZZ_E2E_TC0024_{context.run_id}_{os.getpid()}"
        initial_threshold = 1000
        classify_threshold = 5
        sibling_dir_count = 10
        files_per_dir = 10
        delete_dir_index = 2
        keep_dir_index = 7

        dir_names = [
            "q0NToXSgyrO8R5XO9t3jkzmVfEu4WCVh",
            "RlWYV0dKiI096pt5F9eXg6jGZGUejI30",
            "70M1EMwQUqzzQU4c8ua7C4DVvzo7KUWO",
            "9systOMPHWQ7TozssIbYZFPGgPhQA9vt",
            "ilmjoysWYI1EnbLscBmYxc5H9ikqLZ4Z",
            "ZNZnjOCA83dutD8d3SD6j87CGeYMnCMH",
            "qtkaQHpZcMbM7GJnNUBfBwJ4YLxfmxp3",
            "YwTfxsBmSgSaCS39vpgEswNU27wJcogI",
            "oWvTo5vd9rLJI3KB1RErqAH8fy4sjQjp",
            "aUmMwbQVWImEHEr555QyHqHveKMT0XGJ",
        ]

        delete_dir_name = dir_names[delete_dir_index]
        keep_dir_name = dir_names[keep_dir_index]

        delete_dir_relative = f"{parent_dir_name}/{delete_dir_name}"
        keep_file_relative = f"{parent_dir_name}/{keep_dir_name}/file0.data"

        remote_delete_dir = delete_dir_relative
        remote_deleted_probe_file = f"{delete_dir_relative}/file0.data"
        remote_keep_file = keep_file_relative

        delete_dir_local = local_root / parent_dir_name / delete_dir_name

        for dir_name in dir_names:
            child_dir = local_root / parent_dir_name / dir_name
            for file_index in range(files_per_dir):
                write_text_file(
                    child_dir / f"file{file_index}.data",
                    f"tc0024 dir={dir_name} file={file_index}\n",
                )

        self._write_config(conf_local / "config", local_root, initial_threshold)
        self._write_config(conf_verify / "config", verify_root, classify_threshold)

        seed_stdout = case_log_dir / "seed_stdout.log"
        seed_stderr = case_log_dir / "seed_stderr.log"

        option_change_stdout = case_log_dir / "option_change_stdout.log"
        option_change_stderr = case_log_dir / "option_change_stderr.log"

        blocked_stdout = case_log_dir / "blocked_stdout.log"
        blocked_stderr = case_log_dir / "blocked_stderr.log"

        blocked_verify_stdout = case_log_dir / "blocked_verify_stdout.log"
        blocked_verify_stderr = case_log_dir / "blocked_verify_stderr.log"

        forced_stdout = case_log_dir / "forced_stdout.log"
        forced_stderr = case_log_dir / "forced_stderr.log"

        verify_stdout = case_log_dir / "verify_stdout.log"
        verify_stderr = case_log_dir / "verify_stderr.log"
        verify_retry_manifest_file = state_dir / "remote_verify_retry_manifest.txt"

        blocked_verify_manifest_file = state_dir / "blocked_verify_manifest.txt"
        remote_manifest_file = state_dir / "remote_verify_manifest.txt"
        residual_deleted_paths_file = state_dir / "residual_deleted_paths.txt"
        metadata_file = state_dir / "metadata.txt"

        seed_command = [
            context.onedrive_bin,
            "--display-running-config",
            "--sync",
            "--upload-only",
            "--verbose",
            "--resync",
            "--resync-auth",
            "--confdir",
            str(conf_local),
        ]
        seed_result = self._run_and_capture(
            context,
            "seed",
            seed_command,
            seed_stdout,
            seed_stderr,
        )

        if seed_result.returncode != 0:
            artifacts = [str(seed_stdout), str(seed_stderr)]
            details = {"seed_returncode": seed_result.returncode}
            return self.fail_result(
                self.case_id,
                self.name,
                f"seed phase failed with status {seed_result.returncode}",
                artifacts,
                details,
            )

        self._write_config(conf_local / "config", local_root, classify_threshold)

        option_change_command = [
            context.onedrive_bin,
            "--display-running-config",
            "--sync",
            "--verbose",
            "--confdir",
            str(conf_local),
        ]
        option_change_result = self._run_and_capture(
            context,
            "option change validation",
            option_change_command,
            option_change_stdout,
            option_change_stderr,
        )

        if option_change_result.returncode != 0:
            artifacts = [
                str(seed_stdout),
                str(seed_stderr),
                str(option_change_stdout),
                str(option_change_stderr),
            ]
            details = {
                "seed_returncode": seed_result.returncode,
                "option_change_returncode": option_change_result.returncode,
            }
            return self.fail_result(
                self.case_id,
                self.name,
                f"option change validation phase failed with status {option_change_result.returncode}",
                artifacts,
                details,
            )

        if not delete_dir_local.is_dir():
            artifacts = [
                str(seed_stdout),
                str(seed_stderr),
                str(option_change_stdout),
                str(option_change_stderr),
            ]
            details = {
                "seed_returncode": seed_result.returncode,
                "option_change_returncode": option_change_result.returncode,
                "delete_dir_local": str(delete_dir_local),
            }
            return self.fail_result(
                self.case_id,
                self.name,
                "Expected local delete directory was not present before delete phase",
                artifacts,
                details,
            )

        shutil.rmtree(delete_dir_local)

        blocked_command = [
            context.onedrive_bin,
            "--display-running-config",
            "--sync",
            "--verbose",
            "--confdir",
            str(conf_local),
        ]
        blocked_result = self._run_and_capture(
            context,
            "blocked sync",
            blocked_command,
            blocked_stdout,
            blocked_stderr,
        )

        blocked_output = blocked_result.stdout + "\n" + blocked_result.stderr

        reset_directory(verify_root)
        self._write_config(conf_verify / "config", verify_root, classify_threshold)

        blocked_verify_command = [
            context.onedrive_bin,
            "--display-running-config",
            "--sync",
            "--verbose",
            "--download-only",
            "--resync",
            "--resync-auth",
            "--confdir",
            str(conf_verify),
        ]
        blocked_verify_result = self._run_and_capture(
            context,
            "blocked verify",
            blocked_verify_command,
            blocked_verify_stdout,
            blocked_verify_stderr,
        )

        blocked_remote_manifest = build_manifest(verify_root)
        write_manifest(blocked_verify_manifest_file, blocked_remote_manifest)

        # The final --force verification resets verify_root. Capture the independently
        # downloaded blocked state now, before that reset removes the target file.
        blocked_probe_path = verify_root / remote_deleted_probe_file
        blocked_keep_path = verify_root / remote_keep_file
        blocked_probe_bytes = blocked_probe_path.read_bytes() if blocked_probe_path.is_file() else None
        blocked_keep_bytes = blocked_keep_path.read_bytes() if blocked_keep_path.is_file() else None

        delete_dir_recreated_before_force = delete_dir_local.exists()
        if delete_dir_recreated_before_force:
            if delete_dir_local.is_dir():
                shutil.rmtree(delete_dir_local)
            else:
                delete_dir_local.unlink()

        forced_command = [
            context.onedrive_bin,
            "--display-running-config",
            "--sync",
            "--verbose",
            "--force",
            "--confdir",
            str(conf_local),
        ]
        forced_result = self._run_and_capture(
            context,
            "forced sync",
            forced_command,
            forced_stdout,
            forced_stderr,
        )

        verify_command = [
            context.onedrive_bin,
            "--display-running-config",
            "--sync",
            "--verbose",
            "--download-only",
            "--resync",
            "--resync-auth",
            "--confdir",
            str(conf_verify),
        ]

        verify_attempts = 0
        verify_result = None
        remote_manifest: list[str] = []
        residual_deleted_paths: list[str] = []

        max_verify_attempts = 6
        verify_retry_sleep_seconds = 20

        for attempt in range(1, max_verify_attempts + 1):
            verify_attempts = attempt
            reset_directory(verify_root)
            self._write_config(conf_verify / "config", verify_root, classify_threshold)

            attempt_stdout = verify_stdout if attempt == 1 else case_log_dir / f"verify_retry_{attempt}_stdout.log"
            attempt_stderr = verify_stderr if attempt == 1 else case_log_dir / f"verify_retry_{attempt}_stderr.log"

            verify_result = self._run_and_capture(
                context,
                "verify" if attempt == 1 else f"verify retry {attempt}",
                verify_command,
                attempt_stdout,
                attempt_stderr,
            )

            remote_manifest = build_manifest(verify_root)
            residual_deleted_paths = [
                path for path in remote_manifest
                if path == remote_delete_dir or path.startswith(remote_delete_dir + "/")
            ]

            if attempt == 1:
                write_manifest(remote_manifest_file, remote_manifest)
            else:
                write_manifest(verify_retry_manifest_file, remote_manifest)

            write_manifest(residual_deleted_paths_file, residual_deleted_paths)

            if verify_result.returncode != 0:
                break

            # Personal OneDrive can expose an empty parent directory briefly after
            # the forced delete has completed. The authoritative condition for this
            # testcase is that no deleted child content remains. A lingering empty
            # directory is treated as backend visibility lag, not as failed deletion.
            residual_child_paths = [
                path for path in residual_deleted_paths
                if path.startswith(remote_delete_dir + "/")
            ]

            if not residual_child_paths:
                break

            if attempt < max_verify_attempts:
                context.log(
                    f"Test Case {self.case_id} final verify still sees deleted child content "
                    f"after forced delete; retrying final verification in {verify_retry_sleep_seconds} seconds "
                    f"(attempt {attempt}/{max_verify_attempts}). "
                    f"Residual deleted paths: {residual_deleted_paths}"
                )
                time.sleep(verify_retry_sleep_seconds)

        assert verify_result is not None

        write_manifest(remote_manifest_file, remote_manifest)
        write_manifest(residual_deleted_paths_file, residual_deleted_paths)

        write_text_file(
            metadata_file,
            "\n".join(
                [
                    f"case_id={self.case_id}",
                    f"local_root={local_root}",
                    f"verify_root={verify_root}",
                    f"local_confdir={conf_local}",
                    f"verify_confdir={conf_verify}",
                    f"initial_threshold={initial_threshold}",
                    f"classify_as_big_delete={classify_threshold}",
                    f"parent_dir_name={parent_dir_name}",
                    f"sibling_dir_count={sibling_dir_count}",
                    f"files_per_dir={files_per_dir}",
                    f"delete_dir_relative={delete_dir_relative}",
                    f"keep_file_relative={keep_file_relative}",
                    f"remote_delete_dir={remote_delete_dir}",
                    f"remote_deleted_probe_file={remote_deleted_probe_file}",
                    f"remote_keep_file={remote_keep_file}",
                    f"delete_dir_recreated_before_force={delete_dir_recreated_before_force}",
                    f"seed_returncode={seed_result.returncode}",
                    f"option_change_returncode={option_change_result.returncode}",
                    f"blocked_returncode={blocked_result.returncode}",
                    f"blocked_verify_returncode={blocked_verify_result.returncode}",
                    f"forced_returncode={forced_result.returncode}",
                    f"verify_returncode={verify_result.returncode}",
                    f"verify_attempts={verify_attempts}",
                    f"max_verify_attempts={max_verify_attempts}",
                    f"verify_retry_sleep_seconds={verify_retry_sleep_seconds}",
                    f"residual_deleted_paths_count={len(residual_deleted_paths)}",
                    f"residual_deleted_paths_file={residual_deleted_paths_file}",
                ]
            )
            + "\n",
        )

        artifacts = [
            str(seed_stdout),
            str(seed_stderr),
            str(option_change_stdout),
            str(option_change_stderr),
            str(blocked_stdout),
            str(blocked_stderr),
            str(blocked_verify_stdout),
            str(blocked_verify_stderr),
            str(forced_stdout),
            str(forced_stderr),
            str(verify_stdout),
            str(verify_stderr),
            str(blocked_verify_manifest_file),
            str(remote_manifest_file),
            str(verify_retry_manifest_file),
            str(residual_deleted_paths_file),
            str(metadata_file),
        ]
        details = {
            "seed_returncode": seed_result.returncode,
            "option_change_returncode": option_change_result.returncode,
            "blocked_returncode": blocked_result.returncode,
            "blocked_verify_returncode": blocked_verify_result.returncode,
            "forced_returncode": forced_result.returncode,
            "verify_returncode": verify_result.returncode,
            "verify_attempts": verify_attempts,
            "residual_deleted_paths_count": len(residual_deleted_paths),
        }

        for label, rc in [
            ("blocked verify", blocked_verify_result.returncode),
            ("forced sync", forced_result.returncode),
            ("verify", verify_result.returncode),
        ]:
            if rc != 0:
                return self.fail_result(
                    self.case_id,
                    self.name,
                    f"{label} phase failed with status {rc}",
                    artifacts,
                    details,
                )

        if blocked_result.returncode != self.EXIT_BIG_DELETE_DETECTED:
            return self.fail_result(
                self.case_id,
                self.name,
                f"Blocked sync did not exit with EXIT_BIG_DELETE_DETECTED: "
                f"expected {self.EXIT_BIG_DELETE_DETECTED}, got {blocked_result.returncode}",
                artifacts,
                details,
            )

        safeguard_markers = [
            "ERROR: An attempt to remove a large volume of data from OneDrive has been detected",
            "ERROR: The total number of items being deleted is:",
            "ERROR: To delete a large volume of data use --force",
        ]
        if not all(marker in blocked_output for marker in safeguard_markers):
            return self.fail_result(
                self.case_id,
                self.name,
                "Blocked sync did not emit the expected big delete safeguard warning",
                artifacts,
                details,
            )

        if blocked_probe_bytes != f"tc0024 dir={delete_dir_name} file=0\n".encode("utf-8"):
            return self.fail_result(self.case_id, self.name, "Blocked delete did not preserve original remote target bytes", artifacts, details)
        if blocked_keep_bytes != f"tc0024 dir={keep_dir_name} file=0\n".encode("utf-8"):
            return self.fail_result(self.case_id, self.name, "Blocked delete did not preserve remote sibling bytes", artifacts, details)
        if remote_delete_dir not in blocked_remote_manifest:
            return self.fail_result(
                self.case_id,
                self.name,
                "Remote delete directory was modified before forced acknowledgement",
                artifacts,
                details,
            )

        if remote_deleted_probe_file not in blocked_remote_manifest:
            return self.fail_result(
                self.case_id,
                self.name,
                f"{remote_deleted_probe_file} was modified before forced acknowledgement",
                artifacts,
                details,
            )

        if remote_keep_file not in blocked_remote_manifest:
            return self.fail_result(
                self.case_id,
                self.name,
                "Keep content disappeared during blocked safeguard processing",
                artifacts,
                details,
            )

        retained_after_force = verify_root / remote_keep_file
        if (not retained_after_force.is_file()
                or retained_after_force.read_bytes() != f"tc0024 dir={keep_dir_name} file=0\n".encode("utf-8")):
            return self.fail_result(self.case_id, self.name, "Forced delete lost or corrupted unrelated remote sibling", artifacts, details)

        residual_child_paths = [
            path for path in residual_deleted_paths
            if path.startswith(remote_delete_dir + "/")
        ]

        if residual_child_paths:
            return self.fail_result(
                self.case_id,
                self.name,
                "Deleted child content still exists online after acknowledged forced delete",
                artifacts,
                details,
            )

        if remote_deleted_probe_file in remote_manifest:
            return self.fail_result(
                self.case_id,
                self.name,
                f"{remote_deleted_probe_file} still exists online after acknowledged forced delete",
                artifacts,
                details,
            )

        if remote_keep_file not in remote_manifest:
            return self.fail_result(
                self.case_id,
                self.name,
                "Keep content disappeared during big delete safeguard processing",
                artifacts,
                details,
            )

        return self.pass_result(self.case_id, self.name, artifacts, details)

    def run(self, context: E2EContext) -> TestResult:
        results = []
        executed = []
        if context.should_run_scenario(self.case_id, "single-directory"):
            results.append(self._run_single_directory(context))
            executed.append("single-directory")

        selected = context.selected_scenarios_for_case(self.case_id)
        if not selected or selected - {"single-directory"}:
            results.append(self._run_aggregate(context))

        artifacts = []
        details = {}
        failures = []
        for result in results:
            artifacts.extend(result.artifacts)
            executed.extend(result.details.get("executed_scenario_ids", []))
            details.update(result.details)
            if result.status != "pass":
                failures.append(result.reason)
        details["executed_scenario_ids"] = executed
        if failures:
            return self.fail_result(self.case_id, self.name, " | ".join(failures), artifacts, details)
        return self.pass_result(self.case_id, self.name, artifacts, details)

    WARNING = "ERROR: An attempt to remove a large volume of data from OneDrive has been detected"
    COUNT = "ERROR: The total number of items being deleted is: "
    DELETE = "Deleting item from Microsoft OneDrive: "
    BATCH = "Deleted local items to delete on Microsoft OneDrive: "
    DRY_DELETE = "DRY-RUN: Not performing online delete activity due to --dry-run"

    @staticmethod
    def _rows(db: Path) -> list[tuple]:
        with closing(sqlite3.connect(db)) as conn:
            if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise RuntimeError("SQLite integrity check failed")
            if conn.execute("PRAGMA foreign_key_check").fetchall():
                raise RuntimeError("SQLite foreign key check failed")
            return conn.execute("SELECT * FROM item ORDER BY driveId, id").fetchall()

    @staticmethod
    def _populate(db: Path, root: Path, drive: str, parent: str,
                  files: int, folders: tuple[int, ...], nested: bool,
                  protected: int) -> None:
        """Materialise local objects, insert corresponding rows, then remove objects.

        No authentic item ID is reused for a synthetic row. The actual drive and
        enclosing folder identities are retained to exercise real path resolution.
        """
        prefix = "E2E_W01_" + uuid.uuid4().hex
        rows = []
        def add(path: Path, parent_id: str, kind: str) -> str:
            item_id = prefix + "_" + str(len(rows))
            if kind == "dir":
                path.mkdir(parents=True, exist_ok=True)
            else:
                write_text_file(path, "Synthetic W01 fixture\n")
            rows.append((drive, item_id, path.name, kind, "2020-01-01T00:00:00Z",
                         parent_id, "Y", str(len(b"Synthetic W01 fixture\n")) if kind == "file" else "0"))
            return item_id

        for index in range(files):
            path = root / f"missing-file-{index:04d}.txt"
            add(path, parent, "file")
            path.unlink()
        for index, count in enumerate(folders):
            path = root / f"missing-folder-{index:04d}"
            folder_id = add(path, parent, "dir")
            child_path, child_id = path, folder_id
            if nested:
                child_path = path / "nested"
                child_id = add(child_path, folder_id, "dir")
            for number in range(count):
                add(child_path / f"file-{number:04d}.txt", child_id, "file")
            shutil.rmtree(path)
        if protected:
            path = root / "protected"
            folder_id = add(path, parent, "dir")
            for number in range(protected):
                child = path / f"file-{number:04d}.txt"
                add(child, folder_id, "file")
                child.unlink()
            write_text_file(path / ".nosync", "W01 protected boundary\n")
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            with conn:
                conn.executemany(
                    "INSERT INTO item (driveId,id,name,type,mtime,parentId,syncStatus,size) "
                    "VALUES (?,?,?,?,?,?,?,?)", rows)
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()

    def _run_aggregate(self, context: E2EContext) -> TestResult:
        layout = self.prepare_case_layout(context, case_dir_name="tc0024/aggregate")
        root_name = f"ZZ_E2E_TC0024_AGGREGATE_{context.run_id}_{os.getpid()}"
        sync_root = layout.work_dir / "syncroot"
        root = sync_root / root_name
        root.mkdir(parents=True)
        seed_conf = layout.work_dir / "conf-seed"
        context.prepare_minimal_config_dir(seed_conf, f'sync_dir = "{sync_root}"\n'
                                           'check_nosync = "true"\n')
        artifacts: list[str] = []
        details: dict[str, object] = {"root_name": root_name, "executed_scenario_ids": []}
        failures: list[str] = []

        def capture(label: str, command: list[str]):
            context.log(f"Executing TC0024_AGGREGATE {label}: {command_to_string(command)}")
            if "--monitor" in command:
                try:
                    result = subprocess.run(command, cwd=context.repo_root, capture_output=True,
                                            text=True, errors="replace", timeout=240, check=False)
                except subprocess.TimeoutExpired as error:
                    for stream in ("stdout", "stderr"):
                        path = layout.log_dir / f"{label}_{stream}.log"
                        value = getattr(error, stream) or ""
                        write_text_file(path, value.decode(errors="replace") if isinstance(value, bytes) else value)
                        artifacts.append(str(path))
                    raise
            else:
                result = run_command(command, cwd=context.repo_root)
            for stream in ("stdout", "stderr"):
                path = layout.log_dir / f"{label}_{stream}.log"
                write_text_file(path, getattr(result, stream))
                artifacts.append(str(path))
            return result.returncode, result.stdout + "\n" + result.stderr

        command = [context.onedrive_bin, "--display-running-config", "--verbose", "--sync",
                   "--upload-only", "--confdir", str(seed_conf)]
        rc, _ = capture("seed", command + ["--resync", "--resync-auth"])
        if rc != 0:
            return self.fail_result(self.case_id, self.name, f"Seed failed: {rc}", artifacts, details)
        seed_db = seed_conf / "items.sqlite3"
        with closing(sqlite3.connect(seed_db)) as conn:
            parents = conn.execute("SELECT driveId,id FROM item WHERE name=? AND type='dir'",
                                   (root_name,)).fetchall()
        if len(parents) != 1:
            return self.fail_result(self.case_id, self.name, "Expected one genuine fixture parent", artifacts, details)
        drive, parent = parents[0]
        seed_rows = self._rows(seed_db)
        # Fail closed if the isolated upload-only seed contains any other real
        # content. Never run a destructive synthetic test on an imported DB.
        if any(row[4] != "root" and (row[0], row[1]) != (drive, parent) for row in seed_rows):
            return self.fail_result(self.case_id, self.name, "Seed DB contains unexpected real content", artifacts, details)
        if any(row[4] == "root" and row[0] != drive for row in seed_rows):
            return self.fail_result(self.case_id, self.name, "Seed DB contains an unexpected drive", artifacts, details)

        # label, loose files, child counts per missing directory, nested, protected,
        # threshold, expected affected count (None = permitted), expected queued
        # candidates, extra CLI flags. All permitted controls are dry-run.
        scenarios = (
            ("no-missing-items", 0, (), False, 0, 1, None, 0, ("--dry-run",)),
            ("files-below", 9, (), False, 0, 10, None, 9, ("--dry-run",)),
            ("files-exact", 10, (), False, 0, 10, 10, 10, ("--dry-run",)),
            ("files-above", 11, (), False, 0, 10, 11, 11, ("--dry-run",)),
            ("folders-below", 0, (3, 4), False, 0, 10, None, 2, ("--dry-run",)),
            ("folders-exact", 0, (4, 4), False, 0, 10, 10, 2, ()),
            ("folders-above", 0, (6, 8), False, 0, 10, 16, 2, ()),
            ("mixed", 3, (6,), False, 0, 10, 10, 4, ()),
            ("nested", 0, (3, 3), True, 0, 10, 10, 2, ()),
            ("small-before-large", 2, (12,), False, 0, 10, 15, 3, ()),
            ("default-scale", 0, (600, 800), False, 0, 1000, 1402, 2, ()),
            ("default-files", 1000, (), False, 0, 1000, 1000, 1000, ("--dry-run",)),
            ("default-below", 999, (), False, 0, 1000, None, 999, ("--dry-run",)),
            ("threshold-one", 1, (), False, 0, 1, 1, 1, ("--dry-run",)),
            ("single-folder-below", 0, (8,), False, 0, 10, None, 1, ("--dry-run",)),
            ("single-folder-exact", 0, (9,), False, 0, 10, 10, 1, ("--dry-run",)),
            ("forced", 0, (6, 8), False, 0, 10, None, 2, ("--dry-run", "--force")),
            ("no-remote-delete", 11, (), False, 0, 10, None, 11, ("--dry-run", "--no-remote-delete")),
            ("nosync-excluded", 9, (), False, 12, 10, None, 9, ("--dry-run",)),
            ("nosync-still-blocks", 10, (), False, 12, 10, 10, 10, ()),
            ("monitor-startup", 0, (4, 4), False, 0, 10, 10, 2, ("--monitor",)),
            ("scoped-dedup-below", 0, (6,), False, 0, 10, None, 7, ("--dry-run", "--single-directory", root_name)),
            ("scoped-dedup-exact", 0, (9,), False, 0, 10, 10, 10, ("--single-directory", root_name)),
            ("scoped-monitor-startup", 0, (4, 4), False, 0, 10, 10, 10, ("--monitor", "--single-directory", root_name)),
        )
        for label, files, folders, nested, protected, threshold, expected, queued, flags in scenarios:
            if not context.should_run_scenario(self.case_id, label):
                continue
            details["executed_scenario_ids"].append(label)
            conf = layout.work_dir / f"conf-{label}"
            # Copy only a closed, pristine seed; SQLite backup includes committed WAL data.
            shutil.copytree(seed_conf, conf, ignore=shutil.ignore_patterns("items.sqlite3*"))
            db = conf / "items.sqlite3"
            with closing(sqlite3.connect(seed_db)) as source, closing(sqlite3.connect(db)) as dest:
                source.backup(dest)
            try:
                self._populate(db, root, drive, parent, files, folders, nested, protected)
                before = self._rows(db)
                cmd = [context.onedrive_bin, "--display-running-config", "--verbose", "--upload-only",
                       "--confdir", str(conf), "--classify-as-big-delete", str(threshold)]
                if "--monitor" not in flags:
                    cmd.append("--sync")
                rc, output = capture(label, cmd + list(flags))
                after = self._rows(db)
                batches = re.findall(re.escape(self.BATCH) + r"(\d+)\b", output)
                counts = re.findall(re.escape(self.COUNT) + r"(\d+)\b", output)
                attempts = output.count(self.DELETE)
                expected_attempts = (0 if expected is not None and queued > 1 else
                                     0 if "--no-remote-delete" in flags else queued)
                if expected is not None and queued == 1:
                    # Existing individual guard logs the operation before evaluating it.
                    expected_attempts = 1
                problems = []
                if rc != (77 if expected is not None else 0):
                    problems.append(f"exit {rc}, expected {77 if expected is not None else 0}")
                expected_batches = [str(queued)] if queued else []
                if batches != expected_batches:
                    problems.append(f"queued batches {batches}, expected {expected_batches}")
                if counts != ([str(expected)] if expected is not None else []):
                    problems.append(f"safeguard counts {counts}, expected {expected}")
                if (self.WARNING in output) != (expected is not None):
                    problems.append("unexpected safeguard diagnostic state")
                if attempts != expected_attempts:
                    problems.append(f"delete operation markers {attempts}, expected {expected_attempts}")
                if expected is None and "--no-remote-delete" not in flags and output.count(self.DRY_DELETE) != queued:
                    problems.append("permitted control did not reach all dry-run delete operations")
                # Root/account metadata can be refreshed by startup. Check the
                # complete synthetic rows and preserve all original identities.
                synthetic_before = [row for row in before if row[1].startswith("E2E_W01_")]
                synthetic_after = [row for row in after if row[1].startswith("E2E_W01_")]
                identities_preserved = {(row[0], row[1]) for row in before} == {(row[0], row[1]) for row in after}
                rows_preserved = synthetic_before == synthetic_after and identities_preserved
                if not rows_preserved:
                    problems.append("synthetic database rows or tracked identities changed")
                if self._rows(seed_db) != seed_rows or not root.is_dir():
                    problems.append("seed fixture changed")
                details[label] = {"returncode": rc, "queued": batches, "counts": counts,
                                  "attempts": attempts, "rows_preserved": rows_preserved,
                                  "problems": problems}
                if problems:
                    failures.append(label + ": " + "; ".join(problems))
            except (RuntimeError, sqlite3.Error, subprocess.TimeoutExpired, OSError) as error:
                failures.append(f"{label}: {error}")
            finally:
                if (root / "protected").is_dir():
                    shutil.rmtree(root / "protected")
                # Fail closed if any synthetic path unexpectedly reappeared.
                if not root.is_dir() or any(root.iterdir()):
                    failures.append(f"{label}: unexpected local content after fixture run")
                    break
        # Use small genuine remote fixtures for the positive controls which
        # cannot be demonstrated by synthetic IDs or dry-run output alone.
        for label in ("real-block-force", "real-monitor-independent"):
            if not context.should_run_scenario(self.case_id, label):
                continue
            details["executed_scenario_ids"].append(label)
            try:
                self._real_control(context, layout, root_name + "_" + label, label,
                                   capture, artifacts, details)
            except (RuntimeError, sqlite3.Error, subprocess.TimeoutExpired, OSError) as error:
                failures.append(f"{label}: {error}")
        if not details["executed_scenario_ids"]:
            failures.append("No scenarios selected/executed")
        metadata = layout.state_dir / "scenarios.json"
        write_text_file(metadata, json.dumps(details, indent=2) + "\n")
        artifacts.append(str(metadata))
        if failures:
            return self.fail_result(self.case_id, self.name, " | ".join(failures), artifacts, details)
        return self.pass_result(self.case_id, self.name, artifacts, details)

    def _real_control(self, context, layout, name, label, capture, artifacts, details):
        sync_root = layout.work_dir / label / "syncroot"
        root = sync_root / name
        conf = layout.work_dir / label / "conf"
        monitor_logs = layout.log_dir / label
        monitor_logs.mkdir(parents=True, exist_ok=True)
        payloads = {"anchor.txt": "W01 retained anchor\n"}
        for folder, count in (("first", 5), ("second", 7)):
            for n in range(count):
                payloads[f"{folder}/{n}.txt"] = f"W01 {folder} {n}\n"
        for rel, content in payloads.items():
            write_text_file(root / rel, content)
        context.prepare_minimal_config_dir(conf, self._build_config_text(sync_root, monitor_logs / "app-logs"))
        common = [context.onedrive_bin, "--display-running-config", "--verbose", "--upload-only",
                  "--confdir", str(conf)]
        rc, _ = capture(label + "-seed", common + ["--sync", "--resync", "--resync-auth"])
        if rc != 0:
            raise RuntimeError(f"Real fixture seed exited {rc}")
        db = conf / "items.sqlite3"
        original = self._rows(db)
        # Check that the subject DB contains only the real fixture tree plus
        # its drive root, before permitting any real deletion.
        fixture = [row for row in original if row[2] == name and row[4] == "dir"]
        if len(fixture) != 1:
            raise RuntimeError("Real fixture root missing from database")
        drive, item_id = fixture[0][:2]
        identities = {(drive, item_id)}
        pending = [item_id]
        while pending:
            parent = pending.pop()
            for row in original:
                if row[0] == drive and row[8] == parent:
                    identities.add((row[0], row[1]))
                    if row[4] == "dir":
                        pending.append(row[1])
        if len(identities) != len(payloads) + 3 or any(
            row[4] != "root" and (row[0], row[1]) not in identities for row in original
        ) or any(row[4] == "root" and row[0] != drive for row in original):
            raise RuntimeError("Real seed DB has unexpected content or missing fixture rows")

        def verify(stage, retained):
            # TC0024 already accounts for Graph deletion visibility lag. Use
            # fresh verification state on retries, never the subject's DB.
            for attempt in range(1, 7 if stage == "completed" else 2):
                suffix = f"{stage}-{attempt}"
                verify_root = layout.work_dir / label / ("verify-" + suffix)
                verify_conf = layout.work_dir / label / ("conf-verify-" + suffix)
                verify_root.mkdir(parents=True)
                context.prepare_minimal_config_dir(verify_conf, f'sync_dir = "{verify_root}"\n')
                verify_cmd = [context.onedrive_bin, "--display-running-config", "--verbose", "--sync",
                              "--download-only", "--resync", "--resync-auth", "--single-directory", name,
                              "--confdir", str(verify_conf)]
                rc, _ = capture(label + "-verify-" + suffix, verify_cmd)
                if rc != 0:
                    raise RuntimeError(f"Independent verification {stage} exited {rc}")
                observed = {p.relative_to(verify_root / name).as_posix(): p.read_bytes()
                            for p in (verify_root / name).rglob("*") if p.is_file()}
                expected_bytes = {rel: content.encode() for rel, content in retained.items()}
                if any(observed.get(rel) != content for rel, content in expected_bytes.items()):
                    raise RuntimeError(f"Missing or changed retained remote bytes: {stage}")
                verified = self._rows(verify_conf / "items.sqlite3")
                verified_ids = {(row[0], row[1]) for row in verified}
                anchor_identities = {(row[0], row[1]) for row in original if row[2] == "anchor.txt"}
                if not anchor_identities.issubset(verified_ids):
                    raise RuntimeError(f"Retained remote anchor identity changed: {stage}")
                if stage == "blocked":
                    if observed != expected_bytes or not identities.issubset(verified_ids):
                        raise RuntimeError("Remote fixture content or identities changed across blocked deletion")
                    return
                if observed == expected_bytes and not any(
                    (verify_root / name / folder).exists() for folder in ("first", "second")
                ):
                    return
                if attempt < 6:
                    context.log(f"TC0024_AGGREGATE {label}: remote deletion not yet visible; retrying verification")
                    time.sleep(20)
            raise RuntimeError(f"Independent remote manifest verification failed: {stage}")

        threshold = ["--classify-as-big-delete", "10"]
        if label == "real-block-force":
            shutil.rmtree(root / "first")
            shutil.rmtree(root / "second")
            for phase in ("blocked", "blocked-restart"):
                rc, output = capture(label + "-" + phase, common + ["--sync"] + threshold)
                if (rc != 77 or self.WARNING not in output or self.COUNT + "14" not in output
                        or self.BATCH + "2" not in output or self.DELETE in output):
                    raise RuntimeError(f"Real aggregate preflight failed in {phase}: exit {rc}")
                current = self._rows(db)
                if not identities.issubset({(row[0], row[1]) for row in current}):
                    raise RuntimeError("Real tracked identities lost after blocked deletion")
            verify("blocked", payloads)
            rc, output = capture(label + "-force", common + ["--sync", "--force"] + threshold)
            if rc != 0 or self.WARNING in output:
                raise RuntimeError(f"Real forced acknowledgement failed: exit {rc}")
        else:
            stdout = monitor_logs / "monitor_stdout.log"
            stderr = monitor_logs / "monitor_stderr.log"
            artifacts.extend([str(stdout), str(stderr)])
            process, ready = self._launch_monitor_process(context, common + ["--monitor"] + threshold, stdout, stderr)
            monitor_details = {}
            try:
                if not ready:
                    raise RuntimeError("Monitor did not complete initial sync")
                for folder in ("first", "second"):
                    offset = self._prepare_monitor_for_local_mutation(process, stdout, monitor_details)
                    if process.poll() is not None or not monitor_details.get("monitor_ready_after_initial_sync"):
                        raise RuntimeError("Monitor not ready for independent delete")
                    shutil.rmtree(root / folder)
                    if not self._wait_for_monitor_patterns(
                        stdout, [f"Successfully deleted item from Microsoft OneDrive: {name}/{folder}"],
                        timeout_seconds=120, start_offset=offset,
                    ):
                        raise RuntimeError(f"Monitor did not complete independent deletion of {folder}")
                    if process.poll() is not None:
                        raise RuntimeError(f"Monitor exited after independent deletion of {folder}")
                if self.WARNING in self._read_stdout(stdout) or self.WARNING in self._read_stdout(stderr):
                    raise RuntimeError("Independent monitor deletes incorrectly triggered aggregate safeguard")
            finally:
                self._shutdown_monitor_process(process, monitor_details)
                details[label + "-monitor"] = monitor_details
            if monitor_details.get("monitor_returncode") not in {0, 130}:
                raise RuntimeError("Monitor did not shut down cleanly")
        verify("completed", {"anchor.txt": payloads["anchor.txt"]})
        details[label] = {"status": "pass", "remote_anchor_verified": True}
