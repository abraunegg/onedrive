from __future__ import annotations

import os
from pathlib import Path
import hashlib

from framework.base import E2ETestCase
from framework.context import E2EContext
from framework.manifest import build_manifest, write_manifest
from framework.result import TestResult
from framework.utils import command_to_string, reset_directory, run_command, write_onedrive_config, write_text_file


class TestCase0003DryRunValidation(E2ETestCase):
    case_id = "0003"
    name = "dry-run validation"
    description = "Validate that --dry-run performs no changes locally or remotely"

    def _root_name(self, context: E2EContext) -> str:
        return f"ZZ_E2E_TC0003_{context.run_id}_{os.getpid()}"

    def _write_config(self, config_path: Path) -> None:
        write_onedrive_config(config_path, "# tc0003 config\nbypass_data_preservation = \"true\"\n")

    def _bootstrap_confdir(self, context: E2EContext, confdir: Path) -> Path:
        copied_refresh_token = context.bootstrap_config_dir(confdir)
        self._write_config(confdir / "config")
        return copied_refresh_token

    def _create_local_fixture(self, sync_root: Path, root_name: str) -> None:
        reset_directory(sync_root)
        write_text_file(sync_root / root_name / "Upload" / "file1.txt", "tc0003 file1\n")
        write_text_file(sync_root / root_name / "Upload" / "file2.bin", "tc0003 file2\n")
        write_text_file(sync_root / root_name / "Notes" / "draft.md", "# tc0003\n")

    @staticmethod
    def _content_snapshot(root: Path) -> dict[str, str]:
        """Capture local content, not just filenames, across a dry run."""
        return {
            path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(root.rglob("*")) if path.is_file()
        }

    def run(self, context: E2EContext) -> TestResult:
        layout = self.prepare_case_layout(
            context,
            case_dir_name="tc0003",
            ensure_refresh_token=True,
        )
        case_work_dir = layout.work_dir
        case_log_dir = layout.log_dir
        state_dir = layout.state_dir

        sync_root = case_work_dir / "syncroot"
        seed_confdir = case_work_dir / "conf-seed"
        verify_root = case_work_dir / "verifyroot"
        verify_confdir = case_work_dir / "conf-verify"
        root_name = self._root_name(context)
        self._create_local_fixture(sync_root, root_name)
        copied_refresh_token = self._bootstrap_confdir(context, seed_confdir)
        self._bootstrap_confdir(context, verify_confdir)

        # Exercise dry-run downloads with an explicit remote-only control,
        # rather than depending on unrelated TC0002 fixtures.
        control_name = root_name + "_REMOTE_CONTROL"
        control_root = case_work_dir / "remote-control-seed"
        control_conf = case_work_dir / "conf-remote-control"
        self._bootstrap_confdir(context, control_conf)
        remote_control = {"online.txt": "online only\n",
                          "nested/keep.md": "# remote control\n",
                          "nested/keep.bin": "remote binary control\n"}
        for relative, content in remote_control.items():
            write_text_file(control_root / control_name / relative, content)
        control_command = [
            context.onedrive_bin, "--display-running-config", "--sync", "--verbose",
            "--resync", "--resync-auth", "--single-directory", control_name,
            "--syncdir", str(control_root), "--confdir", str(control_conf),
        ]
        control_stdout = case_log_dir / "remote_control_seed_stdout.log"
        control_stderr = case_log_dir / "remote_control_seed_stderr.log"
        control_result = run_command(control_command, cwd=context.repo_root)
        write_text_file(control_stdout, control_result.stdout)
        write_text_file(control_stderr, control_result.stderr)
        control_artifacts = [str(control_stdout), str(control_stderr)]
        if control_result.returncode != 0:
            return self.fail_result(self.case_id, self.name,
                f"Remote-only control seed failed: {control_result.returncode}", control_artifacts)

        before_contents = self._content_snapshot(sync_root)
        before_manifest = build_manifest(sync_root)
        before_manifest_file = state_dir / "before_manifest.txt"
        after_manifest_file = state_dir / "after_manifest.txt"
        remote_manifest_file = state_dir / "remote_verify_manifest.txt"
        metadata_file = state_dir / "metadata.txt"
        stdout_file = case_log_dir / "seed_stdout.log"
        stderr_file = case_log_dir / "seed_stderr.log"
        verify_stdout = case_log_dir / "verify_stdout.log"
        verify_stderr = case_log_dir / "verify_stderr.log"
        write_manifest(before_manifest_file, before_manifest)

        command = [
            context.onedrive_bin, "--display-running-config",
            "--sync",
            "--verbose",
            "--dry-run",
            "--resync",
            "--resync-auth",
            "--syncdir",
            str(sync_root),
            "--confdir",
            str(seed_confdir),
        ]
        context.log(f"Executing Test Case {self.case_id}: {command_to_string(command)}")
        result = run_command(command, cwd=context.repo_root)
        write_text_file(stdout_file, result.stdout)
        write_text_file(stderr_file, result.stderr)

        after_contents = self._content_snapshot(sync_root)
        after_manifest = build_manifest(sync_root)
        write_manifest(after_manifest_file, after_manifest)

        verify_command = [
            context.onedrive_bin, "--display-running-config",
            "--sync",
            "--verbose",
            "--download-only",
            "--resync",
            "--resync-auth",
            "--syncdir",
            str(verify_root),
            "--confdir",
            str(verify_confdir),
        ]
        if result.returncode != 0:
            return self.fail_result(
                self.case_id, self.name,
                f"Dry-run failed with status {result.returncode}; independent verification skipped",
                [str(stdout_file), str(stderr_file), *control_artifacts],
                {"dry_run_returncode": result.returncode},
            )
        verify_result = run_command(verify_command, cwd=context.repo_root)
        write_text_file(verify_stdout, verify_result.stdout)
        write_text_file(verify_stderr, verify_result.stderr)
        remote_manifest = build_manifest(verify_root)
        write_manifest(remote_manifest_file, remote_manifest)

        metadata_lines = [
            f"case_id={self.case_id}",
            f"name={self.name}",
            f"root_name={root_name}",
            f"copied_refresh_token={copied_refresh_token}",
            f"command={command_to_string(command)}",
            f"returncode={result.returncode}",
            f"verify_command={command_to_string(verify_command)}",
            f"verify_returncode={verify_result.returncode}",
        ]
        write_text_file(metadata_file, "\n".join(metadata_lines) + "\n")

        artifacts = [
            str(stdout_file),
            str(stderr_file),
            str(verify_stdout),
            str(verify_stderr),
            *control_artifacts,
            str(before_manifest_file),
            str(after_manifest_file),
            str(remote_manifest_file),
            str(metadata_file),
        ]
        details = {
            "command": command,
            "returncode": result.returncode,
            "verify_command": verify_command,
            "verify_returncode": verify_result.returncode,
            "root_name": root_name,
            "remote_control_root": control_name,
        }

        if result.returncode != 0:
            return self.fail_result(self.case_id, self.name, f"Remote seed failed with status {result.returncode}", artifacts, details)
        if verify_result.returncode != 0:
            return self.fail_result(self.case_id, self.name, f"Remote verification failed with status {verify_result.returncode}", artifacts, details)
        if before_manifest != after_manifest:
            return self.fail_result(self.case_id, self.name, "Local filesystem changed during --dry-run", artifacts, details)
        if before_contents != after_contents:
            return self.fail_result(self.case_id, self.name, "Local file content changed during --dry-run", artifacts, details)
        if any(entry == root_name or entry.startswith(root_name + "/") for entry in remote_manifest):
            return self.fail_result(self.case_id, self.name, f"Dry-run unexpectedly synchronised remote content: {root_name}", artifacts, details)

        if (sync_root / control_name).exists():
            return self.fail_result(self.case_id, self.name, "Dry-run downloaded remote-only control", artifacts, details)
        for relative, content in remote_control.items():
            remote_file = verify_root / control_name / relative
            if not remote_file.is_file() or remote_file.read_bytes() != content.encode("utf-8"):
                return self.fail_result(self.case_id, self.name,
                    f"Remote-only control missing or changed: {relative}", artifacts, details)

        return self.pass_result(self.case_id, self.name, artifacts, details)
