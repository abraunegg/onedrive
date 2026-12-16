from __future__ import annotations

from testcases.dotfile_scenario_support import (
    HIDDEN, RESYNC, VISIBLE, expected_payload, run_with_dotfile_scenarios,
)

import os
from pathlib import Path

from framework.context import E2EContext
from framework.manifest import build_manifest, write_manifest
from framework.pdf import create_random_pdf_pair, validate_pdf_pair, large_pdf_relative, pdf_pair_all_files
from framework.image import create_random_image_set, validate_image_set, image_set_relatives, image_set_all_files
from framework.result import TestResult
from framework.xlsx import REVISION_0, create_random_xlsx_pair, validate_xlsx_pair, large_xlsx_relative
from framework.utils import command_to_string, reset_directory, write_text_file
from testcases.monitor_case_base import MonitorModeTestCaseBase


class TestCase0045MonitorModeLocalDirectoryCreatePropagation(MonitorModeTestCaseBase):
    case_id = "0045"
    name = "monitor mode local directory create propagation"
    description = "Create a new local directory with passive TXT plus real XLSX/PDF and PNG/JPEG children under --monitor and validate the remote state"

    XLSX_PAYLOAD_ROWS = 32

    def run(self, context: E2EContext) -> TestResult:
        return run_with_dotfile_scenarios(
            self, context, self._run_original,
            {"DC-0001": ("Monitor excludes newly created populated dot-directory", self._dotfiles_monitor_directory_create)},
        )

    def _dotfiles_monitor_directory_create(self, f):
        """Create a populated hidden directory and a visible directory during
        monitoring; ordinary names inside hidden parents must also be excluded."""
        f.configure("subject", skip=True, scoped=True, single=True, monitor=True)
        f.populate("subject", VISIBLE)
        f.sync("initial", "subject", *RESYNC)
        baseline, _ = f.verify("before")
        f.require(baseline == expected_payload(VISIBLE), "directory create baseline not established")
        hidden = {".new-dir/inside.txt": "hidden parent\n", ".new-dir/nested/deep.txt": "hidden descendant\n"}
        positive = {"new-dir/inside.txt": "visible new directory control\n"}
        def mutate():
            f.populate("subject", hidden)
            f.populate("subject", positive)
        f.snapshot("before_mutation")
        f.monitor("subject", "monitor_directory_create", mutate,
                  [f"Uploading new file: {f.name}/new-dir/inside.txt ... done"])
        expected = {**VISIBLE, **positive}
        f.assert_payload(f.snapshot("after"), {**expected, **hidden}, "monitor local directory preservation")
        f.assert_tracked(f.database("after"), expected, "monitor directory DB")
        remote, _ = f.verify("after")
        f.assert_payload(remote, expected, "monitor directory uploads")

    def _run_original(self, context: E2EContext) -> TestResult:
        layout = self.prepare_case_layout(
            context,
            case_dir_name="tc0045",
            ensure_refresh_token=True,
        )
        case_work_dir = layout.work_dir
        case_log_dir = layout.log_dir
        state_dir = layout.state_dir

        sync_root = case_work_dir / "syncroot"
        verify_root = case_work_dir / "verifyroot"
        conf_main = case_work_dir / "conf-main"
        conf_verify = case_work_dir / "conf-verify"
        app_log_dir = case_log_dir / "app-logs"

        root_name = f"ZZ_E2E_TC0045_{context.run_id}_{os.getpid()}"
        baseline_relative = f"{root_name}/baseline.txt"
        created_dir_relative = f"{root_name}/created-directory"
        created_file_relative = f"{created_dir_relative}/inside.xlsx"
        created_pdf_relative = f"{created_dir_relative}/inside.pdf"
        created_image_relative = f"{created_dir_relative}/inside.png"
        created_text_relative = f"{created_dir_relative}/inside.txt"

        baseline_local_path = sync_root / baseline_relative
        created_dir_local_path = sync_root / created_dir_relative
        created_file_local_path = sync_root / created_file_relative
        created_pdf_local_path = sync_root / created_pdf_relative
        created_text_local_path = sync_root / created_text_relative
        created_dir_verify_path = verify_root / created_dir_relative
        created_file_verify_path = verify_root / created_file_relative
        created_pdf_verify_path = verify_root / created_pdf_relative
        created_image_local_path = sync_root / created_image_relative
        created_image_verify_path = verify_root / created_image_relative
        created_text_verify_path = verify_root / created_text_relative

        baseline_content = "TC0045 baseline\n"
        created_text_content = (
            "TC0045 monitor mode local directory create propagation\n"
            "This passive TXT file was created inside a new directory while --monitor was running.\n"
        )
        xlsx_seed = f"{context.run_id}:{context.e2e_target}:TC0045:{os.getpid()}"
        pdf_seed = f"{xlsx_seed}:pdf"
        image_seed = f"{xlsx_seed}:image"

        context.prepare_minimal_config_dir(conf_main, self._build_config_text(sync_root, app_log_dir))
        context.prepare_minimal_config_dir(
            conf_verify,
            (
                "# tc0045 verify\n"
                f'sync_dir = "{verify_root}"\n'
                'bypass_data_preservation = "true"\n'
            ),
        )

        write_text_file(baseline_local_path, baseline_content)

        monitor_stdout = case_log_dir / "monitor_stdout.log"
        monitor_stderr = case_log_dir / "monitor_stderr.log"
        verify_stdout = case_log_dir / "verify_stdout.log"
        verify_stderr = case_log_dir / "verify_stderr.log"
        verify_manifest_file = state_dir / "verify_manifest.txt"
        metadata_file = state_dir / "metadata.txt"

        artifacts = [
            str(monitor_stdout),
            str(monitor_stderr),
            str(verify_stdout),
            str(verify_stderr),
            str(verify_manifest_file),
            str(metadata_file),
        ]

        details = {
            "root_name": root_name,
            "baseline_relative": baseline_relative,
            "created_dir_relative": created_dir_relative,
            "created_file_relative": created_file_relative,
            "created_pdf_relative": created_pdf_relative,
            "created_image_relative": created_image_relative,
            "created_text_relative": created_text_relative,
            "xlsx_seed": xlsx_seed,
            "pdf_seed": pdf_seed,
            "image_seed": image_seed,
            "payload_rows": self.XLSX_PAYLOAD_ROWS,
        }

        monitor_command = [
            context.onedrive_bin,
            "--display-running-config",
            "--monitor",
            "--verbose",
            "--resync",
            "--resync-auth",
            "--single-directory",
            root_name,
            "--syncdir",
            str(sync_root),
            "--confdir",
            str(conf_main),
        ]
        context.log(f"Executing Test Case {self.case_id} monitor: {command_to_string(monitor_command)}")

        process, initial_sync_complete = self._launch_monitor_process(context, monitor_command, monitor_stdout, monitor_stderr)
        try:
            details["initial_sync_complete"] = initial_sync_complete
            if not initial_sync_complete:
                self._write_metadata(metadata_file, details)
                return self.fail_result(self.case_id, self.name, "Monitor mode did not complete the initial sync within the expected time", artifacts, details)

            mutation_log_start_offset = self._prepare_monitor_for_local_mutation(process, monitor_stdout, details)

            created_dir_local_path.mkdir(parents=True, exist_ok=True)
            generated = create_random_xlsx_pair(
                created_file_local_path,
                xlsx_seed,
                revision=REVISION_0,
                payload_rows=self.XLSX_PAYLOAD_ROWS,
                title="TC0045 monitor local directory create workbook",
            )
            details["generated_size"] = int(generated["size_bytes"])
            details["created_local_validation_error"] = validate_xlsx_pair(created_file_local_path, REVISION_0)
            generated_pdf = create_random_pdf_pair(
                created_pdf_local_path,
                pdf_seed,
                revision=REVISION_0,
                title="TC0045 monitor local directory create PDF",
            )
            details["generated_pdf_size"] = int(generated_pdf["size_bytes"])
            details["generated_large_pdf_size"] = int(generated_pdf["large_size_bytes"])
            details["created_pdf_validation_error"] = validate_pdf_pair(created_pdf_local_path, REVISION_0)
            generated_images = create_random_image_set(created_image_local_path, image_seed, revision=REVISION_0, title="TC0045 monitor directory create images")
            details["generated_image_sizes"] = {k: int(v) for k, v in generated_images.items() if k.endswith("_size_bytes")}
            details["created_image_validation_error"] = validate_image_set(created_image_local_path, REVISION_0)
            write_text_file(created_text_local_path, created_text_content)
            details["created_text_exists_after_write"] = created_text_local_path.is_file()

            image_relatives = image_set_relatives(created_image_relative)
            required_patterns = [
                f"Uploading new file: {created_file_relative} ... done",
                f"Uploading new file: {large_xlsx_relative(created_file_relative)} ... done",
                f"Uploading new file: {created_pdf_relative} ... done",
                f"Uploading new file: {large_pdf_relative(created_pdf_relative)} ... done",
                *[f"Uploading new file: {relative} ... done" for relative in image_relatives.values()],
                f"Uploading new file: {created_text_relative} ... done",
            ]
            mutation_processed, post_mutation_log_segment = self._wait_for_stdout_growth_patterns(
                monitor_stdout,
                start_offset=mutation_log_start_offset,
                required_patterns=required_patterns,
                timeout_seconds=180,
            )
            post_mutation_sync_complete = self.SYNC_COMPLETE_PATTERN in post_mutation_log_segment
            details["post_mutation_sync_complete"] = post_mutation_sync_complete
            details["mutation_processed"] = mutation_processed
            details["post_mutation_log_segment_length"] = len(post_mutation_log_segment)
            details["mutation_required_patterns"] = required_patterns
        finally:
            self._shutdown_monitor_process(process, details)

        # A correct final remote manifest alone cannot prove that the inotify
        # monitor handled the mutation. Require the post-mutation event itself.
        if not details.get("mutation_processed", False):
            self._write_metadata(metadata_file, details)
            return self.fail_result(
                self.case_id, self.name,
                "Monitor mutation event was not observed; filesystem/remote state alone is insufficient",
                artifacts, details,
            )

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
            "--syncdir",
            str(verify_root),
            "--confdir",
            str(conf_verify),
        ]
        context.log(f"Executing Test Case {self.case_id} verify: {command_to_string(verify_command)}")
        verify_result = self._run_verify_command(context, verify_command, verify_stdout, verify_stderr)
        details["verify_returncode"] = verify_result.returncode

        verify_manifest = build_manifest(verify_root)
        write_manifest(verify_manifest_file, verify_manifest)
        details["verify_created_dir_exists"] = created_dir_verify_path.is_dir()
        details["verify_created_file_exists"] = created_file_verify_path.is_file()
        details["verify_created_pdf_exists"] = pdf_pair_all_files(created_pdf_verify_path)
        details["verify_created_image_exists"] = image_set_all_files(created_image_verify_path)
        details["verify_created_text_exists"] = created_text_verify_path.is_file()
        verify_text_content = created_text_verify_path.read_text(encoding="utf-8") if created_text_verify_path.is_file() else ""
        details["verify_created_text_content"] = verify_text_content
        verify_validation_error = (
            validate_xlsx_pair(created_file_verify_path, REVISION_0)
            if created_file_verify_path.is_file()
            else "Verification XLSX is missing"
        )
        details["verify_validation_error"] = verify_validation_error
        verify_pdf_validation_error = (
            validate_pdf_pair(created_pdf_verify_path, REVISION_0)
            if pdf_pair_all_files(created_pdf_verify_path)
            else "Verification PDF is missing"
        )
        details["verify_pdf_validation_error"] = verify_pdf_validation_error
        verify_image_validation_error = validate_image_set(created_image_verify_path, REVISION_0) if image_set_all_files(created_image_verify_path) else "Verification image set is missing"
        details["verify_image_validation_error"] = verify_image_validation_error
        self._write_metadata(metadata_file, details)

        if verify_result.returncode != 0:
            return self.fail_result(self.case_id, self.name, f"Remote verification failed with status {verify_result.returncode}", artifacts, details)
        if not created_dir_verify_path.is_dir():
            return self.fail_result(self.case_id, self.name, f"Remote verification is missing created directory: {created_dir_relative}", artifacts, details)
        if not created_file_verify_path.is_file():
            return self.fail_result(self.case_id, self.name, f"Remote verification is missing created file: {created_file_relative}", artifacts, details)
        if not pdf_pair_all_files(created_pdf_verify_path):
            return self.fail_result(self.case_id, self.name, f"Remote verification is missing PDF file: {created_pdf_relative}", artifacts, details)
        if not image_set_all_files(created_image_verify_path):
            return self.fail_result(self.case_id, self.name, f"Remote verification is missing created image set: {created_image_relative}", artifacts, details)

        if not created_text_verify_path.is_file():
            return self.fail_result(self.case_id, self.name, f"Remote verification is missing passive TXT file: {created_text_relative}", artifacts, details)
        if verify_text_content != created_text_content:
            return self.fail_result(self.case_id, self.name, "Created directory passive TXT child content did not match after remote verification", artifacts, details)
        if verify_validation_error:
            return self.fail_result(self.case_id, self.name, f"Remote verification returned an invalid or stale XLSX workbook: {verify_validation_error}", artifacts, details)
        if verify_image_validation_error:
            return self.fail_result(self.case_id, self.name, f"Remote verification returned an invalid or stale image set: {verify_image_validation_error}", artifacts, details)

        if verify_pdf_validation_error:
            return self.fail_result(self.case_id, self.name, f"Remote verification returned an invalid or stale PDF: {verify_pdf_validation_error}", artifacts, details)
        return self.pass_result(self.case_id, self.name, artifacts, details)
