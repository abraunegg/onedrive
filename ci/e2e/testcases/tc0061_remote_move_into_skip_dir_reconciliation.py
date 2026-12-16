from __future__ import annotations

import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from testcases.monitor_case_base import MonitorModeTestCaseBase
from testcases.remote_move_identity import snapshot_remote_identities, check_remote_identity_transition
from framework.context import E2EContext
from framework.manifest import build_manifest, write_manifest
from framework.result import TestResult
from framework.pdf import REVISION_0 as PDF_REVISION_0, create_random_pdf_pair, validate_pdf_pair, rename_pdf_pair, large_pdf_relative, pdf_pair_any_exists, pdf_pair_all_files
from framework.image import REVISION_0 as IMAGE_REVISION_0, create_random_image_set, validate_image_set, rename_image_set, image_set_relatives, image_set_any_exists, image_set_all_files
from framework.utils import command_to_string, reset_directory, run_command, write_text_file
from framework.xlsx import REVISION_0, create_random_xlsx_pair, validate_xlsx_pair, rename_xlsx_pair, large_xlsx_relative, xlsx_pair_any_exists, xlsx_pair_all_files


class TestCase0061RemoteMoveIntoSkipDirReconciliation(MonitorModeTestCaseBase):
    XLSX_PAYLOAD_ROWS = 32
    case_id = "0061"
    name = "remote move into skip_dir removes stale local source files"
    description = (
        "Validate that an existing skip_dir-configured client removes stale local "
        "source files after a second synced endpoint moves those files from an "
        "included path into a skipped path, while preserving unrelated files that "
        "remain in the original source directory"
    )

    SYNC_COMPLETE_PATTERN = "Sync with Microsoft OneDrive is complete"

    def _build_skip_config_text(self, sync_dir: Path, skipped_relative: str) -> str:
        return self._build_config_text(
            sync_dir,
            sync_dir.parent / "linux-skip-client-app-logs",
            extra_config_lines=[
                f'skip_dir = "{skipped_relative}"',
                'skip_dir_strict_match = "true"',
            ],
        )

    def _build_mutator_monitor_config_text(self, sync_dir: Path, app_log_dir: Path) -> str:
        # This testcase uses the mutator as the remote-side synced endpoint.
        # The shared monitor config keeps WebSocket disabled so the online move is
        # driven by local inotify move detection rather than remote notification timing.
        return self._build_config_text(sync_dir, app_log_dir)

    def _build_unfiltered_config_text(self, sync_dir: Path) -> str:
        return (
            "# tc0061 unfiltered remote truth verifier config\n"
            f'sync_dir = "{sync_dir}"\n'
            'bypass_data_preservation = "true"\n'
        )

    def _run_phase(
        self,
        *,
        context: E2EContext,
        command: list[str],
        stdout_file: Path,
        stderr_file: Path,
        details: dict[str, object],
        detail_key: str,
    ):
        context.log(f"Executing Test Case {self.case_id} {detail_key}: {command_to_string(command)}")
        result = run_command(command, cwd=context.repo_root)
        write_text_file(stdout_file, result.stdout)
        write_text_file(stderr_file, result.stderr)
        details[f"{detail_key}_returncode"] = result.returncode
        return result

    def _list_files_under(self, root: Path) -> list[str]:
        if not root.exists():
            return []
        return sorted(str(path.relative_to(root)) for path in root.rglob("*") if path.is_file())

    def _contains_bad_monitor_move_side_effects(self, log_segment: str) -> list[str]:
        bad_markers = [
            "Trying to delete this item as requested:",
            "The local item has been deleted:",
            "Uploading new file:",
            "Uploading changed file:",
            "Deleted local items to delete on Microsoft OneDrive:",
        ]
        return [marker for marker in bad_markers if marker in log_segment]

    def _wait_for_stdout_growth_patterns(
        self,
        stdout_file: Path,
        *,
        start_offset: int,
        required_patterns: list[str],
        timeout_seconds: int = 180,
        poll_interval: float = 0.5,
    ) -> tuple[bool, str]:
        import time

        deadline = time.time() + timeout_seconds
        latest_segment = ""

        while time.time() < deadline:
            content = self._read_stdout(stdout_file)
            latest_segment = content[start_offset:]
            if all(self._monitor_output_contains(latest_segment, pattern) for pattern in required_patterns):
                return True, latest_segment
            time.sleep(poll_interval)

        return False, latest_segment

    def run(self, context: E2EContext) -> TestResult:
        layout = self.prepare_case_layout(
            context,
            case_dir_name="tc0061",
            ensure_refresh_token=True,
        )
        case_work_dir = layout.work_dir
        case_log_dir = layout.log_dir
        state_dir = layout.state_dir

        linux_sync_root = case_work_dir / "linux-skip-client-syncroot"
        mutator_sync_root = case_work_dir / "remote-mutator-syncroot"
        verify_sync_root = case_work_dir / "remote-truth-verify-syncroot"

        linux_conf = case_work_dir / "conf-linux-skip-client"
        mutator_conf = case_work_dir / "conf-remote-mutator"
        verify_conf = case_work_dir / "conf-remote-truth-verify"
        mutator_app_log_dir = case_log_dir / "mutator-app-logs"

        reset_directory(linux_sync_root)
        reset_directory(mutator_sync_root)
        reset_directory(verify_sync_root)

        root_name = f"ZZ_E2E_TC0061_{context.run_id}_{os.getpid()}"
        dcim_relative = f"{root_name}/Pictures/DCIM"
        archive_relative = f"{root_name}/Pictures/Archive"
        archive_2025_relative = f"{archive_relative}/2025"
        skipped_relative = archive_relative
        # Separate small native-delta scope avoids downloading the realistic fixtures twice.
        native_scope = f"{root_name}/Native"
        native_archive = f"{native_scope}/Archive"
        album_source = f"{native_scope}/Album"
        album_destination = f"{native_archive}/Album"
        album_payload = {f"{album_source}/top.txt": "TC0061 directory move\n",
                         f"{album_source}/Nested/child.txt": "TC0061 nested payload\n"}
        album_paths = [album_source, f"{album_source}/Nested", f"{album_source}/EmptyChild", *album_payload]
        native_anchor = f"{native_scope}/anchor.txt"
        native_control = f"{native_archive}/local-only.txt"
        status_only_dir = f"{native_archive}/StatusOnly/Nested"
        status_only_file = f"{status_only_dir}/status.txt"
        status_only_content = "Excluded online status control\n"
        native_sync_root = case_work_dir / "native-skip-client-syncroot"
        native_conf = case_work_dir / "conf-native-skip-client"
        reset_directory(native_sync_root)

        # Keep one file behind in DCIM to model Norbert's clarified case:
        # only selected files are moved out to the skipped archive path, while
        # the source directory remains valid because it still contains other
        # synced content.
        moved_source_files = {
            f"{dcim_relative}/photo-001.txt": "TC0061 photo 001\n",
            f"{dcim_relative}/photo-002.txt": "TC0061 photo 002\n",
            f"{dcim_relative}/photo-003.txt": "TC0061 photo 003\n",
        }
        retained_source_files = {
            f"{dcim_relative}/keep-synced.txt": "TC0061 file intentionally retained in DCIM\n",
        }
        source_files = {**moved_source_files, **retained_source_files}
        moved_files = {
            path.replace(dcim_relative, archive_2025_relative, 1): content
            for path, content in moved_source_files.items()
        }
        xlsx_source_relative = f"{dcim_relative}/move-real-workbook.xlsx"
        xlsx_destination_relative = xlsx_source_relative.replace(dcim_relative, archive_2025_relative, 1)
        pdf_source_relative = f"{dcim_relative}/move-real-document.pdf"
        pdf_destination_relative = pdf_source_relative.replace(dcim_relative, archive_2025_relative, 1)
        image_source_relative = f"{dcim_relative}/move-real-image.png"
        image_destination_relative = image_source_relative.replace(dcim_relative, archive_2025_relative, 1)
        xlsx_source_path = linux_sync_root / xlsx_source_relative
        xlsx_destination_path = linux_sync_root / xlsx_destination_relative
        pdf_source_path = linux_sync_root / pdf_source_relative
        pdf_destination_path = linux_sync_root / pdf_destination_relative
        mutator_xlsx_source_path = mutator_sync_root / xlsx_source_relative
        mutator_xlsx_destination_path = mutator_sync_root / xlsx_destination_relative
        mutator_pdf_source_path = mutator_sync_root / pdf_source_relative
        mutator_pdf_destination_path = mutator_sync_root / pdf_destination_relative
        verify_xlsx_source_path = verify_sync_root / xlsx_source_relative
        verify_xlsx_destination_path = verify_sync_root / xlsx_destination_relative
        verify_pdf_source_path = verify_sync_root / pdf_source_relative
        verify_pdf_destination_path = verify_sync_root / pdf_destination_relative
        image_source_path = linux_sync_root / image_source_relative
        image_destination_path = linux_sync_root / image_destination_relative
        mutator_image_source_path = mutator_sync_root / image_source_relative
        mutator_image_destination_path = mutator_sync_root / image_destination_relative
        verify_image_source_path = verify_sync_root / image_source_relative
        verify_image_destination_path = verify_sync_root / image_destination_relative
        xlsx_seed = f"{context.run_id}:{context.e2e_target}:TC0061:{os.getpid()}"
        pdf_seed = f"{xlsx_seed}:pdf"
        image_seed = f"{xlsx_seed}:image"

        context.prepare_minimal_config_dir(
            linux_conf,
            self._build_skip_config_text(linux_sync_root, f"{skipped_relative}|{native_archive}"),
        )
        context.prepare_minimal_config_dir(
            mutator_conf,
            self._build_mutator_monitor_config_text(mutator_sync_root, mutator_app_log_dir),
        )
        context.prepare_minimal_config_dir(
            verify_conf,
            self._build_unfiltered_config_text(verify_sync_root),
        )

        context.prepare_minimal_config_dir(
            native_conf,
            self._build_skip_config_text(native_sync_root, native_archive)
            .replace('bypass_data_preservation = "true"', 'bypass_data_preservation = "false"')
            .replace("linux-skip-client-app-logs", "native-skip-client-app-logs"),
        )
        write_text_file(native_conf / "sync_list", f"/{native_scope}/\n")
        for relative_path, content in {**source_files, **album_payload, native_anchor: "Native anchor\n"}.items():
            write_text_file(linux_sync_root / relative_path, content)
        (linux_sync_root / album_source / "EmptyChild").mkdir(parents=True, exist_ok=True)
        generated_xlsx = create_random_xlsx_pair(
            xlsx_source_path,
            xlsx_seed,
            revision=REVISION_0,
            payload_rows=self.XLSX_PAYLOAD_ROWS,
            title="TC0061 remote move into skip_dir workbook",
        )
        generated_pdf = create_random_pdf_pair(
            pdf_source_path,
            pdf_seed,
            revision=PDF_REVISION_0,
            title="TC0061 remote move into skip_dir PDF",
        )
        generated_images = create_random_image_set(
            image_source_path,
            image_seed,
            revision=IMAGE_REVISION_0,
            title="TC0061 remote move into skip_dir images",
        )

        phase_files = {
            "seed": (case_log_dir / "phase1_linux_seed_stdout.log", case_log_dir / "phase1_linux_seed_stderr.log"),
            "mutator_download": (case_log_dir / "phase2_mutator_download_stdout.log", case_log_dir / "phase2_mutator_download_stderr.log"),
            "mutator_prepare_archive": (case_log_dir / "phase2b_mutator_prepare_archive_stdout.log", case_log_dir / "phase2b_mutator_prepare_archive_stderr.log"),
            "mutator_monitor": (case_log_dir / "phase3_mutator_monitor_stdout.log", case_log_dir / "phase3_mutator_monitor_stderr.log"),
            "reconcile": (case_log_dir / "phase4_linux_skip_reconcile_stdout.log", case_log_dir / "phase4_linux_skip_reconcile_stderr.log"),
            **{phase: (case_log_dir / f"{phase}_stdout.log", case_log_dir / f"{phase}_stderr.log")
               for phase in ("native_baseline", "native_status_baseline", "status_seed", "native_status_excluded",
                             "native_status_pending_move", "native_reconcile", "native_repeat", "native_status_converged")},
            "verify": (case_log_dir / "phase5_remote_truth_verify_stdout.log", case_log_dir / "phase5_remote_truth_verify_stderr.log"),
        }

        linux_manifest_file = state_dir / "linux_skip_client_manifest_after_reconcile.txt"
        verify_manifest_file = state_dir / "remote_truth_manifest.txt"
        metadata_file = state_dir / "metadata.txt"

        artifacts = [
            *(str(path) for pair in phase_files.values() for path in pair),
            str(linux_manifest_file),
            str(verify_manifest_file),
            str(metadata_file),
            str(mutator_app_log_dir),
            str(native_conf / "sync_list"),
        ]

        details: dict[str, object] = {
            "root_name": root_name,
            "native_scope": native_scope,
            "native_archive": native_archive,
            "album_source": album_source,
            "album_destination": album_destination,
            "dcim_relative": dcim_relative,
            "archive_relative": archive_relative,
            "archive_2025_relative": archive_2025_relative,
            "skipped_relative": skipped_relative,
            "source_files": sorted(source_files),
            "moved_source_files": sorted(moved_source_files),
            "retained_source_files": sorted(retained_source_files),
            "moved_files": sorted(moved_files),
            "xlsx_source_relative": xlsx_source_relative,
            "xlsx_large_source_relative": large_xlsx_relative(xlsx_source_relative),
            "xlsx_destination_relative": xlsx_destination_relative,
            "xlsx_large_destination_relative": large_xlsx_relative(xlsx_destination_relative),
            "pdf_source_relative": pdf_source_relative,
            "pdf_large_source_relative": large_pdf_relative(pdf_source_relative),
            "pdf_destination_relative": pdf_destination_relative,
            "pdf_large_destination_relative": large_pdf_relative(pdf_destination_relative),
            "image_source_relatives": image_set_relatives(image_source_relative),
            "image_destination_relatives": image_set_relatives(image_destination_relative),
            "xlsx_seed": xlsx_seed,
            "pdf_seed": pdf_seed,
            "image_seed": image_seed,
            "xlsx_payload_rows": self.XLSX_PAYLOAD_ROWS,
            "generated_xlsx_size": int(generated_xlsx["size_bytes"]),
            "generated_large_xlsx_size": int(generated_xlsx["large_size_bytes"]),
            "generated_pdf_size": int(generated_pdf["size_bytes"]),
            "generated_large_pdf_size": int(generated_pdf["large_size_bytes"]),
            "generated_image_sizes": {k: int(v) for k, v in generated_images.items() if k.endswith("_size_bytes")},
            "linux_sync_root": str(linux_sync_root),
            "mutator_sync_root": str(mutator_sync_root),
            "verify_sync_root": str(verify_sync_root),
            "linux_conf": str(linux_conf),
            "mutator_conf": str(mutator_conf),
            "verify_conf": str(verify_conf),
            "linux_items_db": str(linux_conf / "items.sqlite3"),
            "mutator_items_db": str(mutator_conf / "items.sqlite3"),
            "mutator_websocket_disabled": True,
        }

        # Phase 1: seed the remote source path using the same skip_dir-configured
        # Linux client that will later reconcile. This establishes the real local
        # root + items.sqlite3 baseline for /Pictures/DCIM before the remote move.
        seed_command = [
            context.onedrive_bin,
            "--display-running-config",
            "--sync",
            "--verbose",
            "--resync",
            "--resync-auth",
            "--single-directory",
            root_name,
            "--confdir",
            str(linux_conf),
        ]
        seed_result = self._run_phase(
            context=context,
            command=seed_command,
            stdout_file=phase_files["seed"][0],
            stderr_file=phase_files["seed"][1],
            details=details,
            detail_key="phase1_linux_seed",
        )
        if seed_result.returncode != 0:
            self._write_metadata(metadata_file, details)
            return self.fail_result(self.case_id, self.name, f"Linux seed phase failed with status {seed_result.returncode}", artifacts, details)

        details["linux_items_db_exists_after_seed"] = (linux_conf / "items.sqlite3").is_file()
        details["linux_source_files_exist_after_seed"] = {
            relative: (linux_sync_root / relative).is_file() for relative in source_files
        }
        details["linux_xlsx_validation_error_after_seed"] = (
            validate_xlsx_pair(xlsx_source_path, REVISION_0)
            if xlsx_pair_all_files(xlsx_source_path)
            else "Seeded XLSX pair is missing after phase 1"
        )
        details["linux_pdf_validation_error_after_seed"] = (
            validate_pdf_pair(pdf_source_path, PDF_REVISION_0)
            if pdf_pair_all_files(pdf_source_path)
            else "Seeded PDF pair is missing after phase 1"
        )
        details["linux_image_validation_error_after_seed"] = (
            validate_image_set(image_source_path, IMAGE_REVISION_0)
            if image_set_all_files(image_source_path)
            else "Seeded image set is missing after phase 1"
        )
        if details["linux_xlsx_validation_error_after_seed"]:
            self._write_metadata(metadata_file, details)
            return self.fail_result(
                self.case_id,
                self.name,
                f"Linux seed phase did not leave a valid XLSX pair: {details['linux_xlsx_validation_error_after_seed']}",
                artifacts,
                details,
            )
        if details["linux_image_validation_error_after_seed"]:
            self._write_metadata(metadata_file, details)
            return self.fail_result(
                self.case_id,
                self.name,
                f"Linux seed phase did not leave a valid image set: {details['linux_image_validation_error_after_seed']}",
                artifacts,
                details,
            )
        if details["linux_pdf_validation_error_after_seed"]:
            self._write_metadata(metadata_file, details)
            return self.fail_result(
                self.case_id,
                self.name,
                f"Linux seed phase did not leave a valid PDF pair: {details['linux_pdf_validation_error_after_seed']}",
                artifacts,
                details,
            )

        # Phase 2: create an unfiltered second-client view of the remote tree.
        # This represents the machine / OneDrive endpoint that will perform the move.
        mutator_download_command = [
            context.onedrive_bin,
            "--display-running-config",
            "--sync",
            "--download-only",
            "--verbose",
            "--resync",
            "--resync-auth",
            "--single-directory",
            root_name,
            "--confdir",
            str(mutator_conf),
        ]
        mutator_download_result = self._run_phase(
            context=context,
            command=mutator_download_command,
            stdout_file=phase_files["mutator_download"][0],
            stderr_file=phase_files["mutator_download"][1],
            details=details,
            detail_key="phase2_mutator_download",
        )
        if mutator_download_result.returncode != 0:
            self._write_metadata(metadata_file, details)
            return self.fail_result(self.case_id, self.name, f"Mutator download phase failed with status {mutator_download_result.returncode}", artifacts, details)

        details["mutator_items_db_exists_after_download"] = (mutator_conf / "items.sqlite3").is_file()

        for source_relative in source_files:
            source_path = mutator_sync_root / source_relative
            if not source_path.is_file():
                self._write_metadata(metadata_file, details)
                return self.fail_result(self.case_id, self.name, f"Mutator did not download expected source before move: {source_relative}", artifacts, details)
        details["mutator_xlsx_validation_error_after_download"] = (
            validate_xlsx_pair(mutator_xlsx_source_path, REVISION_0)
            if xlsx_pair_all_files(mutator_xlsx_source_path)
            else "Mutator did not download the expected XLSX pair before move"
        )
        details["mutator_pdf_validation_error_after_download"] = (
            validate_pdf_pair(mutator_pdf_source_path, PDF_REVISION_0)
            if pdf_pair_all_files(mutator_pdf_source_path)
            else "Mutator did not download the expected PDF pair before move"
        )
        details["mutator_image_validation_error_after_download"] = (
            validate_image_set(mutator_image_source_path, IMAGE_REVISION_0)
            if image_set_all_files(mutator_image_source_path)
            else "Mutator did not download the expected image set before move"
        )
        if details["mutator_xlsx_validation_error_after_download"]:
            self._write_metadata(metadata_file, details)
            return self.fail_result(
                self.case_id,
                self.name,
                f"Mutator XLSX baseline is invalid before move: {details['mutator_xlsx_validation_error_after_download']}",
                artifacts,
                details,
            )
        if details["mutator_image_validation_error_after_download"]:
            self._write_metadata(metadata_file, details)
            return self.fail_result(
                self.case_id,
                self.name,
                f"Mutator image baseline is invalid before move: {details['mutator_image_validation_error_after_download']}",
                artifacts,
                details,
            )
        if details["mutator_pdf_validation_error_after_download"]:
            self._write_metadata(metadata_file, details)
            return self.fail_result(
                self.case_id,
                self.name,
                f"Mutator PDF baseline is invalid before move: {details['mutator_pdf_validation_error_after_download']}",
                artifacts,
                details,
            )

        # Phase 2b: create only the destination archive directory before
        # starting monitor. This is important because monitor/inotify must have
        # the destination tree under watch before the file moves occur. Do not
        # create any destination files here; the file moves themselves must be
        # produced by monitor-mode local move handling.
        (mutator_sync_root / archive_2025_relative).mkdir(parents=True, exist_ok=True)
        (mutator_sync_root / native_archive).mkdir(parents=True, exist_ok=True)
        mutator_prepare_archive_command = [
            context.onedrive_bin,
            "--display-running-config",
            "--sync",
            "--verbose",
            "--single-directory",
            root_name,
            "--confdir",
            str(mutator_conf),
        ]
        mutator_prepare_archive_result = self._run_phase(
            context=context,
            command=mutator_prepare_archive_command,
            stdout_file=phase_files["mutator_prepare_archive"][0],
            stderr_file=phase_files["mutator_prepare_archive"][1],
            details=details,
            detail_key="phase2b_mutator_prepare_archive",
        )
        if mutator_prepare_archive_result.returncode != 0:
            self._write_metadata(metadata_file, details)
            return self.fail_result(self.case_id, self.name, f"Mutator archive directory preparation failed with status {mutator_prepare_archive_result.returncode}", artifacts, details)

        for moved_relative in moved_files:
            if (mutator_sync_root / moved_relative).exists():
                self._write_metadata(metadata_file, details)
                return self.fail_result(self.case_id, self.name, f"Mutator destination file unexpectedly exists before monitor move: {moved_relative}", artifacts, details)
        if xlsx_pair_any_exists(mutator_xlsx_destination_path):
            self._write_metadata(metadata_file, details)
            return self.fail_result(self.case_id, self.name, f"Mutator XLSX destination unexpectedly exists before monitor move: {xlsx_destination_relative}", artifacts, details)
        if image_set_any_exists(mutator_image_destination_path):
            self._write_metadata(metadata_file, details)
            return self.fail_result(self.case_id, self.name, f"Mutator image destination unexpectedly exists before monitor move: {image_destination_relative}", artifacts, details)
        if pdf_pair_any_exists(mutator_pdf_destination_path):
            self._write_metadata(metadata_file, details)
            return self.fail_result(self.case_id, self.name, f"Mutator PDF destination unexpectedly exists before monitor move: {pdf_destination_relative}", artifacts, details)

        # Native receiver: broad sync_list isolates this small subtree, but includes
        # BOTH move locations. Only skip_dir excludes the destination.
        native_command = [context.onedrive_bin, "--display-running-config", "--sync",
                          "--verbose", "--verbose", "--confdir", str(native_conf)]
        native_baseline = self._run_phase(
            context=context, command=native_command + ["--download-only", "--resync", "--resync-auth"],
            stdout_file=phase_files["native_baseline"][0], stderr_file=phase_files["native_baseline"][1],
            details=details, detail_key="native_baseline",
        )
        try:
            mutator_before = snapshot_remote_identities(mutator_conf / "items.sqlite3", root_name)
            native_before = snapshot_remote_identities(native_conf / "items.sqlite3", root_name)
            if native_baseline.returncode != 0:
                raise RuntimeError("Native baseline failed")
            if not all(path in mutator_before and native_before.get(path) == mutator_before[path] for path in album_paths):
                raise RuntimeError("Missing original tracked directory/descendant IDs")
            if not all((native_sync_root / path).read_text(encoding="utf-8") == content for path, content in album_payload.items()):
                raise RuntimeError("Native baseline content mismatch")
            if not (native_sync_root / album_source / "EmptyChild").is_dir() or (native_sync_root / native_archive).exists():
                raise RuntimeError("Native baseline missing empty directory or downloaded excluded archive")
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
            self._write_metadata(metadata_file, details)
            return self.fail_result(self.case_id, self.name, str(error), artifacts, details)
        write_text_file(native_sync_root / native_control, "Excluded local data must survive\n")

        # Status must use the same skip_dir ancestor evaluation as native delta.
        # Keep the receiver's cursor unchanged so the excluded-only changes are
        # still pending when the subsequent tracked directory move is assessed.
        status_command = ["--display-sync-status" if arg == "--sync" else arg for arg in native_command]

        def check_native_status(phase: str, pending_move: bool = False, expect_excluded: bool = False) -> list[str]:
            result = self._run_phase(
                context=context, command=status_command,
                stdout_file=phase_files[phase][0], stderr_file=phase_files[phase][1],
                details=details, detail_key=phase,
            )
            output = result.stdout + "\n" + result.stderr
            expected_status = "NOT IN SYNC" if pending_move else "IN SYNC"
            failures = []
            if result.returncode != 0 or f"Overall status: {expected_status}" not in output:
                failures.append(f"{phase}: expected {expected_status}")
            if "No pending local changes detected." not in output:
                failures.append(f"{phase}: unexpected pending local changes")
            if pending_move:
                for label, value in (("Pending remote items", 1), ("Deleted items", 0), ("New files", 0),
                                     ("New directories", 0), ("Files requiring download", 0), ("Moved or renamed items", 1)):
                    if not re.search(rf"^(?:DEBUG:\s*)?\s*{re.escape(label)}:\s+{value}\s*$", output, re.MULTILINE):
                        failures.append(f"{phase}: expected {label}: {value}")
                if "Approximate download data:" in output:
                    failures.append(f"{phase}: unexpected download estimate")
            elif "No pending remote changes detected." not in output:
                failures.append(f"{phase}: unexpected pending remote changes")
            # The nested directory and its file each produce the same parent-path
            # exclusion diagnostic. Require both so an empty delta cannot pass.
            if expect_excluded and output.count(f"Skipping path - excluded by skip_dir config: /{status_only_dir}\n") < 2:
                failures.append(f"{phase}: excluded directory/file delta evidence missing")
            details[f"{phase}_failures"] = failures
            return failures

        status_failures = check_native_status("native_status_baseline")
        if not status_failures:
            write_text_file(mutator_sync_root / status_only_file, status_only_content)
            status_seed = self._run_phase(
                context=context, command=mutator_prepare_archive_command + ["--upload-only"],
                stdout_file=phase_files["status_seed"][0], stderr_file=phase_files["status_seed"][1],
                details=details, detail_key="status_seed",
            )
            if status_seed.returncode != 0:
                status_failures.append("Failed to seed excluded online status control")
            else:
                status_failures.extend(check_native_status("native_status_excluded", expect_excluded=True))
        if status_failures:
            self._write_metadata(metadata_file, details)
            return self.fail_result(self.case_id, self.name, "; ".join(status_failures), artifacts, details)

        # Phase 3: run the mutator as a real synced endpoint in --monitor mode,
        # then move the local files while monitor is active. This avoids the
        # standalone --sync delete + upload path and validates that the online
        # change is produced by monitor local-move handling.
        mutator_monitor_command = [
            context.onedrive_bin,
            "--display-running-config",
            "--monitor",
            "--verbose",
            "--verbose",
            "--single-directory",
            root_name,
            "--confdir",
            str(mutator_conf),
        ]
        context.log(f"Executing Test Case {self.case_id} phase3_mutator_monitor: {command_to_string(mutator_monitor_command)}")
        process, initial_sync_complete = self._launch_monitor_process(
            context,
            mutator_monitor_command,
            phase_files["mutator_monitor"][0],
            phase_files["mutator_monitor"][1],
            startup_timeout_seconds=300,
        )

        mutator_move_processed = False
        mutator_post_move_log_segment = ""
        try:
            details["mutator_monitor_initial_sync_complete"] = initial_sync_complete
            if not initial_sync_complete:
                self._write_metadata(metadata_file, details)
                return self.fail_result(
                    self.case_id,
                    self.name,
                    "Mutator monitor did not complete initial sync before local moves",
                    artifacts,
                    details,
                )

            initial_stdout = self._read_stdout(phase_files["mutator_monitor"][0])
            mutation_log_start_offset = len(initial_stdout)
            details["mutator_move_log_start_offset"] = mutation_log_start_offset
            details["mutator_initial_sync_complete_count_before_moves"] = initial_stdout.count(self.SYNC_COMPLETE_PATTERN)

            required_move_patterns: list[str] = []
            move_results: dict[str, bool] = {}
            current_log_offset = mutation_log_start_offset

            for source_relative in sorted(moved_source_files):
                destination_relative = source_relative.replace(dcim_relative, archive_2025_relative, 1)
                source_path = mutator_sync_root / source_relative
                destination_path = mutator_sync_root / destination_relative
                destination_path.parent.mkdir(parents=True, exist_ok=True)

                context.log(f"Test Case {self.case_id}: mutator monitor moving local file: {source_relative} -> {destination_relative}")
                source_path.rename(destination_path)

                per_file_required_patterns = [
                    f"[M] Local item moved: ./{source_relative} -> ./{destination_relative}",
                    f"Moving ./{source_relative} to ./{destination_relative}",
                ]
                required_move_patterns.extend(per_file_required_patterns)

                per_file_processed, per_file_segment = self._wait_for_stdout_growth_patterns(
                    phase_files["mutator_monitor"][0],
                    start_offset=current_log_offset,
                    required_patterns=per_file_required_patterns,
                    timeout_seconds=180,
                )
                mutator_post_move_log_segment += per_file_segment
                move_results[source_relative] = per_file_processed
                current_log_offset = len(self._read_stdout(phase_files["mutator_monitor"][0]))

                if not per_file_processed:
                    break

            xlsx_move_processed = False
            if all(move_results.get(relative, False) for relative in sorted(moved_source_files)):
                context.log(
                    f"Test Case {self.case_id}: mutator monitor moving local XLSX pair: "
                    f"{xlsx_source_relative} -> {xlsx_destination_relative}"
                )
                mutator_xlsx_destination_path.parent.mkdir(parents=True, exist_ok=True)
                rename_xlsx_pair(mutator_xlsx_source_path, mutator_xlsx_destination_path)
                xlsx_required_patterns = [
                    f"[M] Local item moved: ./{xlsx_source_relative} -> ./{xlsx_destination_relative}",
                    f"Moving ./{xlsx_source_relative} to ./{xlsx_destination_relative}",
                    f"[M] Local item moved: ./{large_xlsx_relative(xlsx_source_relative)} -> ./{large_xlsx_relative(xlsx_destination_relative)}",
                    f"Moving ./{large_xlsx_relative(xlsx_source_relative)} to ./{large_xlsx_relative(xlsx_destination_relative)}",
                ]
                required_move_patterns.extend(xlsx_required_patterns)
                xlsx_move_processed, xlsx_move_segment = self._wait_for_stdout_growth_patterns(
                    phase_files["mutator_monitor"][0],
                    start_offset=current_log_offset,
                    required_patterns=xlsx_required_patterns,
                    timeout_seconds=180,
                )
                mutator_post_move_log_segment += xlsx_move_segment

            pdf_move_processed = False
            if all(move_results.get(relative, False) for relative in sorted(moved_source_files)) and xlsx_move_processed:
                context.log(
                    f"Test Case {self.case_id}: mutator monitor moving local PDF pair: "
                    f"{pdf_source_relative} -> {pdf_destination_relative}"
                )
                current_log_offset = len(self._read_stdout(phase_files["mutator_monitor"][0]))
                mutator_pdf_destination_path.parent.mkdir(parents=True, exist_ok=True)
                rename_pdf_pair(mutator_pdf_source_path, mutator_pdf_destination_path)
                pdf_required_patterns = [
                    f"[M] Local item moved: ./{pdf_source_relative} -> ./{pdf_destination_relative}",
                    f"Moving ./{pdf_source_relative} to ./{pdf_destination_relative}",
                    f"[M] Local item moved: ./{large_pdf_relative(pdf_source_relative)} -> ./{large_pdf_relative(pdf_destination_relative)}",
                    f"Moving ./{large_pdf_relative(pdf_source_relative)} to ./{large_pdf_relative(pdf_destination_relative)}",
                ]
                required_move_patterns.extend(pdf_required_patterns)
                pdf_move_processed, pdf_move_segment = self._wait_for_stdout_growth_patterns(
                    phase_files["mutator_monitor"][0],
                    start_offset=current_log_offset,
                    required_patterns=pdf_required_patterns,
                    timeout_seconds=180,
                )
                mutator_post_move_log_segment += pdf_move_segment

            image_move_processed = False
            if all(move_results.get(relative, False) for relative in sorted(moved_source_files)) and xlsx_move_processed and pdf_move_processed:
                context.log(
                    f"Test Case {self.case_id}: mutator monitor moving local image set: "
                    f"{image_source_relative} -> {image_destination_relative}"
                )
                current_log_offset = len(self._read_stdout(phase_files["mutator_monitor"][0]))
                mutator_image_destination_path.parent.mkdir(parents=True, exist_ok=True)
                rename_image_set(mutator_image_source_path, mutator_image_destination_path)
                image_sources = image_set_relatives(image_source_relative)
                image_destinations = image_set_relatives(image_destination_relative)
                image_required_patterns: list[str] = []
                for label in image_sources:
                    image_required_patterns.extend([
                        f"[M] Local item moved: ./{image_sources[label]} -> ./{image_destinations[label]}",
                        f"Moving ./{image_sources[label]} to ./{image_destinations[label]}",
                    ])
                required_move_patterns.extend(image_required_patterns)
                image_move_processed, image_move_segment = self._wait_for_stdout_growth_patterns(
                    phase_files["mutator_monitor"][0],
                    start_offset=current_log_offset,
                    required_patterns=image_required_patterns,
                    timeout_seconds=180,
                )
                mutator_post_move_log_segment += image_move_segment

            album_move_processed = False
            if all(move_results.get(relative, False) for relative in sorted(moved_source_files)) and xlsx_move_processed and pdf_move_processed and image_move_processed:
                current_log_offset = len(self._read_stdout(phase_files["mutator_monitor"][0]))
                (mutator_sync_root / album_source).rename(mutator_sync_root / album_destination)
                album_move_processed, album_segment = self._wait_for_stdout_growth_patterns(
                    phase_files["mutator_monitor"][0], start_offset=current_log_offset,
                    required_patterns=[f"[M] Local item moved: ./{album_source} -> ./{album_destination}",
                                       f"Moving ./{album_source} to ./{album_destination}"],
                )
                mutator_post_move_log_segment += album_segment
            details["mutator_album_move_processed"] = album_move_processed
            details["mutator_source_files_exist_after_local_move"] = {
                relative: (mutator_sync_root / relative).exists() for relative in source_files
            }
            details["mutator_destination_files_exist_after_local_move"] = {
                relative: (mutator_sync_root / relative).is_file() for relative in moved_files
            }
            details["mutator_xlsx_source_exists_after_local_move"] = xlsx_pair_any_exists(mutator_xlsx_source_path)
            details["mutator_xlsx_destination_exists_after_local_move"] = xlsx_pair_all_files(mutator_xlsx_destination_path)
            details["mutator_xlsx_destination_validation_error"] = (
                validate_xlsx_pair(mutator_xlsx_destination_path, REVISION_0)
                if xlsx_pair_all_files(mutator_xlsx_destination_path)
                else "Moved XLSX pair is missing after local move"
            )
            details["mutator_pdf_source_exists_after_local_move"] = pdf_pair_any_exists(mutator_pdf_source_path)
            details["mutator_pdf_destination_exists_after_local_move"] = pdf_pair_all_files(mutator_pdf_destination_path)
            details["mutator_pdf_destination_validation_error"] = (
                validate_pdf_pair(mutator_pdf_destination_path, PDF_REVISION_0)
                if pdf_pair_all_files(mutator_pdf_destination_path)
                else "Moved PDF pair is missing after local move"
            )
            details["mutator_image_source_exists_after_local_move"] = image_set_any_exists(mutator_image_source_path)
            details["mutator_image_destination_exists_after_local_move"] = image_set_all_files(mutator_image_destination_path)
            details["mutator_image_destination_validation_error"] = (
                validate_image_set(mutator_image_destination_path, IMAGE_REVISION_0)
                if image_set_all_files(mutator_image_destination_path)
                else "Moved image set is missing after local move"
            )
            details["mutator_required_move_patterns"] = required_move_patterns
            details["mutator_per_file_move_results"] = move_results
            details["mutator_xlsx_move_processed"] = xlsx_move_processed
            details["mutator_pdf_move_processed"] = pdf_move_processed
            details["mutator_image_move_processed"] = image_move_processed

            mutator_move_processed = (
                all(move_results.get(relative, False) for relative in sorted(moved_source_files))
                and xlsx_move_processed
                and pdf_move_processed
                and image_move_processed
                and album_move_processed
                and not details["mutator_xlsx_destination_validation_error"]
                and not details["mutator_pdf_destination_validation_error"]
                and not details["mutator_image_destination_validation_error"]
            )
            details["mutator_move_processed"] = mutator_move_processed
            details["mutator_post_move_bad_markers"] = self._contains_bad_monitor_move_side_effects(mutator_post_move_log_segment)
            details["mutator_post_move_log_segment_length"] = len(mutator_post_move_log_segment)
        finally:
            self._shutdown_monitor_process(process, details)

        if not mutator_move_processed:
            self._write_metadata(metadata_file, details)
            return self.fail_result(
                self.case_id,
                self.name,
                "Mutator monitor did not log all local file move operations before shutdown",
                artifacts,
                details,
            )

        if details["mutator_post_move_bad_markers"]:
            self._write_metadata(metadata_file, details)
            return self.fail_result(
                self.case_id,
                self.name,
                f"Mutator monitor move processing logged delete/re-upload side effects: {details['mutator_post_move_bad_markers']}",
                artifacts,
                details,
            )

        # Phase 4: reconcile the original skip_dir-configured Linux client using
        # the same sync root and same items.sqlite3 state from phase 1. No --resync.
        reconcile_command = [
            context.onedrive_bin,
            "--display-running-config",
            "--sync",
            "--verbose",
            "--single-directory",
            root_name,
            "--confdir",
            str(linux_conf),
        ]
        reconcile_result = self._run_phase(
            context=context,
            command=reconcile_command,
            stdout_file=phase_files["reconcile"][0],
            stderr_file=phase_files["reconcile"][1],
            details=details,
            detail_key="phase4_linux_skip_reconcile",
        )

        # Native reconciliation uses the original database, no resync or single-directory.
        native_failures = check_native_status("native_status_pending_move", pending_move=True, expect_excluded=True)
        for phase in ("native_reconcile", "native_repeat"):
            result = self._run_phase(
                context=context, command=native_command,
                stdout_file=phase_files[phase][0], stderr_file=phase_files[phase][1],
                details=details, detail_key=phase,
            )
            output = result.stdout + "\n" + result.stderr
            if result.returncode != 0 or "Processing API Response Bundle:" not in output or "Finished processing self generated /delta" in output:
                native_failures.append(f"{phase}: native delta did not complete successfully")
            if not re.search(r"Config option 'download_only'\s*=\s*false", output) or not re.search(r"Config option 'resync'\s*=\s*false", output):
                native_failures.append(f"{phase}: receiver was not an ordinary bidirectional sync")
            if phase == "native_reconcile" and not re.search(
                r"Remote item moved outside skip_dir scope; removing previously synced local item: (?:\./)?" + re.escape(album_source) + r"(?:\s|$)", output
            ):
                native_failures.append(f"{phase}: missing skip_dir scope-exit diagnostic")
            if any(marker in output for marker in ("Deleting item from Microsoft OneDrive:", "Uploading new file:", "Uploading modified file:", "Uploading changed file:", "New directories to create on Microsoft OneDrive:", "New items to upload to Microsoft OneDrive:")):
                native_failures.append(f"{phase}: unexpected online mutation")
            if (native_sync_root / album_source).exists() or (native_sync_root / album_destination).exists() or self._list_files_under(native_sync_root / native_archive) != ["local-only.txt"]:
                native_failures.append(f"{phase}: stale source or excluded destination exists locally")
            try:
                for relative, content in ((native_anchor, "Native anchor\n"), (native_control, "Excluded local data must survive\n")):
                    if (native_sync_root / relative).read_text(encoding="utf-8") != content:
                        native_failures.append(f"{phase}: control content changed: {relative}")
                with closing(sqlite3.connect(f"file:{native_conf / 'items.sqlite3'}?mode=ro", uri=True)) as db:
                    stale = [item_id for drive_id, item_id in (native_before[path] for path in album_paths)
                             if db.execute("SELECT 1 FROM item WHERE driveId=? AND id=?", (drive_id, item_id)).fetchone()]
                    details[f"{phase}_stale_ids"] = stale
                    if stale or db.execute("PRAGMA integrity_check").fetchone() != ("ok",) or db.execute("PRAGMA foreign_key_check").fetchall():
                        native_failures.append(f"{phase}: stale identities or SQLite integrity failure")
                if snapshot_remote_identities(native_conf / "items.sqlite3", root_name).get(native_archive):
                    native_failures.append(f"{phase}: excluded archive tracked")
            except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
                native_failures.append(f"{phase}: {error}")
            if native_failures:
                break

        if not native_failures:
            native_failures.extend(check_native_status("native_status_converged"))

        # Phase 5: unfiltered verification only. This phase intentionally does not
        # use skip_dir because its purpose is to prove the remote truth still has
        # the moved archive files and no longer has the old DCIM files.
        verify_command = [
            context.onedrive_bin,
            "--display-running-config",
            "--sync",
            "--download-only",
            "--verbose",
            "--resync",
            "--resync-auth",
            "--single-directory",
            root_name,
            "--confdir",
            str(verify_conf),
        ]
        verify_result = self._run_phase(
            context=context,
            command=verify_command,
            stdout_file=phase_files["verify"][0],
            stderr_file=phase_files["verify"][1],
            details=details,
            detail_key="phase5_remote_truth_verify",
        )

        linux_manifest = build_manifest(linux_sync_root)
        verify_manifest = build_manifest(verify_sync_root)
        write_manifest(linux_manifest_file, linux_manifest)
        write_manifest(verify_manifest_file, verify_manifest)

        reconcile_output = phase_files["reconcile"][0].read_text(encoding="utf-8", errors="replace")
        reconcile_errors = phase_files["reconcile"][1].read_text(encoding="utf-8", errors="replace")
        reconcile_combined = reconcile_output + "\n" + reconcile_errors

        details.update(
            {
                "linux_manifest": linux_manifest,
                "verify_manifest": verify_manifest,
                "linux_dcim_exists_after_reconcile": (linux_sync_root / dcim_relative).exists(),
                "linux_archive_exists_after_reconcile": (linux_sync_root / archive_relative).exists(),
                "verify_dcim_exists": (verify_sync_root / dcim_relative).exists(),
                "verify_archive_2025_exists": (verify_sync_root / archive_2025_relative).exists(),
                "linux_source_dir_files_after_reconcile": self._list_files_under(linux_sync_root / dcim_relative),
                "linux_archive_dir_files_after_reconcile": self._list_files_under(linux_sync_root / archive_relative),
                "verify_source_dir_files": self._list_files_under(verify_sync_root / dcim_relative),
                "skip_dir_visible_in_reconcile_output": (
                    "skip_dir" in reconcile_combined and skipped_relative in reconcile_combined
                ),
                "archive_download_logged_in_reconcile": any(
                    self._monitor_output_contains(reconcile_combined, f"Downloading file: {moved_relative}")
                    for moved_relative in [*moved_files, xlsx_destination_relative, large_xlsx_relative(xlsx_destination_relative), pdf_destination_relative, large_pdf_relative(pdf_destination_relative), *image_set_relatives(image_destination_relative).values()]
                ),
                "linux_xlsx_source_exists_after_reconcile": xlsx_pair_any_exists(xlsx_source_path),
                "linux_xlsx_destination_exists_after_reconcile": xlsx_pair_any_exists(xlsx_destination_path),
                "verify_xlsx_source_exists": xlsx_pair_any_exists(verify_xlsx_source_path),
                "verify_xlsx_destination_validation_error": (
                    validate_xlsx_pair(verify_xlsx_destination_path, REVISION_0)
                    if xlsx_pair_all_files(verify_xlsx_destination_path)
                    else "Remote truth is missing the moved XLSX pair"
                ),
                "linux_pdf_source_exists_after_reconcile": pdf_pair_any_exists(pdf_source_path),
                "linux_pdf_destination_exists_after_reconcile": pdf_pair_any_exists(pdf_destination_path),
                "verify_pdf_source_exists": pdf_pair_any_exists(verify_pdf_source_path),
                "verify_pdf_destination_validation_error": (
                    validate_pdf_pair(verify_pdf_destination_path, PDF_REVISION_0)
                    if pdf_pair_all_files(verify_pdf_destination_path)
                    else "Remote truth is missing the moved PDF pair"
                ),
                "linux_image_source_exists_after_reconcile": image_set_any_exists(image_source_path),
                "linux_image_destination_exists_after_reconcile": image_set_any_exists(image_destination_path),
                "verify_image_source_exists": image_set_any_exists(verify_image_source_path),
                "verify_image_destination_validation_error": (
                    validate_image_set(verify_image_destination_path, IMAGE_REVISION_0)
                    if image_set_all_files(verify_image_destination_path)
                    else "Remote truth is missing the moved image set"
                ),
            }
        )
        self._write_metadata(metadata_file, details)

        failures: list[str] = native_failures
        if (linux_sync_root / album_source).exists() or (linux_sync_root / native_archive).exists():
            failures.append("Generated reconciliation retained stale album or downloaded its excluded destination")
        try:
            mutator_after = snapshot_remote_identities(mutator_conf / "items.sqlite3", root_name)
            remote_after = snapshot_remote_identities(verify_conf / "items.sqlite3", root_name)
            transitions = [(path, path.replace(album_source, album_destination, 1)) for path in album_paths]
            failures.extend(check_remote_identity_transition(mutator_before, mutator_after, remote_after, transitions, preserve_identity=True))
            for relative, content in album_payload.items():
                destination = relative.replace(album_source, album_destination, 1)
                if (verify_sync_root / destination).read_text(encoding="utf-8") != content:
                    failures.append(f"Remote album content mismatch: {destination}")
            if (verify_sync_root / status_only_file).read_text(encoding="utf-8") != status_only_content:
                failures.append("Remote excluded status control content changed")
            if (verify_sync_root / album_source).exists() or not (verify_sync_root / album_destination / "EmptyChild").is_dir() or (verify_sync_root / native_control).exists():
                failures.append("Remote album tree or excluded local control incorrect")
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
            failures.append(f"Remote album identity/payload verification: {error}")
        if reconcile_result.returncode != 0:
            failures.append(f"Linux skip_dir reconciliation failed with status {reconcile_result.returncode}")
        if verify_result.returncode != 0:
            failures.append(f"Remote truth verification failed with status {verify_result.returncode}")

        if not details["linux_items_db_exists_after_seed"]:
            failures.append("Linux skip client did not preserve items.sqlite3 after seed phase")
        if not details["mutator_items_db_exists_after_download"]:
            failures.append("Mutator client did not preserve items.sqlite3 after download phase")

        if not details["skip_dir_visible_in_reconcile_output"]:
            failures.append("Reconcile phase output did not show skip_dir active for the Linux client")

        if details["archive_download_logged_in_reconcile"]:
            failures.append("Linux skip_dir reconcile phase attempted to download skipped archive files")

        for source_relative in moved_source_files:
            if source_relative in linux_manifest or (linux_sync_root / source_relative).exists():
                failures.append(f"Linux skip client still contains stale moved source file after remote move into skip_dir: {source_relative}")
            if source_relative in verify_manifest or (verify_sync_root / source_relative).exists():
                failures.append(f"Remote truth still contains old moved source file after move: {source_relative}")

        if details["linux_xlsx_source_exists_after_reconcile"]:
            failures.append(f"Linux skip client still contains stale moved XLSX source after remote move into skip_dir: {xlsx_source_relative}")
        if details["verify_xlsx_source_exists"]:
            failures.append(f"Remote truth still contains old moved XLSX source after move: {xlsx_source_relative}")
        if details["linux_xlsx_destination_exists_after_reconcile"]:
            failures.append(f"Linux skip client downloaded skipped XLSX destination unexpectedly: {xlsx_destination_relative}")
        if details["verify_xlsx_destination_validation_error"]:
            failures.append(
                "Remote truth is missing or contains an invalid moved XLSX pair: "
                f"{details['verify_xlsx_destination_validation_error']}"
            )
        if details["linux_image_source_exists_after_reconcile"]:
            failures.append(f"Linux skip client still contains stale moved image source after remote move into skip_dir: {image_source_relative}")
        if details["verify_image_source_exists"]:
            failures.append(f"Remote truth still contains old moved image source after move: {image_source_relative}")
        if details["linux_image_destination_exists_after_reconcile"]:
            failures.append(f"Linux skip client downloaded skipped image destination unexpectedly: {image_destination_relative}")
        if details["verify_image_destination_validation_error"]:
            failures.append(
                "Remote truth is missing or contains an invalid moved image set: "
                f"{details['verify_image_destination_validation_error']}"
            )
        if details["linux_pdf_source_exists_after_reconcile"]:
            failures.append(f"Linux skip client still contains stale moved PDF source after remote move into skip_dir: {pdf_source_relative}")
        if details["verify_pdf_source_exists"]:
            failures.append(f"Remote truth still contains old moved PDF source after move: {pdf_source_relative}")
        if details["linux_pdf_destination_exists_after_reconcile"]:
            failures.append(f"Linux skip client downloaded skipped PDF destination unexpectedly: {pdf_destination_relative}")
        if details["verify_pdf_destination_validation_error"]:
            failures.append(
                "Remote truth is missing or contains an invalid moved PDF pair: "
                f"{details['verify_pdf_destination_validation_error']}"
            )

        for retained_relative, expected_content in retained_source_files.items():
            linux_retained_path = linux_sync_root / retained_relative
            verify_retained_path = verify_sync_root / retained_relative
            if not linux_retained_path.is_file():
                failures.append(f"Linux skip client removed retained source file unexpectedly: {retained_relative}")
            elif linux_retained_path.read_text(encoding="utf-8", errors="replace") != expected_content:
                failures.append(f"Linux skip client retained source content mismatch: {retained_relative}")
            if not verify_retained_path.is_file():
                failures.append(f"Remote truth is missing retained source file unexpectedly: {retained_relative}")
            elif verify_retained_path.read_text(encoding="utf-8", errors="replace") != expected_content:
                failures.append(f"Remote truth retained source content mismatch: {retained_relative}")

        expected_linux_source_dir_files = sorted(str(Path(relative).relative_to(dcim_relative)) for relative in retained_source_files)
        if details["linux_source_dir_files_after_reconcile"] != expected_linux_source_dir_files:
            failures.append(
                "Linux skip client source directory contents after reconcile are incorrect: "
                f"expected {expected_linux_source_dir_files}, got {details['linux_source_dir_files_after_reconcile']}"
            )
        if details["verify_source_dir_files"] != expected_linux_source_dir_files:
            failures.append(
                "Remote truth source directory contents after move are incorrect: "
                f"expected {expected_linux_source_dir_files}, got {details['verify_source_dir_files']}"
            )

        for moved_relative, expected_content in moved_files.items():
            linux_moved_path = linux_sync_root / moved_relative
            verify_moved_path = verify_sync_root / moved_relative
            if linux_moved_path.exists():
                failures.append(f"Linux skip client downloaded skipped destination unexpectedly: {moved_relative}")
            if moved_relative in linux_manifest:
                failures.append(f"Linux skip client manifest contains skipped destination unexpectedly: {moved_relative}")
            if not verify_moved_path.is_file():
                failures.append(f"Remote truth is missing moved skipped destination: {moved_relative}")
            elif verify_moved_path.read_text(encoding="utf-8", errors="replace") != expected_content:
                failures.append(f"Remote truth content mismatch for moved skipped destination: {moved_relative}")

        if details["linux_archive_dir_files_after_reconcile"]:
            failures.append(f"Linux skip client contains files under skipped archive directory: {details['linux_archive_dir_files_after_reconcile']}")

        self._write_metadata(metadata_file, details)
        if failures:
            return self.fail_result(self.case_id, self.name, "; ".join(failures), artifacts, details)

        return self.pass_result(self.case_id, self.name, artifacts, details)
