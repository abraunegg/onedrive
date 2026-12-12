from __future__ import annotations

from testcases.dotfile_scenario_support import (
    HIDDEN, RESYNC, VISIBLE, expected_payload, run_with_dotfile_scenarios,
)

import os
import signal
import subprocess
import time
from pathlib import Path

from testcases.monitor_case_base import MonitorModeTestCaseBase
from framework.context import E2EContext
from framework.manifest import build_manifest, write_manifest
from framework.pdf import create_random_pdf_pair, validate_pdf_pair, rename_pdf_pair, large_pdf_relative, pdf_pair_any_exists, pdf_pair_all_files
from framework.image import create_random_image_set, validate_image_set, rename_image_set, image_set_relatives, image_set_any_exists, image_set_all_files
from framework.result import TestResult
from framework.xlsx import REVISION_0, create_random_xlsx_pair, validate_xlsx_pair, rename_xlsx_pair, large_xlsx_relative, xlsx_pair_any_exists, xlsx_pair_all_files
from framework.utils import command_to_string, reset_directory, run_command, write_onedrive_config, write_text_file


class TestCase0044MonitorModeLocalRenamePropagation(MonitorModeTestCaseBase):
    case_id = "0044"
    name = "monitor mode local rename propagation"
    description = "Rename passive TXT plus real XLSX and PDF files while --monitor is active and validate correct behaviour"

    XLSX_PAYLOAD_ROWS = 32

    def _write_metadata(self, metadata_file: Path, details: dict[str, object]) -> None:
        write_text_file(
            metadata_file,
            "\n".join(f"{key}={value!r}" for key, value in sorted(details.items())) + "\n",
        )

    def _build_config_text(self, sync_dir: Path, app_log_dir: Path) -> str:
        return (
            "# tc0044 config\n"
            f'sync_dir = "{sync_dir}"\n'
            'bypass_data_preservation = "true"\n'
            'enable_logging = "true"\n'
            f'log_dir = "{app_log_dir}"\n'
            'monitor_interval = "300"\n'
            'monitor_fullscan_frequency = "0"\n'
            'disable_websocket_support = "true"\n'
        )

    def _read_stdout(self, stdout_file: Path) -> str:
        if not stdout_file.exists():
            return ""
        try:
            return stdout_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def _wait_for_initial_sync_complete(
        self,
        stdout_file: Path,
        timeout_seconds: int = 120,
        poll_interval: float = 0.5,
    ) -> bool:
        deadline = time.time() + timeout_seconds
        marker = "Sync with Microsoft OneDrive is complete"

        while time.time() < deadline:
            if marker in self._read_stdout(stdout_file):
                return True
            time.sleep(poll_interval)

        return False

    def _wait_for_monitor_patterns(
        self,
        stdout_file: Path,
        required_patterns: list[str],
        timeout_seconds: int = 120,
        poll_interval: float = 0.5,
    ) -> bool:
        deadline = time.time() + timeout_seconds

        while time.time() < deadline:
            content = self._read_stdout(stdout_file)
            if all(self._monitor_output_contains(content, pattern) for pattern in required_patterns):
                return True
            time.sleep(poll_interval)

        return False

    def run(self, context: E2EContext) -> TestResult:
        return run_with_dotfile_scenarios(
            self, context, self._run_original,
            {"MR-0001": ("Monitor file rename from hidden to visible", self._dotfiles_monitor_file_into_scope),
                 "MR-0002": ("Monitor file rename from visible to hidden", self._dotfiles_monitor_file_out_of_scope)},
        )

    def _dotfiles_monitor_file_into_scope(self, f):
        self._dotfiles_file_rename(f, into_scope=True)

    def _dotfiles_monitor_file_out_of_scope(self, f):
        self._dotfiles_file_rename(f, into_scope=False)

    def _dotfiles_file_rename(self, f, *, into_scope):
        old, new = (".rename.txt", "rename.txt") if into_scope else ("rename.txt", ".rename.txt")
        text = "unchanged file rename payload\n"
        initial = {**VISIBLE, old: text}
        f.configure("subject", skip=True, scoped=False, single=True, monitor=True)
        f.populate("subject", initial)
        f.sync("initial", "subject", *RESYNC)
        baseline, _ = f.verify("before")
        online_initial = VISIBLE if into_scope else initial
        f.require(baseline == expected_payload(online_initial), "file rename baseline not established")
        positive = {"event-control.txt": "visible monitor control\n"}
        def mutate():
            (f.target("subject") / old).rename(f.target("subject") / new)
            f.populate("subject", positive)
        patterns = [f"Uploading new file: {f.name}/event-control.txt ... done"]
        if into_scope:
            patterns.append(f"Uploading new file: {f.name}/{new} ... done")
        f.snapshot("before_mutation")
        f.monitor("subject", "monitor_rename", mutate, patterns)
        expected = {**VISIBLE, **positive, new: text}
        f.assert_payload(f.snapshot("after"), expected, "local file rename preservation")
        wanted = expected if into_scope else {**VISIBLE, **positive}
        f.assert_tracked(f.database("after"), wanted, "file rename DB")
        remote, _ = f.verify("after")
        if into_scope:
            f.assert_payload(remote, wanted, "file rename into scope")
        else:
            # The old visible remote object lifecycle is recorded, not assumed.
            # If it remains, it must retain its original content.
            f.assert_no_hidden(remote, "file rename out of scope")
            f.assert_files(remote, wanted, "visible controls")
            if old in remote:
                f.assert_files(remote, {old: text}, "retained old remote file")
            f.write_json("old_remote_path.json", {"retained": old in remote})

    def _run_original(self, context: E2EContext) -> TestResult:
        layout = self.prepare_case_layout(
            context,
            case_dir_name="tc0044",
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

        root_name = f"ZZ_E2E_TC0044_{context.run_id}_{os.getpid()}"
        old_relative = f"{root_name}/original-name.xlsx"
        new_relative = f"{root_name}/renamed-file.xlsx"
        old_pdf_relative = f"{root_name}/original-name.pdf"
        new_pdf_relative = f"{root_name}/renamed-file.pdf"
        old_image_relative = f"{root_name}/original-name.png"
        new_image_relative = f"{root_name}/renamed-file.png"
        old_text_relative = f"{root_name}/original-name.txt"
        new_text_relative = f"{root_name}/renamed-file.txt"

        old_local_path = sync_root / old_relative
        new_local_path = sync_root / new_relative
        old_pdf_local_path = sync_root / old_pdf_relative
        new_pdf_local_path = sync_root / new_pdf_relative
        old_text_local_path = sync_root / old_text_relative
        new_text_local_path = sync_root / new_text_relative
        old_verify_path = verify_root / old_relative
        new_verify_path = verify_root / new_relative
        old_pdf_verify_path = verify_root / old_pdf_relative
        new_pdf_verify_path = verify_root / new_pdf_relative
        old_image_local_path = sync_root / old_image_relative
        new_image_local_path = sync_root / new_image_relative
        old_image_verify_path = verify_root / old_image_relative
        new_image_verify_path = verify_root / new_image_relative
        old_text_verify_path = verify_root / old_text_relative
        new_text_verify_path = verify_root / new_text_relative

        file_content = (
            "TC0044 monitor mode local rename propagation\n"
            "This content must survive the rename unchanged.\n"
        )
        xlsx_seed = f"{context.run_id}:{context.e2e_target}:TC0044:{os.getpid()}"
        pdf_seed = f"{xlsx_seed}:pdf"
        image_seed = f"{xlsx_seed}:image"

        context.bootstrap_config_dir(conf_main)
        write_onedrive_config(conf_main / "config", self._build_config_text(sync_root, app_log_dir))

        context.bootstrap_config_dir(conf_verify)
        write_onedrive_config(
            conf_verify / "config",
            (
                "# tc0044 verify\n"
                f'sync_dir = "{verify_root}"\n'
                'bypass_data_preservation = "true"\n'
            ),
        )
        # Recheck *after* writing: bootstrap validation alone is insufficient
        # because overwriting config can silently remove SharePoint drive_id.
        context.validate_generated_config_dir(conf_main)
        context.validate_generated_config_dir(conf_verify)

        seed_stdout = case_log_dir / "seed_stdout.log"
        seed_stderr = case_log_dir / "seed_stderr.log"
        monitor_stdout = case_log_dir / "monitor_stdout.log"
        monitor_stderr = case_log_dir / "monitor_stderr.log"
        verify_stdout = case_log_dir / "verify_stdout.log"
        verify_stderr = case_log_dir / "verify_stderr.log"
        verify_manifest_file = state_dir / "verify_manifest.txt"
        metadata_file = state_dir / "metadata.txt"

        artifacts = [
            str(seed_stdout),
            str(seed_stderr),
            str(monitor_stdout),
            str(monitor_stderr),
            str(verify_stdout),
            str(verify_stderr),
            str(verify_manifest_file),
            str(metadata_file),
        ]
        if app_log_dir.exists():
            artifacts.append(str(app_log_dir))

        details: dict[str, object] = {
            "root_name": root_name,
            "old_relative": old_relative,
            "new_relative": new_relative,
            "old_pdf_relative": old_pdf_relative,
            "new_pdf_relative": new_pdf_relative,
            "old_image_relative": old_image_relative,
            "new_image_relative": new_image_relative,
            "old_text_relative": old_text_relative,
            "new_text_relative": new_text_relative,
            "sync_root": str(sync_root),
            "verify_root": str(verify_root),
            "conf_main": str(conf_main),
            "conf_verify": str(conf_verify),
            "xlsx_seed": xlsx_seed,
            "pdf_seed": pdf_seed,
            "image_seed": image_seed,
            "payload_rows": self.XLSX_PAYLOAD_ROWS,
        }

        generated = create_random_xlsx_pair(
            old_local_path,
            xlsx_seed,
            revision=REVISION_0,
            payload_rows=self.XLSX_PAYLOAD_ROWS,
            title="TC0044 monitor local rename propagation workbook",
        )
        details["generated_size"] = int(generated["size_bytes"])
        generated_pdf = create_random_pdf_pair(
            old_pdf_local_path,
            pdf_seed,
            revision=REVISION_0,
            title="TC0044 monitor local rename propagation PDF",
        )
        details["generated_pdf_size"] = int(generated_pdf["size_bytes"])
        details["generated_large_pdf_size"] = int(generated_pdf["large_size_bytes"])
        generated_images = create_random_image_set(old_image_local_path, image_seed, revision=REVISION_0, title="TC0044 monitor rename images")
        details["generated_image_sizes"] = {k: int(v) for k, v in generated_images.items() if k.endswith("_size_bytes")}
        write_text_file(old_text_local_path, file_content)

        seed_command = [
            context.onedrive_bin,
            "--display-running-config",
            "--sync",
            "--verbose",
            "--single-directory",
            root_name,
            "--syncdir",
            str(sync_root),
            "--confdir",
            str(conf_main),
        ]
        context.log(f"Executing Test Case {self.case_id} seed: {command_to_string(seed_command)}")
        seed_result = run_command(seed_command, cwd=context.repo_root)
        write_text_file(seed_stdout, seed_result.stdout)
        write_text_file(seed_stderr, seed_result.stderr)
        details["seed_returncode"] = seed_result.returncode

        if seed_result.returncode != 0:
            self._write_metadata(metadata_file, details)
            return self.fail_result(
                self.case_id,
                self.name,
                f"Seed phase failed with status {seed_result.returncode}",
                artifacts,
                details,
            )

        settled_validation_error = validate_xlsx_pair(old_local_path, REVISION_0)
        details["settled_validation_error"] = settled_validation_error
        settled_pdf_validation_error = validate_pdf_pair(old_pdf_local_path, REVISION_0)
        settled_image_validation_error = validate_image_set(old_image_local_path, REVISION_0)
        details["settled_pdf_validation_error"] = settled_pdf_validation_error
        details["settled_image_validation_error"] = settled_image_validation_error
        if settled_validation_error:
            self._write_metadata(metadata_file, details)
            return self.fail_result(
                self.case_id,
                self.name,
                f"Seeded XLSX was invalid after initial sync: {settled_validation_error}",
                artifacts,
                details,
            )

        if settled_image_validation_error:
            self._write_metadata(metadata_file, details)
            return self.fail_result(self.case_id, self.name, f"Seeded image set was invalid after initial sync: {settled_image_validation_error}", artifacts, details)

        if settled_pdf_validation_error:
            self._write_metadata(metadata_file, details)
            return self.fail_result(
                self.case_id,
                self.name,
                f"Seeded PDF was invalid after initial sync: {settled_pdf_validation_error}",
                artifacts,
                details,
            )

        settled_text_content = old_text_local_path.read_text(encoding="utf-8") if old_text_local_path.is_file() else ""
        details["settled_text_content"] = settled_text_content
        if settled_text_content != file_content:
            self._write_metadata(metadata_file, details)
            return self.fail_result(
                self.case_id,
                self.name,
                "Seeded passive TXT content changed during initial sync",
                artifacts,
                details,
            )

        monitor_command = [
            context.onedrive_bin,
            "--display-running-config",
            "--monitor",
            "--verbose",
            "--single-directory",
            root_name,
            "--syncdir",
            str(sync_root),
            "--confdir",
            str(conf_main),
        ]
        context.log(f"Executing Test Case {self.case_id} monitor: {command_to_string(monitor_command)}")

        process, initial_sync_complete = self._launch_monitor_process(
            context,
            monitor_command,
            monitor_stdout,
            monitor_stderr,
        )
        try:
            details["initial_sync_complete"] = initial_sync_complete

            if not initial_sync_complete:
                self._write_metadata(metadata_file, details)
                return self.fail_result(
                    self.case_id,
                    self.name,
                    "Monitor mode did not complete the initial sync within the expected time",
                    artifacts,
                    details,
                )

            mutation_log_start_offset = self._prepare_monitor_for_local_mutation(process, monitor_stdout, details)

            context.log(
                f"Test Case {self.case_id}: renaming local files while monitor is running: "
                f"{old_relative} -> {new_relative}; {old_pdf_relative} -> {new_pdf_relative}; {old_text_relative} -> {new_text_relative}"
            )
            rename_xlsx_pair(old_local_path, new_local_path)
            rename_pdf_pair(old_pdf_local_path, new_pdf_local_path)
            rename_image_set(old_image_local_path, new_image_local_path)
            old_text_local_path.rename(new_text_local_path)
            details["old_local_exists_after_rename"] = xlsx_pair_any_exists(old_local_path)
            details["new_local_exists_after_rename"] = xlsx_pair_all_files(new_local_path)
            details["old_pdf_local_exists_after_rename"] = pdf_pair_any_exists(old_pdf_local_path)
            details["new_pdf_local_exists_after_rename"] = pdf_pair_all_files(new_pdf_local_path)
            details["old_image_local_exists_after_rename"] = image_set_any_exists(old_image_local_path)
            details["new_image_local_exists_after_rename"] = image_set_all_files(new_image_local_path)
            details["old_text_local_exists_after_rename"] = old_text_local_path.exists()
            details["new_text_local_exists_after_rename"] = new_text_local_path.is_file()

            xlsx_variant_groups = []
            for old_xlsx_relative, new_xlsx_relative in (
                (old_relative, new_relative),
                (large_xlsx_relative(old_relative), large_xlsx_relative(new_relative)),
            ):
                xlsx_variant_groups.append([
                    [
                        f"[M] Local item moved: {old_xlsx_relative} -> {new_xlsx_relative}",
                        f"Moving {old_xlsx_relative} to {new_xlsx_relative}",
                    ],
                    [f"Uploading new file: {new_xlsx_relative} ... done"],
                ])
            pdf_variant_groups = []
            for old_pdf_variant, new_pdf_variant in (
                (old_pdf_relative, new_pdf_relative),
                (large_pdf_relative(old_pdf_relative), large_pdf_relative(new_pdf_relative)),
            ):
                pdf_variant_groups.append([
                    [
                        f"[M] Local item moved: {old_pdf_variant} -> {new_pdf_variant}",
                        f"Moving {old_pdf_variant} to {new_pdf_variant}",
                    ],
                    [f"Uploading new file: {new_pdf_variant} ... done"],
                ])
            old_image_relatives = image_set_relatives(old_image_relative)
            new_image_relatives = image_set_relatives(new_image_relative)
            image_variant_groups = []
            for label in old_image_relatives:
                old_image_variant = old_image_relatives[label]
                new_image_variant = new_image_relatives[label]
                image_variant_groups.append([
                    [f"[M] Local item moved: {old_image_variant} -> {new_image_variant}", f"Moving {old_image_variant} to {new_image_variant}"],
                    [f"Uploading new file: {new_image_variant} ... done"],
                ])
            text_groups = [
                [
                    f"[M] Local item moved: {old_text_relative} -> {new_text_relative}",
                    f"Moving {old_text_relative} to {new_text_relative}",
                ],
                [f"Uploading new file: {new_text_relative} ... done"],
            ]
            pattern_groups = [
                xlsx_small_group + xlsx_large_group + pdf_small_group + pdf_large_group + image_png_small_group + image_png_large_group + image_jpeg_small_group + image_jpeg_large_group + text_group
                for xlsx_small_group in xlsx_variant_groups[0]
                for xlsx_large_group in xlsx_variant_groups[1]
                for pdf_small_group in pdf_variant_groups[0]
                for pdf_large_group in pdf_variant_groups[1]
                for image_png_small_group in image_variant_groups[0]
                for image_png_large_group in image_variant_groups[1]
                for image_jpeg_small_group in image_variant_groups[2]
                for image_jpeg_large_group in image_variant_groups[3]
                for text_group in text_groups
            ]
            mutation_processed, matched_group, post_mutation_log_segment = self._wait_for_any_stdout_growth_pattern_group(
                monitor_stdout,
                start_offset=mutation_log_start_offset,
                alternative_pattern_groups=pattern_groups,
                timeout_seconds=180,
            )
            post_mutation_sync_complete = self.SYNC_COMPLETE_PATTERN in post_mutation_log_segment
            details["post_mutation_sync_complete"] = post_mutation_sync_complete
            details["mutation_processed"] = mutation_processed
            details["matched_pattern_group_index"] = matched_group
            details["post_mutation_log_segment_length"] = len(post_mutation_log_segment)
            details["mutation_pattern_groups"] = pattern_groups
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
        verify_result = run_command(verify_command, cwd=context.repo_root)
        write_text_file(verify_stdout, verify_result.stdout)
        write_text_file(verify_stderr, verify_result.stderr)
        details["verify_returncode"] = verify_result.returncode

        verify_manifest = build_manifest(verify_root)
        write_manifest(verify_manifest_file, verify_manifest)

        details["verify_old_exists"] = old_verify_path.exists()
        details["verify_new_exists"] = new_verify_path.is_file()
        details["verify_old_pdf_exists"] = pdf_pair_any_exists(old_pdf_verify_path)
        details["verify_new_pdf_exists"] = pdf_pair_all_files(new_pdf_verify_path)
        details["verify_old_image_exists"] = image_set_any_exists(old_image_verify_path)
        details["verify_new_image_exists"] = image_set_all_files(new_image_verify_path)
        details["verify_old_text_exists"] = old_text_verify_path.exists()
        details["verify_new_text_exists"] = new_text_verify_path.is_file()
        details["verify_new_text_content"] = (
            new_text_verify_path.read_text(encoding="utf-8")
            if new_text_verify_path.is_file()
            else ""
        )
        verify_validation_error = (
            validate_xlsx_pair(new_verify_path, REVISION_0)
            if new_verify_path.is_file()
            else "Verification XLSX is missing"
        )
        details["verify_validation_error"] = verify_validation_error
        verify_pdf_validation_error = (
            validate_pdf_pair(new_pdf_verify_path, REVISION_0)
            if pdf_pair_all_files(new_pdf_verify_path)
            else "Verification PDF is missing"
        )
        details["verify_pdf_validation_error"] = verify_pdf_validation_error
        verify_image_validation_error = validate_image_set(new_image_verify_path, REVISION_0) if image_set_all_files(new_image_verify_path) else "Verification image set is missing"
        details["verify_image_validation_error"] = verify_image_validation_error

        self._write_metadata(metadata_file, details)

        if verify_result.returncode != 0:
            return self.fail_result(
                self.case_id,
                self.name,
                f"Remote verification failed with status {verify_result.returncode}",
                artifacts,
                details,
            )

        if old_verify_path.exists() or pdf_pair_any_exists(old_pdf_verify_path) or image_set_any_exists(old_image_verify_path) or old_text_verify_path.exists():
            return self.fail_result(
                self.case_id,
                self.name,
                "Remote verification still contains one or more old filenames after rename",
                artifacts,
                details,
            )

        if not new_verify_path.is_file():
            return self.fail_result(
                self.case_id,
                self.name,
                f"Remote verification is missing renamed file: {new_relative}",
                artifacts,
                details,
            )

        if verify_validation_error:
            return self.fail_result(
                self.case_id,
                self.name,
                f"Remote verification returned an invalid or stale XLSX workbook: {verify_validation_error}",
                artifacts,
                details,
            )

        if not image_set_all_files(new_image_verify_path):
            return self.fail_result(self.case_id, self.name, f"Remote verification is missing renamed image set: {new_image_relative}", artifacts, details)

        if not pdf_pair_all_files(new_pdf_verify_path):
            return self.fail_result(
                self.case_id,
                self.name,
                f"Remote verification is missing renamed PDF: {new_pdf_relative}",
                artifacts,
                details,
            )

        if verify_image_validation_error:
            return self.fail_result(self.case_id, self.name, f"Remote verification returned an invalid or stale image set: {verify_image_validation_error}", artifacts, details)

        if verify_pdf_validation_error:
            return self.fail_result(
                self.case_id,
                self.name,
                f"Remote verification returned an invalid or stale PDF: {verify_pdf_validation_error}",
                artifacts,
                details,
            )

        if not new_text_verify_path.is_file():
            return self.fail_result(
                self.case_id,
                self.name,
                f"Remote verification is missing renamed passive TXT file: {new_text_relative}",
                artifacts,
                details,
            )

        if details["verify_new_text_content"] != file_content:
            return self.fail_result(
                self.case_id,
                self.name,
                "Renamed passive TXT content did not match after remote verification",
                artifacts,
                details,
            )

        return self.pass_result(self.case_id, self.name, artifacts, details)
