from __future__ import annotations

import errno
import os
import re
import shutil
import stat
import time
from pathlib import Path

from framework.context import E2EContext
from framework.manifest import build_typed_manifest, write_manifest
from framework.utils import command_to_string, run_command, write_text_file
from testcases.monitor_case_base import MonitorModeTestCaseBase


class SharedFolderOnDemandNamespaceCase(MonitorModeTestCaseBase):
    """Milestone 1 on-demand validation against an existing shared-folder fixture."""

    RESIDENCY_ATTRIBUTE = "user.onedrive.hydrationState"
    CLOUD_ONLY_RESIDENCY = b"cloudOnly"
    FUSE_STARTUP_TIMEOUT_SECONDS = 1200
    NAMESPACE_TIMEOUT_SECONDS = 180

    expected_manifest: tuple[str, ...] = ()
    required_stdout_markers: tuple[str, ...] = ()
    marker_prefix = ""
    business_shared_items = False

    @staticmethod
    def _mount_info(root: Path) -> dict[str, object] | None:
        target = str(root.absolute())
        for line in Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines():
            before, separator, after = line.partition(" - ")
            if not separator:
                continue
            fields = before.split()
            mountpoint = re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), fields[4])
            if mountpoint == target:
                return {"filesystem": after.split()[0], "options": fields[5].split(",")}
        return None

    @classmethod
    def _shared_folder_roots(cls) -> tuple[str, ...]:
        roots = []
        for marker in cls.required_stdout_markers:
            if not marker.startswith(cls.marker_prefix):
                continue
            path = marker[len(cls.marker_prefix):].strip()
            if path.startswith("./"):
                path = path[2:]
            if path:
                roots.append(path.rstrip("/"))
        return tuple(roots)

    @classmethod
    def _selected_manifest(cls) -> list[str]:
        roots = cls._shared_folder_roots()
        selected: set[str] = set()
        for entry in cls.expected_manifest:
            relative = entry.rstrip("/")
            if not any(relative == root or relative.startswith(root + "/") for root in roots):
                continue
            selected.add(entry)
            parts = relative.split("/")
            for index in range(1, len(parts)):
                selected.add("/".join(parts[:index]) + "/")
        return sorted(selected)

    @classmethod
    def _sync_list(cls) -> list[str]:
        return [f"/{root}" for root in cls._shared_folder_roots()]

    @classmethod
    def _assert_read_only_mount(cls, root: Path) -> None:
        mount = cls._mount_info(root)
        if mount is None or not (
            mount["filesystem"] == "fuse" or str(mount["filesystem"]).startswith("fuse.")
        ) or "ro" not in mount["options"]:
            raise AssertionError(f"Expected a read-only FUSE overlay, got {mount!r}")

    @classmethod
    def _validate_namespace(cls, sync_root: Path, expected_manifest: list[str]) -> dict[str, object]:
        actual_manifest = build_typed_manifest(sync_root)
        expected_set = set(expected_manifest)
        actual_set = set(actual_manifest)
        missing = sorted(expected_set - actual_set)
        unexpected = sorted(actual_set - expected_set)
        if missing or unexpected:
            raise AssertionError(
                f"Shared-folder on-demand namespace differs: "
                f"missing={missing[:10]!r}, unexpected={unexpected[:10]!r}"
            )

        cloud_only_files = []
        for entry in expected_manifest:
            if entry.endswith("/"):
                continue
            path = sync_root / entry
            info = path.stat()
            if not stat.S_ISREG(info.st_mode):
                raise AssertionError(f"Expected a regular cloud-only file: {entry}")
            residency = os.getxattr(path, cls.RESIDENCY_ATTRIBUTE, follow_symlinks=False)
            if residency != cls.CLOUD_ONLY_RESIDENCY:
                raise AssertionError(f"Wrong residency for {entry}: {residency!r}")
            if info.st_blocks != 0:
                raise AssertionError(f"Cloud-only file claims physical blocks: {entry}")
            cloud_only_files.append(entry)

        if not cloud_only_files:
            raise AssertionError("Shared-folder on-demand namespace contained no cloud-only files")

        probe = sync_root / cloud_only_files[0]
        try:
            with probe.open("rb"):
                raise AssertionError(f"Cloud-only content open unexpectedly succeeded: {cloud_only_files[0]}")
        except OSError as error:
            if error.errno != errno.EACCES:
                raise AssertionError(
                    f"Cloud-only content open returned unexpected errno {error.errno}: "
                    f"{cloud_only_files[0]}"
                ) from error

        return {
            "expected_entries": len(expected_manifest),
            "actual_entries": len(actual_manifest),
            "cloud_only_files": len(cloud_only_files),
            "cloud_only_probe": cloud_only_files[0],
            "missing_entries": missing,
            "unexpected_entries": unexpected,
        }

    def _wait_for_namespace(
        self,
        process,
        sync_root: Path,
        expected_manifest: list[str],
        timeout_seconds: int,
    ) -> dict[str, object]:
        deadline = time.monotonic() + timeout_seconds
        last_reason = "namespace has not converged"
        while time.monotonic() < deadline and process.poll() is None:
            try:
                self._assert_read_only_mount(sync_root)
                return self._validate_namespace(sync_root, expected_manifest)
            except (AssertionError, OSError) as error:
                last_reason = str(error)
                time.sleep(0.5)
        raise AssertionError(f"Shared-folder on-demand namespace did not converge: {last_reason}")

    def _unmount_if_required(self, sync_root: Path, details: dict[str, object]) -> None:
        if self._mount_info(sync_root) is None:
            return
        cleanup_attempts = [
            ("fusermount3", ["fusermount3", "-u", "-z", str(sync_root)]),
            ("umount", ["umount", "-l", str(sync_root)]),
        ]
        for label, command in cleanup_attempts:
            if self._mount_info(sync_root) is None:
                break
            result = run_command(command)
            details[f"{label}_unmount_command"] = command_to_string(command)
            details[f"{label}_unmount_returncode"] = result.returncode
            details[f"{label}_unmount_stderr"] = result.stderr
        if self._mount_info(sync_root) is not None:
            raise AssertionError("Shared-folder on-demand overlay remained mounted after shutdown")

    def run(self, context: E2EContext) -> TestResult:
        sync_root = Path(os.environ["HOME"]) / self.case_id
        if not Path("/dev/fuse").is_char_device():
            return self.fail_result(reason="Milestone 1 shared-folder validation requires a usable /dev/fuse")
        if not os.access("/dev/fuse", os.R_OK | os.W_OK):
            return self.fail_result(reason="Milestone 1 shared-folder validation requires read/write access to /dev/fuse")
        if shutil.which("fusermount3") is None:
            return self.fail_result(reason="Milestone 1 shared-folder validation requires fusermount3 on the CI runner")
        if self._mount_info(sync_root) is not None:
            return self.fail_result(reason="Cannot reset a still-mounted shared-folder on-demand namespace")

        layout = self.prepare_case_layout(context, case_dir_name=self.case_id, ensure_refresh_token=True)
        confdir = layout.work_dir / "conf"
        app_log_dir = layout.log_dir / "app-logs"
        stdout_file = layout.log_dir / "monitor_stdout.log"
        stderr_file = layout.log_dir / "monitor_stderr.log"
        metadata_file = layout.state_dir / "metadata.txt"
        actual_manifest_file = layout.state_dir / "actual_typed_manifest.txt"
        expected_manifest_file = layout.state_dir / "expected_typed_manifest.txt"
        sync_list_file = confdir / "sync_list"

        expected_manifest = self._selected_manifest()
        sync_list = self._sync_list()
        details: dict[str, object] = {
            "sync_root": str(sync_root),
            "config_dir": str(confdir),
            "sync_list": sync_list,
            "expected_entries": len(expected_manifest),
            "shared_folder_roots": list(self._shared_folder_roots()),
        }
        artifacts = [
            str(stdout_file), str(stderr_file), str(metadata_file),
            str(actual_manifest_file), str(expected_manifest_file), str(sync_list_file),
        ]
        process = None
        failures: list[str] = []

        try:
            if sync_root.exists():
                shutil.rmtree(sync_root)
            sync_root.mkdir(parents=True, exist_ok=True)
            config_lines = [
                'on_demand = "true"',
                'monitor_status = "true"',
                'disable_websocket_support = "false"',
            ]
            if self.business_shared_items:
                config_lines.append('sync_business_shared_items = "true"')
            config_text = self._build_config_text(sync_root, app_log_dir, config_lines)
            config_text = config_text.replace(
                'bypass_data_preservation = "true"',
                'bypass_data_preservation = "false"',
            )
            context.prepare_minimal_config_dir(confdir, config_text)
            write_text_file(sync_list_file, "\n".join(sync_list) + "\n")
            write_manifest(expected_manifest_file, expected_manifest)

            command = [
                context.onedrive_bin, "--display-running-config", "--monitor",
                "--verbose", "--verbose", "--resync", "--resync-auth",
                "--confdir", str(confdir),
            ]
            details["command"] = command_to_string(command)
            context.log(f"Executing Test Case {self.case_id}: {command_to_string(command)}")
            process, ready = self._launch_monitor_process(
                context, command, stdout_file, stderr_file,
                startup_timeout_seconds=self.FUSE_STARTUP_TIMEOUT_SECONDS,
            )
            if not ready:
                raise AssertionError("On-demand shared-folder monitor did not complete initial synchronisation")
            if not self._wait_for_monitor_stdout_quiet(process, stdout_file, timeout_seconds=60):
                raise AssertionError("On-demand shared-folder monitor did not settle after initial synchronisation")

            namespace_details = self._wait_for_namespace(
                process, sync_root, expected_manifest, self.NAMESPACE_TIMEOUT_SECONDS,
            )
            details.update(namespace_details)
            stdout_text = stdout_file.read_text(encoding="utf-8", errors="replace")
            missing_markers = [marker for marker in self.required_stdout_markers if marker not in stdout_text]
            if missing_markers:
                raise AssertionError(f"Expected shared-folder markers were not present: {missing_markers}")
            details["missing_stdout_markers"] = missing_markers
            actual_manifest = build_typed_manifest(sync_root)
            write_manifest(actual_manifest_file, actual_manifest)
            details["status"] = "pass"
        except Exception as error:
            failures.append(str(error))
        finally:
            if process is not None:
                shutdown_details: dict[str, object] = {}
                try:
                    self._shutdown_monitor_process(process, shutdown_details)
                    details.update(shutdown_details)
                    if process.returncode not in {0, 130}:
                        failures.append(f"Monitor did not shut down cleanly: {process.returncode}")
                except Exception as error:
                    failures.append(f"Monitor shutdown failed: {error}")
                try:
                    self._unmount_if_required(sync_root, details)
                except Exception as error:
                    failures.append(str(error))
            details["failures"] = failures
            write_text_file(metadata_file, "\n".join(f"{key}={value!r}" for key, value in sorted(details.items())) + "\n")

        if failures:
            return self.fail_result(reason="; ".join(failures), artifacts=artifacts, details=details)
        return self.pass_result(artifacts=artifacts, details=details)
