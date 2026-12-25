from __future__ import annotations

import errno
import json
import os
import re
import shutil
import sqlite3
import stat
import threading
import time
from contextlib import closing
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

from framework.context import E2EContext
from framework.manifest import build_typed_manifest, write_manifest
from framework.result import TestResult
from framework.utils import command_to_string, run_command, write_text_file
from testcases.monitor_case_base import MonitorModeTestCaseBase
from testcases.remote_move_identity import (
    check_remote_identity_transition,
    snapshot_remote_identities,
)


class TestCase0096OnDemandNamespaceValidation(MonitorModeTestCaseBase):
    """Milestone 1: live Microsoft Graph -> SQLite -> read-only FUSE namespace.

    Follow TC0059/TC0080: an independent conventional publisher produces
    real online mutations, with a second client already running in monitor
    mode. Use TC0065's sync_list selection for the on-demand client because
    the preview does not support --single-directory. Neither its DB nor
    the underlying backing tree is modified by the harness while it runs.

    Only metadata is expected for cloud-only files. No hydration, direct
    Graph calls, fabricated SQLite records or desktop-session assumptions.
    """

    case_id = "0096"
    name = "files on-demand namespace validation"
    description = (
        "Validate read-only cloud-only file presentation, pagination, metadata "
        "convergence during independent online changes, concurrent namespace "
        "access, maximum path depth and length, international names, and unmount/restart without resync"
    )

    RESIDENCY_ATTRIBUTE = "user.onedrive.hydrationState"
    CLOUD_ONLY = 2
    HYDRATED = 1
    MONITOR_INTERVAL = 300
    CLOUD_PATH_LIMIT = 400
    NAME_BYTE_LIMIT = 255
    FIXTURE_CONTENT = "TC0096 namespace fixture\n"

    @staticmethod
    def _name_at_bytes(prefix: str, unit: str, size: int, suffix: str = "") -> str:
        """Construct a valid UTF-8 name of an exact byte length without truncating a character."""
        remaining = size - len((prefix + suffix).encode("utf-8"))
        if remaining < 0:
            raise AssertionError("Filename fixture cannot fit its requested byte length")
        count, padding = divmod(remaining, len(unit.encode("utf-8")))
        result = prefix + unit * count + "x" * padding + suffix
        if len(result.encode("utf-8")) != size:
            raise AssertionError("Filename fixture has an incorrect byte length")
        return result

    @staticmethod
    def _server_path_prefix_length(output: str, resident: str) -> int:
        # Microsoft counts the decoded server-relative path for Business and
        # SharePoint, including the site and document library. Obtain that
        # prefix from the publisher's real --get-file-link result, not a
        # guessed tenant/library name. Never write the URL to test artifacts.
        urls = [line.split("WebURL:", 1)[1].strip() for line in output.splitlines()
                if line.strip().startswith("WebURL:")]
        if len(urls) != 1:
            raise AssertionError("Could not determine the online path prefix from --get-file-link")
        url = urlsplit(urls[0])
        decoded = unquote(url.path, errors="strict").lstrip("/")
        if url.scheme != "https" or not url.netloc or not decoded.endswith("/" + resident):
            raise AssertionError("The online link did not contain the expected decoded fixture path")
        return len(decoded) - len(resident)

    @classmethod
    def _path_fixtures(
        cls, root_name: str, cloud_prefix_length: int, target: str,
    ) -> tuple[dict[str, str], tuple[str, ...], str, str, dict[str, object]]:
        """A single shared depth chain plus short/wide/multilingual boundary paths.

        Positive ASCII path boundaries use Microsoft's documented 400-character
        decoded cloud limit, including the unique test root and server-side
        prefix. The existing publisher path filter (430 Personal, 400 other)
        is a separate boundary, tested without changing the client.
        """
        client_limit = 430 if target == "personal" else 400
        relative_limit = min(cls.CLOUD_PATH_LIMIT - cloud_prefix_length, client_limit - 2 - 1)
        # Allow for the client's possible "./" prefix and exclusive comparison.
        # For the configured Business/SharePoint targets the real server
        # prefix must leave enough room for the exact 399/400 probes.
        if relative_limit != cls.CLOUD_PATH_LIMIT - cloud_prefix_length:
            raise AssertionError("Publisher path limit prevents exact Microsoft cloud-boundary coverage")
        files: dict[str, str] = {}
        def add(path: str) -> None:
            if path in files:
                raise AssertionError(f"Duplicate path fixture: {path}")
            if len(path) > relative_limit or any(
                len(part.encode("utf-8")) > cls.NAME_BYTE_LIMIT for part in PurePosixPath(path).parts
            ):
                raise AssertionError(f"Positive path fixture exceeds cloud or local length limit: {path}")
            files[path] = cls.FIXTURE_CONTENT

        # Use one-character components and leaf names so that every level
        # can be visited, up to the deepest file allowed by the path budget.
        # One chain keeps folder creation and repeated reconciliation bounded.
        parent = root_name
        depths = []
        while len(parent) + 2 <= relative_limit:
            add(f"{parent}/f")
            depths.append(len(PurePosixPath(parent).parts))
            parent += "/d"
        if not depths or len(parent) + 2 <= relative_limit:
            raise AssertionError("Depth fixture failed to reach the available cloud-path limit")
        # At the last level a directory can fit even though a file below
        # it cannot. Require this empty terminal folder in every snapshot.
        deepest_directory = parent

        # Use a shared long parent: three adjacent path lengths differ only
        # in the leaf name. Negative probes create no additional directory.
        base = f"{root_name}/Length"
        parent_length = min(len(base) + 1 + 255, relative_limit - 10, max(200, relative_limit - 100))
        if parent_length <= len(base) + 1 or client_limit + 1 - parent_length - 1 > cls.NAME_BYTE_LIMIT:
            raise AssertionError("Insufficient path budget for the length-boundary fixtures")
        boundary_parent = base + "/" + "p" * (parent_length - len(base) - 1)

        def at_length(length: int) -> str:
            leaf_length = length - len(boundary_parent) - 1
            if not 5 <= leaf_length <= cls.NAME_BYTE_LIMIT:
                raise AssertionError("Path-length fixture cannot fit its leaf in NAME_MAX")
            return boundary_parent + "/" + "f" * (leaf_length - 4) + ".txt"

        cloud_boundaries = {}
        for total in (399, 400):
            path = at_length(total - cloud_prefix_length)
            add(path)
            cloud_boundaries[str(total)] = path
        cloud_directory_boundaries = {
            str(total): boundary_parent + "/" + "g" * (total - cloud_prefix_length - len(boundary_parent) - 1)
            for total in (399, 400)
        }
        extra_directories = (deepest_directory, *cloud_directory_boundaries.values())
        for directory in extra_directories:
            if len(directory) > relative_limit or any(
                len(part.encode("utf-8")) > cls.NAME_BYTE_LIMIT for part in PurePosixPath(directory).parts
            ):
                raise AssertionError(f"Positive directory fixture exceeds the length budget: {directory}")
        above_cloud_limit = at_length(401 - cloud_prefix_length)
        # Exceed even if the application receives the path without "./".
        above_client_limit = at_length(client_limit + 1)
        if above_cloud_limit == above_client_limit:
            raise AssertionError("Cloud and publisher boundary fixtures must be distinct")

        # Exact byte boundaries for both files and directories. The different
        # UTF-8 widths make byte-count and character-count bugs observable.
        for label, unit in (("ascii", "a"), ("two", "ä"), ("three", "漢"), ("four", "📁")):
            for size in (254, 255):
                file_name = cls._name_at_bytes(f"{label}-{size}-", unit, size, ".txt")
                dir_name = cls._name_at_bytes(f"{label}-{size}-", unit, size)
                add(f"{root_name}/Bytes/{file_name}")
                add(f"{root_name}/Bytes/{dir_name}/f")

        evidence = {
            "cloud_prefix_characters": cloud_prefix_length,
            "cloud_path_limit": cls.CLOUD_PATH_LIMIT,
            "deepest_file_parent_depth": depths[-1],
            "file_parent_depths": depths,
            "deepest_file_path_characters": cloud_prefix_length + len(deepest_directory),
            "deepest_directory_depth": len(PurePosixPath(deepest_directory).parts),
            "deepest_directory_path_characters": cloud_prefix_length + len(deepest_directory),
            "positive_cloud_boundaries": cloud_boundaries,
            "positive_cloud_directory_boundaries": cloud_directory_boundaries,
            "above_cloud_limit_path": above_cloud_limit,
            "above_cloud_limit_characters": 401,
            "publisher_path_limit": client_limit,
            "above_publisher_limit_path": above_client_limit,
            "above_publisher_limit_relative_characters": client_limit + 1,
            "local_name_byte_boundaries": [254, 255, 256],
        }
        return files, extra_directories, above_cloud_limit, above_client_limit, evidence

    @classmethod
    def _validate_local_name_boundary(cls, publisher_root: Path) -> None:
        # A normal Linux publisher cannot create a 256-byte component. Test
        # the real local rejection for both item types, not a fabricated DB
        # record or a purported online rejection. Use no new remote path.
        for label, unit in (("ascii", "a"), ("two", "ä"), ("three", "漢"), ("four", "📁")):
            for is_directory in (False, True):
                path = publisher_root / cls._name_at_bytes(
                    "tc0096-" + label + "-", unit, 256, "" if is_directory else ".txt",
                )
                try:
                    if is_directory:
                        path.mkdir()
                    else:
                        path.touch(exist_ok=False)
                except OSError as error:
                    if error.errno != errno.ENAMETOOLONG:
                        raise
                else:
                    if is_directory:
                        path.rmdir()
                    else:
                        path.unlink()
                    raise AssertionError("Publisher filesystem accepted a 256-byte component")

    @staticmethod
    def _mount_info(root: Path) -> dict[str, object] | None:
        # Read the kernel mount table without dereferencing a potentially
        # stalled FUSE mount. Only ever act on this exact test-owned mount.
        target = str(root.absolute())
        for line in Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines():
            before, separator, after = line.partition(" - ")
            if not separator:
                continue
            fields = before.split()
            mountpoint = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), fields[4])
            if mountpoint == target:
                return {"filesystem": after.split()[0], "options": fields[5].split(",")}
        return None

    @staticmethod
    def _expected_paths(
        files: dict[str, str], extra_directories: tuple[str, ...] = (),
    ) -> dict[str, str]:
        paths = {path: "file" for path in files}
        paths.update({directory: "dir" for directory in extra_directories})
        for path in tuple(paths):
            for parent in PurePosixPath(path).parents:
                if parent != PurePosixPath("."):
                    paths[parent.as_posix()] = "dir"
        return paths

    @staticmethod
    def _path_difference(expected: set[str], actual: set[str]) -> str:
        return (
            f"missing={sorted(expected - actual)[:8]}, "
            f"unexpected={sorted(actual - expected)[:8]} "
            f"(expected {len(expected)}, observed {len(actual)})"
        )

    def _namespace_snapshot(
        self, root: Path, files: dict[str, str], resident: str, extra_directories: tuple[str, ...],
    ) -> dict[str, dict[str, object]]:
        expected = self._expected_paths(files, extra_directories)
        entries: dict[str, dict[str, object]] = {}
        directories = [root]
        # Do not use pathlib.rglob for the mounted namespace: it can suppress
        # filesystem errors on some Python versions. A failed page must fail
        # the listing, not look like an empty directory.
        while directories:
            directory = directories.pop()
            with os.scandir(directory) as children:
                for entry in children:
                    path = Path(entry.path)
                    relative = path.relative_to(root).as_posix()
                    if relative in entries:
                        raise AssertionError(f"Duplicate namespace entry: {relative}")
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode):
                        entries[relative] = {"type": "dir"}
                        directories.append(path)
                        continue
                    if not stat.S_ISREG(info.st_mode):
                        raise AssertionError(f"Unexpected namespace item type: {relative}")
                    if relative not in files:
                        raise AssertionError(f"Unexpected namespace file: {relative}")
                    residency = os.getxattr(path, self.RESIDENCY_ATTRIBUTE, follow_symlinks=False)
                    desired_residency = b"hydrated" if relative == resident else b"cloudOnly"
                    if residency != desired_residency:
                        raise AssertionError(f"Wrong residency for {relative}: {residency!r}")
                    expected_size = len(files[relative].encode("utf-8"))
                    if info.st_size != expected_size:
                        raise AssertionError(
                            f"Wrong logical size for {relative}: {info.st_size} != {expected_size}"
                        )
                    if relative != resident and info.st_blocks != 0:
                        raise AssertionError(f"Cloud-only file claims physical blocks: {relative}")
                    entries[relative] = {
                        "type": "file", "size": info.st_size, "mtime": int(info.st_mtime),
                        "residency": residency.decode("ascii"),
                    }
                    if relative != resident:
                        entries[relative]["blocks"] = info.st_blocks

        if {path: item["type"] for path, item in entries.items()} != expected:
            raise AssertionError(
                "Namespace manifest differs: " + self._path_difference(set(expected), set(entries))
            )

        # Resident bytes must be readable, while Milestone 1 explicitly
        # rejects content opens for cloud-only entries.
        self.assert_file_text_equals(root / resident, files[resident])
        cloud = next(path for path in sorted(files) if path != resident)
        try:
            with (root / cloud).open("rb"):
                raise AssertionError(f"Cloud-only content open unexpectedly succeeded: {cloud}")
        except OSError as error:
            if error.errno != errno.EACCES:
                raise

        return entries

    def _wait_for_namespace(
        self, process, root: Path, files: dict[str, str], resident: str,
        *, extra_directories: tuple[str, ...], timeout_seconds: int,
        readers: list[tuple[threading.Event, threading.Thread]],
    ) -> dict[str, dict[str, object]]:
        # Like the observer in TC0091, sample the real running client.
        # A daemon thread keeps the harness deadline effective even if a
        # broken mount blocks a Python filesystem call in the kernel.
        stop = threading.Event()
        result: dict[str, object] = {"reason": "No namespace observation completed"}

        def observe() -> None:
            while not stop.is_set():
                try:
                    result["snapshot"] = self._namespace_snapshot(root, files, resident, extra_directories)
                    return
                except AssertionError as error:
                    result["reason"] = str(error)
                except OSError as error:
                    result["reason"] = str(error)
                    if error.errno not in (errno.EAGAIN, errno.ENOENT):
                        result["fatal"] = True
                        return
                except Exception as error:
                    result["reason"] = repr(error)
                    result["fatal"] = True
                    return
                stop.wait(0.5)

        thread = threading.Thread(target=observe, name="tc0096-namespace-observer", daemon=True)
        readers.append((stop, thread))
        thread.start()
        deadline = time.monotonic() + timeout_seconds
        try:
            while time.monotonic() < deadline and process.poll() is None:
                thread.join(timeout=0.5)
                if not thread.is_alive():
                    if "snapshot" in result and process.poll() is None:
                        return result["snapshot"]
                    break
            raise AssertionError(
                f"Namespace did not converge (monitor exit={process.poll()}): {result['reason']}"
            )
        finally:
            stop.set()

    @staticmethod
    def _read_monitor_status(path: Path, pid: int) -> dict[str, object]:
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
            if document.get("pid") == pid:
                return {
                    "state": document.get("process", {}).get("state"),
                    "successful_cycles": document.get("sync", {}).get("successful_cycle_count"),
                }
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        return {}

    def _start_namespace_reader(
        self, *, directory: Path, files: dict[str, str], status_path: Path, pid: int,
        evidence: Path, readers: list[tuple[threading.Event, threading.Thread]],
    ) -> tuple[threading.Event, threading.Event, threading.Thread, dict[str, object]]:
        # TC0091-style concurrent observer, but exercising FUSE itself.
        # This directory never changes in the test: a successful listing of
        # fewer names cannot be explained by a legitimate online mutation.
        stop = threading.Event()
        ready = threading.Event()
        counts: dict[str, object] = {
            "complete": 0, "retryable": 0, "sync_overlap_attempts": 0, "failure": "",
        }

        def observe() -> None:
            try:
                with evidence.open("w", encoding="utf-8") as log:
                    while not stop.is_set():
                        before = self._read_monitor_status(status_path, pid)
                        started = time.monotonic()
                        outcome = "complete"
                        observed_syncing = before.get("state") == "syncing"
                        try:
                            names = os.listdir(directory)
                            if len(names) != len(files) or set(names) != set(files):
                                raise AssertionError(
                                    "Incomplete successful stable directory listing: "
                                    + self._path_difference(set(files), set(names))
                                )
                            for index, name in enumerate(names):
                                if index % 8 == 0 and self._read_monitor_status(status_path, pid).get("state") == "syncing":
                                    observed_syncing = True
                                path = directory / name
                                info = path.stat()
                                residency = os.getxattr(path, self.RESIDENCY_ATTRIBUTE)
                                if (
                                    not stat.S_ISREG(info.st_mode)
                                    or info.st_size != len(files[name].encode("utf-8"))
                                    or info.st_blocks != 0 or residency != b"cloudOnly"
                                ):
                                    raise AssertionError(f"Incorrect stable cloud-only metadata: {name}")
                                if stop.is_set():
                                    return
                        except OSError as error:
                            if error.errno != errno.EAGAIN:
                                raise
                            outcome = "retryable"
                        after = self._read_monitor_status(status_path, pid)
                        overlapping = (
                            observed_syncing or after.get("state") == "syncing"
                            or (bool(before) and bool(after) and
                                before.get("successful_cycles") != after.get("successful_cycles"))
                        )
                        counts[outcome] += 1
                        counts["sync_overlap_attempts"] += int(overlapping)
                        log.write(json.dumps({
                            "started_monotonic": started, "elapsed_seconds": time.monotonic() - started,
                            "outcome": outcome, "sync_overlap": overlapping,
                            "status_before": before, "status_after": after,
                        }, sort_keys=True) + "\n")
                        log.flush()
                        if outcome == "complete":
                            ready.set()
                        stop.wait(0.05)
            except Exception as error:
                counts["failure"] = str(error)
            finally:
                ready.set()

        thread = threading.Thread(target=observe, name="tc0096-concurrent-namespace-reader", daemon=True)
        readers.append((stop, thread))
        thread.start()
        return stop, ready, thread, counts

    def _verify_stopped_subscriber(
        self, root: Path, db_path: Path, root_name: str, files: dict[str, str],
        resident: str, expected_identities: dict[str, tuple[str, str]],
        removed_identities: set[tuple[str, str]], state_dir: Path, phase: str,
        extra_directories: tuple[str, ...],
    ) -> None:
        # TC0065/remote_move_identity: read the real, stopped application's
        # database in read-only mode. No injection or audit triggers.
        identities = snapshot_remote_identities(db_path, root_name)
        if identities != expected_identities:
            raise AssertionError(
                f"{phase}: on-demand database identities differ from publisher: "
                + self._path_difference(set(expected_identities), set(identities))
            )
        expected = self._expected_paths(files, extra_directories)
        backing_manifest = sorted(
            [path + "/" for path, kind in expected.items() if kind == "dir"] + [resident]
        )
        physical = build_typed_manifest(root)
        write_manifest(state_dir / f"{phase}_backing_manifest.txt", physical)
        if physical != backing_manifest:
            raise AssertionError(
                f"{phase}: unexpected physical content or missing backing directory: "
                + self._path_difference(set(backing_manifest), set(physical))
            )
        self.assert_file_text_equals(root / resident, files[resident])
        database_evidence = {}
        with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)) as db:
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise AssertionError(f"{phase}: SQLite integrity check failed")
            if db.execute("PRAGMA foreign_key_check").fetchall():
                raise AssertionError(f"{phase}: SQLite foreign key check failed")
            for relative, (drive_id, item_id) in identities.items():
                row = db.execute(
                    "SELECT type, hydrationState, syncStatus, size FROM item WHERE driveId=? AND id=?",
                    (drive_id, item_id),
                ).fetchone()
                if row is None or row[0] != expected[relative] or row[2] != "Y":
                    raise AssertionError(f"{phase}: unexpected database state for {relative}: {row}")
                if relative in files:
                    residency = self.HYDRATED if relative == resident else self.CLOUD_ONLY
                    if row[1] != residency or int(row[3]) != len(files[relative].encode("utf-8")):
                        raise AssertionError(f"{phase}: incorrect database residency/size for {relative}: {row}")
                database_evidence[relative] = {
                    "driveId": drive_id, "id": item_id, "type": row[0],
                    "hydrationState": row[1], "syncStatus": row[2], "size": row[3],
                }
            for drive_id, item_id in removed_identities:
                if db.execute("SELECT 1 FROM item WHERE driveId=? AND id=?", (drive_id, item_id)).fetchone():
                    raise AssertionError(f"{phase}: deleted online item still tracked: {drive_id}/{item_id}")
        write_text_file(state_dir / f"{phase}_database.json", json.dumps(database_evidence, indent=2, sort_keys=True))

    def _shutdown_subscriber(
        self, context: E2EContext, process, root: Path, details: dict[str, object],
        log_dir: Path, phase: str, readers: list[tuple[threading.Event, threading.Thread]],
    ) -> list[str]:
        errors = []
        for stop, _thread in readers:
            stop.set()
        if process is not None:
            was_running = process.poll() is None
            shutdown_details: dict[str, object] = {}
            try:
                self._shutdown_monitor_process(process, shutdown_details)
            except Exception as error:
                errors.append(f"{phase}: monitor shutdown raised: {error}")
            details[f"{phase}_returncode"] = process.poll()
            if not was_running or process.returncode not in {0, 130}:
                errors.append(f"{phase}: monitor did not shut down cleanly: {process.returncode}")

        mount = self._mount_info(root)
        if mount is not None:
            # A lingering mount must not be traversed by database capture or
            # reset_directory. Record failure even if emergency cleanup works.
            errors.append(f"{phase}: on-demand overlay remained mounted after shutdown")
            filesystem = str(mount["filesystem"])
            if filesystem == "fuse" or filesystem.startswith("fuse."):
                command = ["fusermount3", "-u", "-z", str(root)]
                context.log(f"Executing Test Case {self.case_id} failed-mount cleanup: {command_to_string(command)}")
                cleanup = run_command(command, cwd=context.repo_root)
                write_text_file(log_dir / f"{phase}_cleanup_stdout.log", cleanup.stdout)
                write_text_file(log_dir / f"{phase}_cleanup_stderr.log", cleanup.stderr)
                details[f"{phase}_cleanup_returncode"] = cleanup.returncode
            if self._mount_info(root) is not None:
                errors.append(f"{phase}: failed to detach the test-owned mount")
        for _stop, thread in readers:
            thread.join(timeout=5)
            if thread.is_alive():
                errors.append(f"{phase}: namespace reader did not stop")
        readers.clear()
        return errors

    def run(self, context: E2EContext) -> TestResult:
        # A prior unsuccessful FUSE run must not let prepare_case_layout
        # recursively reset an active mount.
        if not Path("/dev/fuse").is_char_device():
            return self.fail_result(reason="TC0096 requires a usable /dev/fuse on the CI runner")
        if shutil.which("fusermount3") is None:
            return self.fail_result(reason="TC0096 requires fusermount3 on the CI runner")
        if self._mount_info(context.work_root / "tc0096" / "subscriberroot") is not None:
            return self.fail_result(reason="TC0096 cannot reset a still-mounted subscriber from an earlier run")

        layout = self.prepare_case_layout(context, case_dir_name="tc0096", ensure_refresh_token=True)
        work_dir, log_dir, state_dir = layout.work_dir, layout.log_dir, layout.state_dir
        publisher_root, subscriber_root, verify_root = (
            work_dir / "publisherroot", work_dir / "subscriberroot", work_dir / "verifyroot",
        )
        conf_publisher, conf_subscriber, conf_verify = (
            work_dir / "conf-publisher", work_dir / "conf-subscriber", work_dir / "conf-verify",
        )
        publisher_logs, subscriber_logs = log_dir / "publisher", log_dir / "subscriber"
        publisher_logs.mkdir()
        subscriber_logs.mkdir()
        publisher_stdout, publisher_stderr = publisher_logs / "monitor_stdout.log", publisher_logs / "monitor_stderr.log"
        subscriber_stdout, subscriber_stderr = subscriber_logs / "monitor_stdout.log", subscriber_logs / "monitor_stderr.log"
        status_path = conf_subscriber / "monitor-status.json"
        metadata_file = state_dir / "metadata.txt"
        reader_evidence = state_dir / "concurrent_namespace_observations.jsonl"
        root_name = f"ZZ_E2E_TC0096_{context.run_id}_{os.getpid()}"
        resident = f"{root_name}/Count/resident.txt"
        count_extra = f"{root_name}/Count/item-128.txt"
        modify = f"{root_name}/Changes/modify.txt"
        deleted = f"{root_name}/Changes/delete.txt"
        old_rename = f"{root_name}/Changes/rename-old.txt"
        new_rename = f"{root_name}/Changes/rename-new.txt"
        old_move = f"{root_name}/MoveSource/move.txt"
        new_move = f"{root_name}/MoveDestination/move.txt"
        old_dir = f"{root_name}/DirectoryOld"
        new_dir = f"{root_name}/DirectoryNew"
        remove_dir = f"{root_name}/RemoveDirectory"
        created = f"{root_name}/Created/Nested/create.txt"

        language_root = f"{root_name}/Languages"
        language_paths = [
            "简体中文/项目报告.txt", "繁體中文/專案報告.txt",
            "日本語/報告書.txt", "한국어/프로젝트보고서.txt",
            "עברית/דוח.txt", "العربية/تقرير.txt", "Русский/Отчёт.txt",
            "Українська/Звіт.txt", "Türkçe/İş_Çalışması_ı.txt",
            "Ελληνικά/Αναφορά.txt", "Deutsch/Überprüfung.txt", "Français/Résumé.txt",
            "Tiếng Việt/Báo cáo.txt", "हिन्दी/रिपोर्ट.txt", "ไทย/รายงาน.txt",
            "Mixed/日本語_Документы_מסמכים_Überprüfung.txt",
            "Emoji/📁_Report_😀.txt", "Normalisation/NFC/Café.txt",
            "Normalisation/NFD/Cafe\u0301.txt", "Normalisation/Cafe\u0301/é.txt",
        ]
        language_files = {f"{language_root}/{path}": self.FIXTURE_CONTENT for path in language_paths}
        language_modify = f"{language_root}/Türkçe/İş_Çalışması_ı.txt"
        language_delete = f"{language_root}/Русский/Удалить.txt"
        language_rename_old = f"{language_root}/עברית/ישן.txt"
        language_rename_new = f"{language_root}/עברית/חדש.txt"
        language_move_old = f"{language_root}/日本語/移動.txt"
        language_move_new = f"{language_root}/简体中文/移動.txt"
        language_dir_old = f"{language_root}/한국어/이전"
        language_dir_new = f"{language_root}/한국어/새폴더"
        language_create = f"{language_root}/العربية/جديد.txt"
        language_files.update({
            language_delete: self.FIXTURE_CONTENT,
            language_rename_old: self.FIXTURE_CONTENT,
            language_move_old: self.FIXTURE_CONTENT,
            f"{language_dir_old}/文書.txt": self.FIXTURE_CONTENT,
        })

        # 128 cloud-only names and a resident item in one directory; a later
        # upload crosses the old entry ceiling. 100 valid 251-byte names
        # exceed the old packet ceiling while staying inside local and online
        # naming constraints. One valid 255-byte boundary name.
        units = ("a", "ä", "漢", "日", "א", "Ж", "İ", "한", "ก", "📁")
        long_files = {
            self._name_at_bytes(f"{i:03d}-", units[i % len(units)], 251, ".txt"):
                self.FIXTURE_CONTENT for i in range(100)
        }
        long_files[self._name_at_bytes("limit-", "a", 255, ".txt")] = self.FIXTURE_CONTENT
        if sorted(len(name.encode("utf-8")) for name in long_files) != [251] * 100 + [255]:
            raise AssertionError("TC0096 long-filename fixtures have incorrect UTF-8 byte lengths")
        initial_files = {
            **{f"{root_name}/Count/item-{i:03d}.txt": f"TC0096 entry {i}\n" for i in range(128)},
            **{f"{root_name}/Long/{name}": content for name, content in long_files.items()},
            resident: "TC0096 resident content must remain unchanged\n",
            modify: "TC0096 before\n", deleted: "TC0096 delete this file\n",
            old_rename: "TC0096 rename this file\n", old_move: "TC0096 move this file\n",
            f"{root_name}/MoveSource/anchor.txt": "TC0096 keep source directory\n",
            f"{root_name}/MoveDestination/anchor.txt": "TC0096 keep destination directory\n",
            f"{old_dir}/Nested/keep.txt": "TC0096 populated directory rename\n",
            f"{remove_dir}/Nested/remove.txt": "TC0096 populated directory deletion\n",
            **language_files,
        }
        final_files = dict(initial_files)
        final_files[count_extra] = "TC0096 crosses 128 cloud-only files\n"
        final_files[created] = "TC0096 new nested online file\n"
        final_files[modify] = "TC0096 modified online content with a different logical size\n" * 3
        final_files[language_modify] = self.FIXTURE_CONTENT * 2
        final_files[language_create] = self.FIXTURE_CONTENT
        file_moves = [
            (old_rename, new_rename), (old_move, new_move),
            (f"{old_dir}/Nested/keep.txt", f"{new_dir}/Nested/keep.txt"),
            (language_rename_old, language_rename_new), (language_move_old, language_move_new),
            (f"{language_dir_old}/文書.txt", f"{language_dir_new}/文書.txt"),
        ]
        directory_moves = [(old_dir, new_dir), (f"{old_dir}/Nested", f"{new_dir}/Nested"),
                           (language_dir_old, language_dir_new)]
        for old, new in file_moves:
            final_files[new] = final_files.pop(old)
        del final_files[deleted]
        del final_files[language_delete]
        del final_files[f"{remove_dir}/Nested/remove.txt"]
        details: dict[str, object] = {
            "root_name": root_name, "initial_cloud_only_files": len(initial_files) - 1,
            "final_cloud_only_files": len(final_files) - 1, "initial_count_directory_cloud_only": 128,
            "final_count_directory_cloud_only": 129, "long_names_251_bytes": 100,
            "filename_boundary_bytes": 255, "monitor_interval": self.MONITOR_INTERVAL,
            "subscriber_scope": f"/{root_name}", "subscriber_restart_resync": False,
        }
        artifacts = [str(p) for p in (log_dir, state_dir, metadata_file)]
        failures: list[str] = []
        publisher = subscriber = None
        readers: list[tuple[threading.Event, threading.Thread]] = []
        extra_directories: tuple[str, ...] = ()

        def execute(phase: str, command: list[str], *, accepted_returncodes: tuple[int, ...] = (0,)):
            context.log(f"Executing Test Case {self.case_id} {phase}: {command_to_string(command)}")
            result = run_command(command, cwd=context.repo_root)
            write_text_file(log_dir / f"{phase}_stdout.log", result.stdout)
            write_text_file(log_dir / f"{phase}_stderr.log", result.stderr)
            details[f"{phase}_returncode"] = result.returncode
            if result.returncode not in accepted_returncodes:
                raise AssertionError(f"{phase} failed with status {result.returncode}")
            return result

        def assert_mount() -> None:
            mount = self._mount_info(subscriber_root)
            if mount is None or not (
                mount["filesystem"] == "fuse" or str(mount["filesystem"]).startswith("fuse.")
            ) or "ro" not in mount["options"]:
                raise AssertionError(f"Expected a real read-only FUSE overlay, got {mount!r}")

        def save_namespace(phase: str, files: dict[str, str], timeout: int):
            context.log(f"Test Case {self.case_id}: validating {phase} on-demand namespace")
            snapshot = self._wait_for_namespace(
                subscriber, subscriber_root, files, resident, extra_directories=extra_directories,
                timeout_seconds=timeout, readers=readers,
            )
            write_text_file(state_dir / f"{phase}_namespace.json", json.dumps(snapshot, indent=2, sort_keys=True))
            write_manifest(state_dir / f"{phase}_namespace_manifest.txt",
                           sorted(path + ("/" if item["type"] == "dir" else "") for path, item in snapshot.items()))
            details[f"{phase}_namespace_entries"] = len(snapshot)
            return snapshot

        def shutdown_publisher() -> None:
            nonlocal publisher
            if publisher is not None:
                running = publisher.poll() is None
                shutdown_details: dict[str, object] = {}
                self._shutdown_monitor_process(publisher, shutdown_details)
                details["publisher_monitor_returncode"] = publisher.returncode
                publisher = None
                if not running or shutdown_details["monitor_returncode"] not in {0, 130}:
                    failures.append("Publisher monitor did not shut down cleanly")

        try:
            context.prepare_minimal_config_dir(
                conf_publisher, self._build_config_text(publisher_root, publisher_logs / "app-logs"),
            )
            subscriber_config = self._build_config_text(
                subscriber_root, subscriber_logs / "app-logs",
                ['on_demand = "true"', 'monitor_status = "true"'],
            ).replace('disable_websocket_support = "true"', 'disable_websocket_support = "false"')
            # Do not alter the normal preservation behaviour of the subject.
            subscriber_config = subscriber_config.replace('bypass_data_preservation = "true"',
                                                          'bypass_data_preservation = "false"')
            context.prepare_minimal_config_dir(conf_subscriber, subscriber_config)
            write_text_file(conf_subscriber / "sync_list", f"/{root_name}\n")
            context.prepare_minimal_config_dir(
                conf_verify, f'# tc0096 independent remote verifier\nsync_dir = "{verify_root}"\n'
                'bypass_data_preservation = "true"\n',
            )
            publisher_root.mkdir(parents=True, exist_ok=True)
            self._validate_local_name_boundary(publisher_root)
            details["local_256_byte_name_rejection"] = "ENAMETOOLONG (file and directory, 1-4 byte UTF-8)"

            seed_command = [
                context.onedrive_bin, "--display-running-config", "--sync", "--upload-only",
                "--verbose", "--single-directory", root_name, "--confdir", str(conf_publisher),
            ]
            seed_options = ["--resync", "--resync-auth"]
            cloud_prefix_length = 0
            if context.e2e_target != "personal":
                # Seed one existing fixture with the same conventional
                # publisher, then query its actual path using existing CLI
                # functionality. No new account, confdir or Graph client.
                write_text_file(publisher_root / resident, initial_files[resident])
                execute("seed_path_anchor", seed_command + seed_options)
                link_command = [
                    context.onedrive_bin, "--display-running-config", "--get-file-link", resident,
                    "--confdir", str(conf_publisher),
                ]
                context.log(f"Executing Test Case {self.case_id}: determine cloud path prefix")
                link_result = run_command(link_command, cwd=context.repo_root)
                details["path_anchor_link_returncode"] = link_result.returncode
                if not link_result.ok:
                    raise AssertionError("Could not determine actual cloud path prefix")
                cloud_prefix_length = self._server_path_prefix_length(link_result.stdout, resident)
                seed_options = []

            path_files, extra_directories, cloud_probe, client_probe, path_evidence = self._path_fixtures(
                root_name, cloud_prefix_length, context.e2e_target,
            )
            initial_files.update(path_files)
            final_files.update(path_files)
            details["path_boundary_coverage"] = path_evidence
            details["language_fixture_count"] = len(language_paths)
            details["initial_cloud_only_files"] = len(initial_files) - 1
            details["final_cloud_only_files"] = len(final_files) - 1

            # Validate all paths before writing them, including the original
            # pagination fixtures and every language mutation destination.
            for relative in self._expected_paths(initial_files | final_files, extra_directories):
                if cloud_prefix_length + len(relative) > self.CLOUD_PATH_LIMIT:
                    raise AssertionError(f"Positive fixture exceeds the decoded cloud path budget: {relative}")
                if any(len(part.encode("utf-8")) > self.NAME_BYTE_LIMIT for part in PurePosixPath(relative).parts):
                    raise AssertionError(f"Positive fixture exceeds NAME_MAX: {relative}")

            for relative in extra_directories:
                (publisher_root / relative).mkdir(parents=True, exist_ok=True)
            for relative, content in initial_files.items():
                # The anchor was already published; don't modify its mtime.
                if relative != resident or seed_options:
                    write_text_file(publisher_root / relative, content)

            execute("seed", seed_command + seed_options)
            publisher_before = snapshot_remote_identities(conf_publisher / "items.sqlite3", root_name)
            if set(publisher_before) != set(self._expected_paths(initial_files, extra_directories)):
                raise AssertionError("Publisher seed did not establish the complete online fixture")

            # Exercise both above-limit paths with the real publisher. The
            # documented 401-character service boundary is a probe: if Graph
            # accepts it (account differences), it becomes required namespace
            # and remote-verification data, never silently ignored. A rejected
            # probe must have its own failure evidence, not just be absent.
            for relative in (cloud_probe, client_probe):
                write_text_file(publisher_root / relative, self.FIXTURE_CONTENT)
            probe_result = execute("length_probes", seed_command, accepted_returncodes=(0, 1))
            probe_output = probe_result.stdout + "\n" + probe_result.stderr
            after_probes = snapshot_remote_identities(conf_publisher / "items.sqlite3", root_name)
            def scanner_rejected(relative: str) -> bool:
                # The existing monitor normaliser handles paths after a
                # colon, not paths in the scanner's quoted diagnostic.
                return any(
                    f"Skipping item '{path}' due to the full path exceeding" in probe_output
                    for path in (relative, "./" + relative)
                )

            if client_probe in after_probes or not scanner_rejected(client_probe):
                raise AssertionError("Publisher did not reject its above-limit local path")
            (publisher_root / client_probe).unlink()
            if cloud_probe in after_probes:
                if probe_result.returncode != 0:
                    raise AssertionError("Publisher returned failure despite accepting the 401-character probe")
                details["cloud_401_character_probe"] = "accepted by service; required in namespace and remote verification"
                initial_files[cloud_probe] = self.FIXTURE_CONTENT
                final_files[cloud_probe] = self.FIXTURE_CONTENT
            else:
                rejected_by_scanner = scanner_rejected(cloud_probe)
                rejected_by_service = self._monitor_output_contains(
                    probe_output, f"Uploading new file: {cloud_probe} ... failed!",
                ) and re.search(r"HTTP request returned status code (400|414)\b", probe_output)
                if not (rejected_by_scanner or rejected_by_service):
                    raise AssertionError("401-character path absent without a demonstrated length-related rejection")
                if rejected_by_scanner and probe_result.returncode != 0:
                    raise AssertionError("Unexpected publisher failure for locally rejected length probe")
                details["cloud_401_character_probe"] = (
                    "rejected by client path scanner" if rejected_by_scanner else "rejected by Microsoft Graph"
                )
                (publisher_root / cloud_probe).unlink()
            if set(after_probes) != set(self._expected_paths(initial_files, extra_directories)):
                raise AssertionError("Length probes produced unexpected online state")
            if any(after_probes[path] != identity for path, identity in publisher_before.items()):
                raise AssertionError("Length probes changed a valid existing online identity")
            publisher_before = after_probes
            details["initial_cloud_only_files"] = len(initial_files) - 1
            details["final_cloud_only_files"] = len(final_files) - 1
            write_text_file(state_dir / "path_length_and_language_fixtures.json", json.dumps({
                "boundary_coverage": path_evidence,
                "cloud_401_character_probe": details["cloud_401_character_probe"],
                "local_256_byte_name_rejection": details["local_256_byte_name_rejection"],
                "language_paths": sorted(language_files),
                "initial_paths": {
                    relative: {
                        "type": kind,
                        "cloud_characters": cloud_prefix_length + len(relative),
                        "relative_utf8_bytes": len(relative.encode("utf-8")),
                        "name_utf8_bytes": len(PurePosixPath(relative).name.encode("utf-8")),
                        "depth": len(PurePosixPath(relative).parts),
                    } for relative, kind in sorted(self._expected_paths(initial_files, extra_directories).items())
                },
                "final_paths": sorted(self._expected_paths(final_files, extra_directories)),
            }, indent=2, ensure_ascii=False, sort_keys=True))

            # Existing local content is a supported passthrough. Seed exactly
            # one matching resident file before mounting; never write through
            # the on-demand overlay or into its backing tree while mounted.
            (subscriber_root / resident).parent.mkdir(parents=True)
            shutil.copy2(publisher_root / resident, subscriber_root / resident)

            publisher_command = [
                context.onedrive_bin, "--display-running-config", "--monitor", "--upload-only",
                "--verbose", "--verbose", "--single-directory", root_name,
                "--confdir", str(conf_publisher),
            ]
            context.log(f"Executing Test Case {self.case_id} publisher monitor: {command_to_string(publisher_command)}")
            publisher, ready = self._launch_monitor_process(
                context, publisher_command, publisher_stdout, publisher_stderr, startup_timeout_seconds=600,
            )
            if not ready:
                publisher = None  # Base helper already stopped the failed monitor.
                raise AssertionError("Publisher monitor initial synchronisation did not complete")

            subscriber_command = [
                context.onedrive_bin, "--display-running-config", "--monitor", "--verbose",
                "--confdir", str(conf_subscriber),
            ]
            initial_command = subscriber_command + ["--resync", "--resync-auth"]
            context.log(f"Executing Test Case {self.case_id} on-demand monitor: {command_to_string(initial_command)}")
            subscriber, ready = self._launch_monitor_process(
                context, initial_command, subscriber_stdout, subscriber_stderr, startup_timeout_seconds=600,
            )
            if not ready:
                subscriber = None
                raise AssertionError("On-demand monitor initial synchronisation did not complete")
            assert_mount()
            if not self._wait_for_monitor_stdout_quiet(subscriber, subscriber_stdout, timeout_seconds=30):
                raise AssertionError("On-demand monitor did not settle after initial sync")
            save_namespace("initial", initial_files, 120)
            running_config = self._read_stdout(subscriber_stdout)
            if ("Selective sync 'sync_list' configured" not in running_config or root_name not in running_config):
                raise AssertionError("Subscriber did not demonstrate sync_list scope")

            stop_reader, reader_ready, reader, counts = self._start_namespace_reader(
                directory=subscriber_root / root_name / "Long", files=long_files,
                status_path=status_path, pid=subscriber.pid, evidence=reader_evidence, readers=readers,
            )
            details["concurrent_namespace_reads"] = counts
            if not reader_ready.wait(timeout=30) or counts["failure"] or not counts["complete"]:
                raise AssertionError(f"Concurrent namespace reader did not establish a complete baseline: {counts}")

            offset = self._prepare_monitor_for_local_mutation(publisher, publisher_stdout, details)
            if not details.get("monitor_ready_after_initial_sync"):
                raise AssertionError("Publisher monitor was not idle before mutation")
            before_complete = counts["complete"]
            before_overlap = counts["sync_overlap_attempts"]
            context.log(f"Test Case {self.case_id}: publishing mixed online changes while enumerating FUSE")

            write_text_file(publisher_root / count_extra, final_files[count_extra])
            write_text_file(publisher_root / created, final_files[created])
            write_text_file(publisher_root / modify, final_files[modify])
            (publisher_root / deleted).unlink()
            (publisher_root / old_rename).rename(publisher_root / new_rename)
            (publisher_root / old_move).rename(publisher_root / new_move)
            (publisher_root / old_dir).rename(publisher_root / new_dir)
            shutil.rmtree(publisher_root / remove_dir)
            write_text_file(publisher_root / language_create, final_files[language_create])
            write_text_file(publisher_root / language_modify, final_files[language_modify])
            (publisher_root / language_delete).unlink()
            (publisher_root / language_rename_old).rename(publisher_root / language_rename_new)
            (publisher_root / language_move_old).rename(publisher_root / language_move_new)
            (publisher_root / language_dir_old).rename(publisher_root / language_dir_new)

            required_patterns = [
                f"Uploading new file: {count_extra} ... done",
                f"Uploading new file: {created} ... done",
                f"Uploading modified file: {modify} ... done",
                f"Deleting item from Microsoft OneDrive: {deleted}",
                f"Moving {old_rename} to {new_rename}",
                f"Moving {old_move} to {new_move}",
                f"Moving {old_dir} to {new_dir}",
                f"Uploading new file: {language_create} ... done",
                f"Uploading modified file: {language_modify} ... done",
                f"Deleting item from Microsoft OneDrive: {language_delete}",
                f"Moving {language_rename_old} to {language_rename_new}",
                f"Moving {language_move_old} to {language_move_new}",
                f"Moving {language_dir_old} to {language_dir_new}",
            ]
            if not self._wait_for_monitor_patterns(
                publisher_stdout, required_patterns, start_offset=offset, timeout_seconds=180,
            ) or publisher.poll() is not None:
                raise AssertionError("Publisher did not demonstrate completion of mixed remote changes")
            details["publisher_mutation_patterns"] = required_patterns

            # WebSocket may deliver changes between scheduled cycles. This
            # testcase is not a WebSocket latency test: permit the normal
            # scheduled cadence when notifications are unavailable.
            final_snapshot = save_namespace("converged", final_files, self.MONITOR_INTERVAL + 120)
            if counts["failure"]:
                raise AssertionError(f"Concurrent namespace read failed: {counts['failure']}")
            deadline = time.monotonic() + 15
            while counts["complete"] <= before_complete and time.monotonic() < deadline:
                if not reader.is_alive():
                    break
                time.sleep(0.1)
            if counts["complete"] <= before_complete or counts["sync_overlap_attempts"] <= before_overlap:
                raise AssertionError(f"No complete reads and observed sync overlap during remote reconciliation: {counts}")
            stop_reader.set()
            reader.join(timeout=10)
            if reader.is_alive() or counts["failure"]:
                raise AssertionError(f"Concurrent namespace reader failed to complete cleanly: {counts}")

            shutdown_publisher()
            publisher_after = snapshot_remote_identities(conf_publisher / "items.sqlite3", root_name)
            removed_ids = set(publisher_before.values()) - set(publisher_after.values())
            expected_removed = {
                publisher_before[p] for p in publisher_before
                if p in (deleted, language_delete, remove_dir) or p.startswith(remove_dir + "/")
            }
            if removed_ids != expected_removed:
                raise AssertionError("Publisher unexpectedly replaced a moved/modified item or did not delete the expected IDs")
            if set(publisher_after) != set(self._expected_paths(final_files, extra_directories)):
                raise AssertionError("Publisher database did not reach expected post-mutation layout")

            failures.extend(self._shutdown_subscriber(
                context, subscriber, subscriber_root, details, subscriber_logs, "subscriber_shutdown", readers,
            ))
            subscriber = None
            if failures:
                raise AssertionError("Initial monitor shutdown failed")
            self._verify_stopped_subscriber(
                subscriber_root, conf_subscriber / "items.sqlite3", root_name, final_files,
                resident, publisher_after, removed_ids, state_dir, "converged", extra_directories,
            )

            # Repeat against the same database and same configuration; never
            # use --resync to hide an incorrect residency or delta baseline.
            context.log(f"Executing Test Case {self.case_id} restart: {command_to_string(subscriber_command)}")
            subscriber, ready = self._launch_monitor_process(
                context, subscriber_command, subscriber_logs / "restart_stdout.log",
                subscriber_logs / "restart_stderr.log", startup_timeout_seconds=600,
            )
            if not ready:
                subscriber = None
                raise AssertionError("On-demand monitor restart without resync did not complete")
            assert_mount()
            restarted_snapshot = save_namespace("restarted", final_files, 120)
            if restarted_snapshot != final_snapshot:
                raise AssertionError("On-demand metadata changed across restart without online changes")
            failures.extend(self._shutdown_subscriber(
                context, subscriber, subscriber_root, details, subscriber_logs, "restart_shutdown", readers,
            ))
            subscriber = None
            if failures:
                raise AssertionError("Restarted monitor shutdown failed")
            self._verify_stopped_subscriber(
                subscriber_root, conf_subscriber / "items.sqlite3", root_name, final_files,
                resident, publisher_after, removed_ids, state_dir, "restarted", extra_directories,
            )

            # Established independent remote-verification phase (TC0059,
            # TC0080): new confdir and empty directory, after both monitors
            # have stopped. Proves the subscriber neither lost nor invented
            # online files, and verifies actual remote file content.
            execute("verify", [
                context.onedrive_bin, "--display-running-config", "--sync", "--download-only",
                "--verbose", "--resync", "--resync-auth", "--single-directory", root_name,
                "--confdir", str(conf_verify),
            ])
            verified = snapshot_remote_identities(conf_verify / "items.sqlite3", root_name)
            expected_manifest = sorted(
                path + ("/" if kind == "dir" else "") for path, kind in self._expected_paths(final_files, extra_directories).items()
            )
            verify_manifest = build_typed_manifest(verify_root)
            write_manifest(state_dir / "verify_manifest.txt", verify_manifest)
            if verify_manifest != expected_manifest or verified != publisher_after:
                raise AssertionError("Independent remote verification disagrees with expected namespace or item identities")
            move_pairs = file_moves + directory_moves
            identity_errors = check_remote_identity_transition(
                publisher_before, publisher_after, verified, move_pairs, preserve_identity=True,
            )
            if identity_errors:
                raise AssertionError("; ".join(identity_errors))
            for changed in (modify, language_modify):
                if publisher_before[changed] != verified[changed]:
                    raise AssertionError(f"Online modified file did not preserve its identity: {changed}")
            for relative, content in final_files.items():
                path = verify_root / relative
                self.assert_file_text_equals(path, content)
                if int(path.stat().st_mtime) != restarted_snapshot[relative]["mtime"]:
                    raise AssertionError(f"On-demand mtime differs from independently downloaded file: {relative}")
            details["remote_verified_files"] = len(final_files)
            details["database_integrity"] = "ok"
            details["foreign_key_check"] = "ok"
        except Exception as error:
            failures.append(str(error))
        finally:
            # As in the established monitor cases, stop every started monitor
            # on failure too, before the runner captures database evidence.
            try:
                shutdown_publisher()
            except Exception as error:
                failures.append(f"Publisher cleanup failed: {error}")
            try:
                failures.extend(self._shutdown_subscriber(
                    context, subscriber, subscriber_root, details, subscriber_logs, "final_cleanup", readers,
                ))
            except Exception as error:
                failures.append(f"Subscriber cleanup failed: {error}")
            details["failures"] = failures
            self.write_metadata(metadata_file, details)

        if failures:
            return self.fail_result(reason="; ".join(failures), artifacts=artifacts, details=details)
        return self.pass_result(artifacts=artifacts, details=details)
